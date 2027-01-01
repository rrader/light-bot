import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "ecoflow-sidecar" / "ecoflow_plug_monitor.py"
_SPEC = importlib.util.spec_from_file_location("ecoflow_plug_monitor", _SCRIPT_PATH)
ecoflow_plug_monitor = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(ecoflow_plug_monitor)


def test_debounced_monitor_requires_consecutive_offline_polls():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=3, online_threshold=1)

    assert mon.update(True) == "on"
    assert mon.update(False) == "on"
    assert mon.update(False) == "on"
    assert mon.update(True) == "on"
    assert mon.offline_streak == 0
    assert mon.update(False) == "on"
    assert mon.update(False) == "on"
    assert mon.update(False) == "off"


def test_run_once_posts_to_light_bot_with_telemetry_timestamp():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=1, online_threshold=1)
    with patch.object(
        ecoflow_plug_monitor,
        "fetch_status_payload",
        return_value={
            "status": "on",
            "timestamp": "2026-12-31T16:10:10+02:00",
            "telemetry_timestamp": "2026-12-31T19:33:18+02:00",
        },
    ), patch.object(ecoflow_plug_monitor, "post_light_bot_status") as mock_post:
        res = ecoflow_plug_monitor.run_once(
            status_url="https://script.google.com/macros/s/test/exec",
            light_bot_url="http://light-bot:5000/power-status",
            api_token="tok",
            location="home",
            source="Розетка",
            monitor=mon,
        )
    assert res == "on"
    mock_post.assert_called_once_with(
        url="http://light-bot:5000/power-status",
        api_token="tok",
        status="on",
        location="home",
        source="Розетка",
        telemetry_timestamp="2026-12-31T19:33:18+02:00",
        event_timestamp="2026-12-31T16:10:10+02:00",
        voltage=None,
    )


def test_run_once_keeps_previous_state_on_unknown():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=1, online_threshold=1)
    mon.update(True)
    assert mon.confirmed_status == "on"

    with patch.object(
        ecoflow_plug_monitor,
        "fetch_status_payload",
        return_value={
            "status": "unknown",
            "telemetry_timestamp": "2026-12-31T19:35:00+02:00",
        },
    ), patch.object(ecoflow_plug_monitor, "post_light_bot_status") as mock_post:
        res = ecoflow_plug_monitor.run_once(
            status_url="https://script.google.com/macros/s/test/exec",
            light_bot_url="http://light-bot:5000/power-status",
            api_token="tok",
            location="home",
            source="Yegor",
            monitor=mon,
        )

    assert res == "on"
    assert mon.confirmed_status == "on"
    mock_post.assert_not_called()


def test_run_once_raises_on_unexpected_status():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=1, online_threshold=1)
    with patch.object(
        ecoflow_plug_monitor,
        "fetch_status_payload",
        return_value={"status": "weird"},
    ):
        with pytest.raises(RuntimeError, match="Unexpected status"):
            ecoflow_plug_monitor.run_once(
                status_url="https://script.google.com/macros/s/test/exec",
                light_bot_url="http://light-bot:5000/power-status",
                api_token="tok",
                location="home",
                source="Yegor",
                monitor=mon,
            )


def test_main_idles_when_env_missing(monkeypatch):
    monkeypatch.delenv("ECOFLOW_STATUS_URL", raising=False)
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setattr("sys.argv", ["ecoflow_plug_monitor.py", "--once"])
    assert ecoflow_plug_monitor.main() == 0
