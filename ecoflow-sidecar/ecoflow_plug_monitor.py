#!/usr/bin/env python3
"""
Sidecar monitor for an EcoFlow Smart Plug (or any EcoFlow device) via EcoFlow Open API.
Polls device online/offline status and forwards debounced power state to Light Bot.
Uses only Python standard library so it can run in any minimal container or host.
"""

import argparse
import hashlib
import hmac
import json
import logging
import os
import random
import signal
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ecoflow_plug_monitor")

_STOP = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP
    logger.info("Received signal %s, shutting down...", signum)
    _STOP = True


def sign_ecoflow_request(
    access_key: str,
    secret_key: str,
    nonce: str,
    timestamp: str,
    params: Optional[Dict[str, str]] = None,
) -> str:
    """Compute EcoFlow Open API HMAC-SHA256 signature for GET requests."""
    parts = []
    if params:
        for key in sorted(params.keys()):
            parts.append(f"{key}={params[key]}")
    parts.append(f"accessKey={access_key}&nonce={nonce}&timestamp={timestamp}")
    sign_str = "&".join(parts)
    return hmac.new(
        secret_key.encode("utf-8"),
        sign_str.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _ecoflow_get(
    path: str,
    access_key: str,
    secret_key: str,
    host: str = "https://api-e.ecoflow.com",
    params: Optional[Dict[str, str]] = None,
    timeout: int = 10,
) -> Any:
    """Perform a signed GET request to EcoFlow Open API."""
    nonce = str(random.randint(100000, 999999))
    timestamp = str(int(time.time() * 1000))
    sign = sign_ecoflow_request(access_key, secret_key, nonce, timestamp, params=params)

    query = ""
    if params:
        query = "?" + "&".join(f"{k}={params[k]}" for k in sorted(params.keys()))
    url = f"{host.rstrip('/')}{path}{query}"
    req = urllib.request.Request(
        url,
        headers={
            "accessKey": access_key,
            "nonce": nonce,
            "timestamp": timestamp,
            "sign": sign,
        },
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    code = str(payload.get("code", ""))
    if code != "0":
        raise RuntimeError(f"EcoFlow API error code={code}: {payload.get('message')}")
    return payload.get("data")


def fetch_ecoflow_devices(
    access_key: str,
    secret_key: str,
    host: str = "https://api-e.ecoflow.com",
    timeout: int = 10,
) -> List[Dict[str, Any]]:
    """Fetch bound EcoFlow devices from /iot-open/sign/device/list."""
    data = _ecoflow_get("/iot-open/sign/device/list", access_key, secret_key, host=host, timeout=timeout)
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected EcoFlow API data payload: {type(data).__name__}")
    return data


def fetch_ecoflow_voltage(
    access_key: str,
    secret_key: str,
    device_sn: str,
    host: str = "https://api-e.ecoflow.com",
    timeout: int = 10,
) -> Optional[float]:
    """Read live grid voltage (2_1.volt) for an EcoFlow Smart Plug via quota/all."""
    data = _ecoflow_get(
        "/iot-open/sign/device/quota/all",
        access_key,
        secret_key,
        host=host,
        params={"sn": device_sn},
        timeout=timeout,
    )
    if not isinstance(data, dict):
        return None
    raw_volt = data.get("2_1.volt")
    if raw_volt is None:
        return None
    try:
        return float(raw_volt)
    except (ValueError, TypeError):
        return None


def is_device_online(devices: List[Dict[str, Any]], target_sn: str) -> Optional[bool]:
    """Return True/False for target_sn online state, or None if SN is not in list."""
    for dev in devices:
        if str(dev.get("sn", "")).strip() == target_sn.strip():
            return int(dev.get("online", 0)) == 1
    return None


def post_light_bot_status(
    url: str,
    api_token: str,
    status: str,
    location: str,
    source: str,
    voltage: Optional[float] = None,
    timeout: int = 10,
) -> None:
    """Send power status update to Light Bot."""
    payload: Dict[str, Any] = {
        "location": location,
        "status": status,
        "source": source,
    }
    if voltage is not None:
        payload["voltage"] = voltage
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Light Bot returned HTTP {resp.status}")


class DebouncedMonitor:
    """Tracks consecutive online/offline polls before emitting status."""

    def __init__(self, offline_threshold: int = 3, online_threshold: int = 1) -> None:
        self.offline_threshold = max(1, offline_threshold)
        self.online_threshold = max(1, online_threshold)
        self.offline_streak = 0
        self.online_streak = 0
        self.confirmed_status: Optional[str] = None

    def update(self, online: bool) -> Optional[str]:
        if online:
            self.offline_streak = 0
            self.online_streak += 1
            if self.online_streak >= self.online_threshold:
                self.confirmed_status = "on"
        else:
            self.online_streak = 0
            self.offline_streak += 1
            if self.offline_streak >= self.offline_threshold:
                self.confirmed_status = "off"
        return self.confirmed_status


def run_once(
    access_key: str,
    secret_key: str,
    host: str,
    device_sn: str,
    light_bot_url: str,
    api_token: str,
    location: str,
    source: str,
    monitor: DebouncedMonitor,
) -> Optional[str]:
    devices = fetch_ecoflow_devices(access_key, secret_key, host=host)
    online = is_device_online(devices, device_sn)
    if online is None:
        logger.warning("Device SN %s not found in EcoFlow device list", device_sn)
        return None

    status = monitor.update(online)
    voltage: Optional[float] = None
    if online and status == "on":
        try:
            voltage = fetch_ecoflow_voltage(access_key, secret_key, device_sn, host=host)
        except Exception as exc:
            logger.warning("Failed to read voltage for SN=%s: %s", device_sn, exc)

    logger.info(
        "EcoFlow SN=%s online=%s voltage=%s (streaks on=%d off=%d) -> confirmed=%s",
        device_sn,
        online,
        voltage,
        monitor.online_streak,
        monitor.offline_streak,
        status,
    )
    if status is not None:
        post_light_bot_status(
            url=light_bot_url,
            api_token=api_token,
            status=status,
            location=location,
            source=source,
            voltage=voltage,
        )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="EcoFlow Smart Plug sidecar for Light Bot")
    parser.add_argument("--list", action="store_true", help="List EcoFlow devices and exit")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument("--sn", default=os.getenv("ECOFLOW_DEVICE_SN", ""), help="EcoFlow device SN")
    parser.add_argument("--host", default=os.getenv("ECOFLOW_HOST", "https://api-e.ecoflow.com"))
    parser.add_argument(
        "--light-bot-url",
        default=os.getenv("LIGHT_BOT_URL", "http://light-bot:5000/power-status"),
    )
    parser.add_argument("--location", default=os.getenv("LIGHT_BOT_LOCATION", "home"))
    parser.add_argument("--source", default=os.getenv("LIGHT_BOT_SOURCE", "Yegor"))
    parser.add_argument("--interval", type=int, default=int(os.getenv("POLL_INTERVAL_SECONDS", "60")))
    parser.add_argument(
        "--offline-debounce",
        type=int,
        default=int(os.getenv("OFFLINE_DEBOUNCE_COUNT", "3")),
    )
    parser.add_argument(
        "--online-debounce",
        type=int,
        default=int(os.getenv("ONLINE_DEBOUNCE_COUNT", "1")),
    )
    args = parser.parse_args()

    access_key = os.getenv("ECOFLOW_ACCESS_KEY", "").strip()
    secret_key = os.getenv("ECOFLOW_SECRET_KEY", "").strip()
    api_token = os.getenv("API_TOKEN", "").strip()

    if args.list:
        if not access_key or not secret_key:
            logger.error("ECOFLOW_ACCESS_KEY and ECOFLOW_SECRET_KEY are required for --list")
            return 2
        devices = fetch_ecoflow_devices(access_key, secret_key, host=args.host)
        for dev in devices:
            print(
                f"sn={dev.get('sn')} name={dev.get('deviceName')} "
                f"online={dev.get('online')} product={dev.get('productName')}"
            )
        return 0

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    missing = [
        name
        for name, val in (
            ("ECOFLOW_ACCESS_KEY", access_key),
            ("ECOFLOW_SECRET_KEY", secret_key),
            ("ECOFLOW_DEVICE_SN", args.sn),
            ("API_TOKEN", api_token),
        )
        if not val
    ]

    if missing:
        msg = f"EcoFlow sidecar idle: missing required env vars: {', '.join(missing)}"
        if args.once:
            logger.warning(msg)
            return 0
        logger.warning("%s. Sleeping until configured.", msg)
        while not _STOP:
            time.sleep(5)
        return 0

    monitor = DebouncedMonitor(
        offline_threshold=args.offline_debounce,
        online_threshold=args.online_debounce,
    )

    if args.once:
        run_once(
            access_key=access_key,
            secret_key=secret_key,
            host=args.host,
            device_sn=args.sn,
            light_bot_url=args.light_bot_url,
            api_token=api_token,
            location=args.location,
            source=args.source,
            monitor=monitor,
        )
        return 0

    logger.info(
        "Starting EcoFlow sidecar for SN=%s -> %s (location=%s, source=%s, interval=%ss, offline_debounce=%s)",
        args.sn,
        args.light_bot_url,
        args.location,
        args.source,
        args.interval,
        args.offline_debounce,
    )

    while not _STOP:
        try:
            run_once(
                access_key=access_key,
                secret_key=secret_key,
                host=args.host,
                device_sn=args.sn,
                light_bot_url=args.light_bot_url,
                api_token=api_token,
                location=args.location,
                source=args.source,
                monitor=monitor,
            )
        except (urllib.error.URLError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
            logger.warning("Poll cycle failed (keeping previous state): %s", exc)
        except Exception as exc:
            logger.exception("Unexpected error in poll cycle: %s", exc)

        for _ in range(max(1, args.interval)):
            if _STOP:
                break
            time.sleep(1)

    return 0


if __name__ == "__main__":
    sys.exit(main())
