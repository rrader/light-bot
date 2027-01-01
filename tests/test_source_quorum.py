from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import pytz

from light_bot.core import server
from light_bot.services.stats_service import StatsService


KYIV_TZ = pytz.timezone("Europe/Kyiv")


@pytest.fixture
def isolated_quorum_env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test_quorum.db")
    status_file = str(tmp_path / "power_status.txt")
    stats = StatsService(db_path=db_path)

    monkeypatch.setattr(server, "stats_service", stats)
    monkeypatch.setattr(server, "WATCHDOG_STATUS_FILE", status_file)
    monkeypatch.setattr(server, "API_TOKEN", "test-token")
    monkeypatch.setattr(server, "SOURCE_STALE_SECONDS", 300)
    monkeypatch.setattr(server, "notify_ha_webhook", lambda *a, **kw: None)
    monkeypatch.setattr(server.outage_alert_manager, "schedule_outage_alert", lambda *a, **kw: None)
    monkeypatch.setattr(server.outage_alert_manager, "cancel", lambda *a, **kw: False)
    monkeypatch.setattr(server.unstable_alert_manager, "cancel", lambda *a, **kw: (False, None, None))
    monkeypatch.setattr(server.telegram_bot, "send_message", AsyncMock(return_value=1))

    return stats, status_file


def _post_status(client, payload):
    return client.post(
        "/power-status",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )


def test_any_on_quorum_keeps_power_on_when_one_source_reports_off(isolated_quorum_env):
    now = KYIV_TZ.localize(datetime(2026, 12, 31, 21, 0, 0))
    client = server.app.test_client()

    with patch.object(server, "_now", return_value=now):
        r1 = _post_status(client, {"location": "home", "source": "Yegor", "status": "on"})
        assert r1.status_code == 200
        assert r1.get_json()["power_status"] == "on"

        # HA reports off (e.g. breaker tripped in Roman's flat), Yegor is still fresh & on
        r2 = _post_status(client, {"location": "home", "source": "ha", "status": "off", "voltage": 0.0})
        assert r2.status_code == 200
        data2 = r2.get_json()
        assert data2["power_status"] == "on"
        assert data2["status_changed"] is False

        # Yegor also reports off -> both fresh sources are off -> building is off
        r3 = _post_status(client, {"location": "home", "source": "Yegor", "status": "off"})
        assert r3.status_code == 200
        data3 = r3.get_json()
        assert data3["power_status"] == "off"
        assert data3["status_changed"] is True


def test_stale_source_expires_after_ttl(isolated_quorum_env):
    t0 = KYIV_TZ.localize(datetime(2026, 12, 31, 21, 0, 0))
    t_stale = t0 + timedelta(seconds=301)
    client = server.app.test_client()

    with patch.object(server, "_now", return_value=t0):
        _post_status(client, {"location": "home", "source": "ha", "status": "on", "voltage": 228.0})
        _post_status(client, {"location": "home", "source": "Yegor", "status": "on"})

    # 301s later: ha has gone silent (>300s TTL), only Yegor reports off -> transitions to off
    with patch.object(server, "_now", return_value=t_stale):
        r = _post_status(client, {"location": "home", "source": "Yegor", "status": "off"})
        assert r.status_code == 200
        data = r.get_json()
        assert data["power_status"] == "off"
        assert data["status_changed"] is True


def test_unstable_vs_on_and_off_quorum(isolated_quorum_env):
    t0 = KYIV_TZ.localize(datetime(2026, 12, 31, 21, 0, 0))
    client = server.app.test_client()

    with patch.object(server, "_now", return_value=t0):
        _post_status(client, {"location": "home", "source": "Yegor", "status": "on"})
        r1 = _post_status(
            client,
            {"location": "home", "source": "ha", "before_relay": True, "after_relay": False, "voltage": 258.0},
        )
        assert r1.get_json()["power_status"] == "on"

        # When Yegor goes off, ha's 'unstable' wins over 'off'
        r2 = _post_status(client, {"location": "home", "source": "Yegor", "status": "off"})
        assert r2.get_json()["power_status"] == "unstable"


def test_out_of_order_telemetry_timestamp_ignored(isolated_quorum_env):
    t0 = KYIV_TZ.localize(datetime(2026, 12, 31, 21, 5, 0))
    client = server.app.test_client()

    with patch.object(server, "_now", return_value=t0):
        r1 = _post_status(
            client,
            {
                "location": "home",
                "source": "Yegor",
                "status": "on",
                "telemetry_timestamp": "2026-12-31T21:05:00+02:00",
            },
        )
        assert r1.get_json()["power_status"] == "on"

        # Older delayed packet arrives for the same source -> ignored
        r2 = _post_status(
            client,
            {
                "location": "home",
                "source": "Yegor",
                "status": "off",
                "telemetry_timestamp": "2026-12-31T21:03:00+02:00",
            },
        )
        assert r2.status_code == 200
        data2 = r2.get_json()
        assert data2.get("ignored_stale") is True
        assert data2["power_status"] == "on"


def test_event_timestamp_used_for_status_change_history(isolated_quorum_env):
    stats, _ = isolated_quorum_env
    t_now = KYIV_TZ.localize(datetime(2027, 1, 1, 10, 0, 30))
    client = server.app.test_client()

    with patch.object(server, "_now", return_value=t_now):
        r1 = _post_status(
            client,
            {
                "location": "home",
                "source": "Розетка",
                "status": "on",
                "event_timestamp": "2027-01-01T09:50:00+02:00",
                "telemetry_timestamp": "2027-01-01T10:00:30+02:00",
            },
        )
        assert r1.status_code == 200
        r2 = _post_status(
            client,
            {
                "location": "home",
                "source": "Розетка",
                "status": "off",
                "event_timestamp": "2027-01-01T09:55:00+02:00",
                "telemetry_timestamp": "2027-01-01T10:00:30+02:00",
            },
        )
        assert r2.status_code == 200

    events = stats.get_recent_events(limit=5, location="home")
    assert events[0].status == "off"
    assert events[0].source == "Розетка"
    assert events[0].timestamp.hour == 9
    assert events[0].timestamp.minute == 55
