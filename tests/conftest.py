import os
import pytest

# Set environment variables BEFORE any imports
os.environ['TELEGRAM_BOT_TOKEN'] = 'test_token'
os.environ['TELEGRAM_CHANNEL_ID'] = '@test_channel'
os.environ['API_TOKEN'] = 'test_api_token_123'
os.environ['FLASK_PORT'] = '5000'
os.environ['WATCHDOG_STATUS_FILE'] = 'test_watchdog_status.txt'
os.environ['OUTAGE_NOTIFICATION_DELAY_SECONDS'] = '0'


@pytest.fixture(autouse=True)
def _reset_source_states():
    def _clear():
        try:
            from light_bot.core import server
            if hasattr(server.stats_service, '_get_conn'):
                with server.stats_service._get_conn() as conn:
                    conn.execute('DELETE FROM source_states')
                    conn.commit()
        except Exception:
            pass

    _clear()
    yield
    _clear()
