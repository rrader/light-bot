#!/usr/bin/env python3
"""
Sidecar monitor for an EcoFlow Smart Plug via Yegor's Google Apps Script status endpoint.
Polls status (on/off/unknown) with redirect following and forwards confirmed state
and telemetry_timestamp to Light Bot.
Uses only Python standard library so it can run in any minimal container or host.
"""

import argparse
import json
import logging
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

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


def fetch_status_payload(status_url: str, timeout: int = 15) -> Dict[str, Any]:
    """Fetch JSON status payload from the Google Apps Script endpoint (follows redirects)."""
    req = urllib.request.Request(
        status_url,
        headers={"Accept": "application/json"},
        method="GET",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if not isinstance(payload, dict):
        raise RuntimeError(f"Unexpected status payload type: {type(payload).__name__}")
    return payload


def post_light_bot_status(
    url: str,
    api_token: str,
    status: str,
    location: str,
    source: str,
    telemetry_timestamp: Optional[str] = None,
    event_timestamp: Optional[str] = None,
    voltage: Optional[float] = None,
    timeout: int = 10,
) -> None:
    """Send power status update to Light Bot."""
    payload: Dict[str, Any] = {
        "location": location,
        "status": status,
        "source": source,
    }
    if telemetry_timestamp:
        payload["telemetry_timestamp"] = telemetry_timestamp
    if event_timestamp:
        payload["event_timestamp"] = event_timestamp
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

    def __init__(self, offline_threshold: int = 1, online_threshold: int = 1) -> None:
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
    status_url: str,
    light_bot_url: str,
    api_token: str,
    location: str,
    source: str,
    monitor: DebouncedMonitor,
) -> Optional[str]:
    payload = fetch_status_payload(status_url)
    raw_status = str(payload.get("status", "")).strip().lower()
    telemetry_ts = payload.get("telemetry_timestamp")
    if telemetry_ts is not None:
        telemetry_ts = str(telemetry_ts).strip() or None

    event_ts = payload.get("timestamp")
    if event_ts is not None:
        event_ts = str(event_ts).strip() or None

    voltage: Optional[float] = None
    if payload.get("voltage") is not None:
        try:
            voltage = float(payload["voltage"])
        except (ValueError, TypeError):
            voltage = None

    if raw_status == "unknown":
        logger.info(
            "Upstream returned status=unknown (telemetry_timestamp=%s); keeping previous state=%s",
            telemetry_ts,
            monitor.confirmed_status,
        )
        return monitor.confirmed_status

    if raw_status not in ("on", "off"):
        raise RuntimeError(f"Unexpected status value from upstream: {raw_status!r}")

    status = monitor.update(raw_status == "on")
    logger.info(
        "Upstream status=%s telemetry_timestamp=%s (streaks on=%d off=%d) -> confirmed=%s",
        raw_status,
        telemetry_ts,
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
            telemetry_timestamp=telemetry_ts,
            event_timestamp=event_ts,
            voltage=voltage,
        )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description="EcoFlow Smart Plug sidecar for Light Bot")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument(
        "--url",
        default=os.getenv("ECOFLOW_STATUS_URL", ""),
        help="Status endpoint URL (Google Apps Script exec URL)",
    )
    parser.add_argument(
        "--light-bot-url",
        default=os.getenv("LIGHT_BOT_URL", "http://light-bot:5000/power-status"),
    )
    parser.add_argument("--location", default=os.getenv("LIGHT_BOT_LOCATION", "home"))
    parser.add_argument("--source", default=os.getenv("LIGHT_BOT_SOURCE", "Розетка"))
    parser.add_argument("--interval", type=int, default=int(os.getenv("POLL_INTERVAL_SECONDS", "60")))
    parser.add_argument(
        "--offline-debounce",
        type=int,
        default=int(os.getenv("OFFLINE_DEBOUNCE_COUNT", "1")),
    )
    parser.add_argument(
        "--online-debounce",
        type=int,
        default=int(os.getenv("ONLINE_DEBOUNCE_COUNT", "1")),
    )
    args = parser.parse_args()

    status_url = args.url.strip()
    api_token = os.getenv("API_TOKEN", "").strip()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    missing = [
        name
        for name, val in (
            ("ECOFLOW_STATUS_URL", status_url),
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
            status_url=status_url,
            light_bot_url=args.light_bot_url,
            api_token=api_token,
            location=args.location,
            source=args.source,
            monitor=monitor,
        )
        return 0

    logger.info(
        "Starting EcoFlow sidecar -> %s (location=%s, source=%s, interval=%ss, offline_debounce=%s)",
        args.light_bot_url,
        args.location,
        args.source,
        args.interval,
        args.offline_debounce,
    )

    while not _STOP:
        try:
            run_once(
                status_url=status_url,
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
