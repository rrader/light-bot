import importlib.util
from pathlib import Path
from unittest.mock import patch

_SCRIPT_PATH = Path(__file__).resolve().parent.parent / "ecoflow-sidecar" / "ecoflow_plug_monitor.py"
_SPEC = importlib.util.spec_from_file_location("ecoflow_plug_monitor", _SCRIPT_PATH)
ecoflow_plug_monitor = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(ecoflow_plug_monitor)


def test_debounced_monitor_requires_consecutive_offline_polls():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=3, online_threshold=1)

    assert mon.update(True) == "on"
    # Two transient offline polls keep status as 'on'
    assert mon.update(False) == "on"
    assert mon.update(False) == "on"
    # Recovery resets offline streak
    assert mon.update(True) == "on"
    assert mon.offline_streak == 0
    # Three consecutive offline polls transition to 'off'
    assert mon.update(False) == "on"
    assert mon.update(False) == "on"
    assert mon.update(False) == "off"


def test_is_device_online_matches_sn():
    devices = [
        {"sn": "HW51Z123456", "deviceName": "Smart Plug", "online": 1},
        {"sn": "P321ZE1APJ5P3824", "deviceName": "DELTA 3", "online": 0},
    ]
    assert ecoflow_plug_monitor.is_device_online(devices, "HW51Z123456") is True
    assert ecoflow_plug_monitor.is_device_online(devices, "P321ZE1APJ5P3824") is False
    assert ecoflow_plug_monitor.is_device_online(devices, "UNKNOWN") is None


def test_sign_ecoflow_request_with_params():
    sig_no_params = ecoflow_plug_monitor.sign_ecoflow_request("ak", "sk", "123456", "1000")
    sig_with_params = ecoflow_plug_monitor.sign_ecoflow_request(
        "ak", "sk", "123456", "1000", params={"sn": "PLUG1"}
    )
    assert len(sig_no_params) == 64
    assert len(sig_with_params) == 64
    assert sig_no_params != sig_with_params


def test_run_once_posts_to_light_bot_when_confirmed():
    mon = ecoflow_plug_monitor.DebouncedMonitor(offline_threshold=2, online_threshold=1)
    with patch.object(
        ecoflow_plug_monitor,
        "fetch_ecoflow_devices",
        return_value=[{"sn": "PLUG1", "online": 1}],
    ), patch.object(
        ecoflow_plug_monitor,
        "fetch_ecoflow_voltage",
        return_value=231.5,
    ), patch.object(ecoflow_plug_monitor, "post_light_bot_status") as mock_post:
        res = ecoflow_plug_monitor.run_once(
            access_key="ak",
            secret_key="sk",
            host="https://api-e.ecoflow.com",
            device_sn="PLUG1",
            light_bot_url="http://light-bot:5000/power-status",
            api_token="tok",
            location="home",
            source="Yegor",
            monitor=mon,
        )
    assert res == "on"
    mock_post.assert_called_once_with(
        url="http://light-bot:5000/power-status",
        api_token="tok",
        status="on",
        location="home",
        source="Yegor",
        voltage=231.5,
    )


def test_main_idles_when_env_missing(monkeypatch):
    monkeypatch.delenv("ECOFLOW_ACCESS_KEY", raising=False)
    monkeypatch.delenv("ECOFLOW_SECRET_KEY", raising=False)
    monkeypatch.delenv("ECOFLOW_DEVICE_SN", raising=False)
    monkeypatch.setattr("sys.argv", ["ecoflow_plug_monitor.py", "--once"])
    assert ecoflow_plug_monitor.main() == 0
