import asyncio
import logging
import os
import threading
import requests
from datetime import datetime
from functools import wraps
from typing import Optional, Tuple
from flask import Flask, request, jsonify, render_template, Response
from light_bot.core.bot import telegram_bot, get_webapp_inline_keyboard
from light_bot.core.file_utils import atomic_write_text, read_text
from light_bot.formatters.power_status_formatter import PowerStatusFormatter
from light_bot.formatters.duration_formatter import DurationFormatter
from light_bot.formatters.schedule_formatter import ScheduleFormatter
from light_bot.api.yasno import YasnoScheduleResponse, SlotType, client as yasno_client
from light_bot.config import (
    API_TOKEN, WATCHDOG_STATUS_FILE, TIMEZONE, YASNO_GROUP_CONFIGS, DB_PATH, LOCATIONS,
    get_location_config, HA_WEBHOOK_URL, UNSTABLE_NOTIFICATION_DELAY_SECONDS,
    OUTAGE_NOTIFICATION_DELAY_SECONDS, UNSTABLE_FREQUENT_THRESHOLD,
    UNSTABLE_FREQUENT_WINDOW_SECONDS, UNSTABLE_FREQUENT_COOLDOWN_SECONDS,
    UNSTABLE_STABILIZATION_SECONDS, SOURCE_STALE_SECONDS
)
from light_bot.core.schedule_tools import find_next_outage
from light_bot.services.stats_service import StatsService
from light_bot.services.unstable_alert_manager import UnstableAlertManager
from light_bot.services.outage_alert_manager import OutageAlertManager
from light_bot.core.stats_blueprint import create_stats_blueprint
from light_bot.core.api_blueprint import create_api_blueprint, LLMS_TXT, OPENAPI_SPEC, SWAGGER_HTML
from light_bot.core.nursery_radiator_blueprint import create_nursery_radiator_blueprint

logger = logging.getLogger(__name__)


def _now():
    """Return the current configured local time (overridable in deterministic simulations)."""
    return datetime.now(TIMEZONE)


app = Flask(__name__)
stats_service = StatsService(DB_PATH)
telegram_bot.set_stats_service(stats_service)
unstable_alert_manager = UnstableAlertManager(
    delay_seconds=UNSTABLE_NOTIFICATION_DELAY_SECONDS,
    stats_service=stats_service,
    frequent_threshold=UNSTABLE_FREQUENT_THRESHOLD,
    frequent_window_seconds=UNSTABLE_FREQUENT_WINDOW_SECONDS,
    frequent_cooldown_seconds=UNSTABLE_FREQUENT_COOLDOWN_SECONDS,
    stabilization_seconds=UNSTABLE_STABILIZATION_SECONDS
)
unstable_alert_manager.restore_pending_stabilization_alerts(LOCATIONS)
outage_alert_manager = OutageAlertManager(
    delay_seconds=OUTAGE_NOTIFICATION_DELAY_SECONDS
)
app.register_blueprint(create_stats_blueprint(stats_service))
app.register_blueprint(create_nursery_radiator_blueprint(), url_prefix='/api')


@app.route('/llms.txt', methods=['GET'])
def root_llms_txt():
    """Root discovery for AI models."""
    return Response(LLMS_TXT, mimetype='text/plain; charset=utf-8')


@app.route('/openapi.json', methods=['GET'])
def root_openapi():
    """Root discovery for OpenAPI specification."""
    return jsonify(OPENAPI_SPEC)


@app.route('/docs', methods=['GET'])
def root_docs():
    """Root discovery for interactive Swagger UI."""
    return Response(SWAGGER_HTML, mimetype='text/html')


_loop = None


def get_or_create_eventloop():
    """Get or create event loop for async Telegram operations"""
    global _loop
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            _loop = loop
        return loop
    except RuntimeError:
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)
        return _loop


def require_api_token(f):
    """Decorator to require API token authentication"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        token = request.headers.get('Authorization')

        if not token:
            return jsonify({'error': 'Missing Authorization header'}), 401

        # Support both "Bearer <token>" and plain token
        if token.startswith('Bearer '):
            token = token[7:]

        if token != API_TOKEN:
            return jsonify({'error': 'Invalid API token'}), 403

        return f(*args, **kwargs)

    return decorated_function


def notify_ha_webhook(
    loc,
    status: str,
    timestamp: datetime,
    voltage: Optional[float] = None,
    before_relay: Optional[bool] = None,
    after_relay: Optional[bool] = None,
    source: Optional[str] = None
):
    """Notify dedicated Home Assistant webhook about power status change with low latency."""
    webhook_url = getattr(loc, 'ha_webhook_url', None)
    if not webhook_url:
        return

    def _send():
        try:
            payload = {
                'location': loc.id,
                'status': status,
                'timestamp': timestamp.isoformat()
            }
            if voltage is not None:
                payload['voltage'] = voltage
            if before_relay is not None:
                payload['before_relay'] = before_relay
            if after_relay is not None:
                payload['after_relay'] = after_relay
            if source is not None:
                payload['source'] = source

            resp = requests.post(webhook_url, json=payload, timeout=5)
            logger.info(f"HA webhook sent to dedicated {loc.id} endpoint ({status}): HTTP {resp.status_code}")
        except Exception as e:
            logger.warning(f"Failed to send HA webhook for {loc.id}: {e}")

    threading.Thread(target=_send, daemon=True).start()


def write_power_status(
    status: str,
    file_path: Optional[str] = None,
    voltage: Optional[float] = None,
    before_relay: Optional[bool] = None,
    after_relay: Optional[bool] = None,
    source: Optional[str] = None,
    timestamp: Optional[datetime] = None
):
    """Write power status to file with timestamp and optional telemetry"""
    target_file = file_path or WATCHDOG_STATUS_FILE
    try:
        timestamp = (timestamp or _now()).isoformat()
        lines = [
            status,
            f"Last updated: {timestamp}"
        ]
        if voltage is not None:
            lines.append(f"Voltage: {voltage}")
        if before_relay is not None:
            lines.append(f"Before relay: {str(before_relay).lower()}")
        if after_relay is not None:
            lines.append(f"After relay: {str(after_relay).lower()}")
        if source is not None:
            lines.append(f"Source: {source}")
        content = "\n".join(lines) + "\n"
        atomic_write_text(target_file, content)
        logger.info(f"Power status written to file ({target_file}): {status} (voltage={voltage}, source={source})")
        return True
    except Exception as e:
        logger.error(f"Error writing power status to file ({target_file}): {e}")
        return False


def read_power_status(file_path: Optional[str] = None):
    """Read current power status from file with parsed timestamp and metadata"""
    target_file = file_path or WATCHDOG_STATUS_FILE
    try:
        content = read_text(target_file)
        if content:
            lines = content.split('\n')
            if lines:
                status = lines[0].strip()
                timestamp_line = lines[1].strip() if len(lines) > 1 else 'Unknown'

                # Parse timestamp if available
                timestamp_obj = None
                if timestamp_line.startswith('Last updated: '):
                    try:
                        timestamp_str = timestamp_line.replace('Last updated: ', '')
                        timestamp_obj = datetime.fromisoformat(timestamp_str)
                    except (ValueError, AttributeError) as e:
                        logger.warning(f"Could not parse timestamp: {e}")

                result = {
                    'status': status,
                    'last_updated': timestamp_line,
                    'timestamp': timestamp_obj,
                    'voltage': None,
                    'before_relay': None,
                    'after_relay': None,
                    'source': None
                }

                for line in lines[2:]:
                    line_clean = line.strip()
                    if line_clean.startswith('Voltage: '):
                        try:
                            result['voltage'] = float(line_clean.replace('Voltage: ', ''))
                        except ValueError:
                            pass
                    elif line_clean.startswith('Before relay: '):
                        val = line_clean.replace('Before relay: ', '').lower()
                        result['before_relay'] = (val == 'true')
                    elif line_clean.startswith('After relay: '):
                        val = line_clean.replace('After relay: ', '').lower()
                        result['after_relay'] = (val == 'true')
                    elif line_clean.startswith('Source: '):
                        result['source'] = line_clean.replace('Source: ', '')

                return result
        return {
            'status': 'Unknown',
            'last_updated': 'Never',
            'timestamp': None,
            'voltage': None,
            'before_relay': None,
            'after_relay': None,
            'source': None
        }
    except Exception as e:
        logger.error(f"Error reading power status from file ({target_file}): {e}")
        return {
            'status': 'Error',
            'last_updated': str(e),
            'timestamp': None,
            'voltage': None,
            'before_relay': None,
            'after_relay': None,
            'source': None
        }


# Register comprehensive public API blueprint under /api
app.register_blueprint(create_api_blueprint(stats_service, read_power_status), url_prefix='/api')


def find_effective_power_on_timestamp(
    loc_id: str,
    before_ts: datetime,
    stats_service_inst = None,
    unstable_delay: int = 180
) -> Optional[datetime]:
    """
    Find the timestamp when power actually became ON, walking back through
    any short-lived (< unstable_delay) transient instability blips.
    """
    srv = stats_service_inst or stats_service
    if not srv or not hasattr(srv, 'get_recent_events'):
        return None
    try:
        events = srv.get_recent_events(limit=50, location=loc_id)
        if not events:
            return None
        evs = []
        for e in events:
            e_ts = e.timestamp
            if e_ts is not None:
                if e_ts.tzinfo is None:
                    e_ts = TIMEZONE.localize(e_ts)
                if e_ts < before_ts:
                    evs.append((e_ts, e.status.lower()))

        candidate = None
        for i in range(len(evs)):
            e_ts, st = evs[i]
            if st == 'on':
                candidate = e_ts
            elif st == 'unstable':
                next_ts = evs[i-1][0] if i > 0 else before_ts
                dur = (next_ts - e_ts).total_seconds()
                if dur >= unstable_delay:
                    break
            elif st == 'off':
                break
        return candidate
    except Exception as ex:
        logger.warning(f"Failed to find effective power on timestamp for {loc_id}: {ex}")
        return None


def find_effective_power_off_timestamp(
    loc_id: str,
    before_ts: datetime,
    stats_service_inst = None,
    unstable_delay: int = 180
) -> Optional[datetime]:
    """
    Find the timestamp when power actually went OFF, walking back through
    any short-lived (< unstable_delay) transient relay delays or blips.
    """
    srv = stats_service_inst or stats_service
    if not srv or not hasattr(srv, 'get_recent_events'):
        return None
    try:
        events = srv.get_recent_events(limit=50, location=loc_id)
        if not events:
            return None
        evs = []
        for e in events:
            e_ts = e.timestamp
            if e_ts is not None:
                if e_ts.tzinfo is None:
                    e_ts = TIMEZONE.localize(e_ts)
                if e_ts < before_ts:
                    evs.append((e_ts, e.status.lower()))

        candidate = None
        for i in range(len(evs)):
            e_ts, st = evs[i]
            if st == 'off':
                candidate = e_ts
            elif st == 'unstable':
                next_ts = evs[i-1][0] if i > 0 else before_ts
                dur = (next_ts - e_ts).total_seconds()
                if dur >= unstable_delay:
                    break
            elif st == 'on':
                break
        return candidate
    except Exception as ex:
        logger.warning(f"Failed to find effective power off timestamp for {loc_id}: {ex}")
        return None


def find_next_outage_for_group(group_id: Optional[str] = 'home') -> Optional[Tuple[str, str, bool]]:
    """Find next scheduled outage for a specific group (Yasno or VOE)."""
    if not group_id:
        return None
    try:
        group_config = next((g for g in YASNO_GROUP_CONFIGS if g.id == group_id), None)
        if not group_config:
            logger.warning(f"No group with id='{group_id}' found in YASNO_GROUP_CONFIGS")
            return None

        # Fetch schedule from the appropriate provider
        if getattr(group_config, 'provider', None) == 'voe' or group_config.city.lower() in ('vinnytsia', 'voe'):
            from light_bot.api.voe import client as voe_client
            schedule_data = voe_client.update()
        else:
            schedule_data = yasno_client.update()

        if schedule_data and group_config.group:
            try:
                next_outage_info = find_next_outage(schedule_data, group_config.group, city=group_config.city)
                if not next_outage_info:
                    return None

                start_dt, end_dt = next_outage_info
                start_time = start_dt.strftime('%H:%M')
                end_time = end_dt.strftime('%H:%M')
                now = datetime.now(TIMEZONE)
                is_today = start_dt.date() == now.date()
                return (start_time, end_time, is_today)
            except Exception as e:
                logger.error(f"Error finding next outage for group {group_id}: {e}")
                return None
        else:
            logger.warning(f"Group '{group_id}' has no group number configured")
    except Exception as e:
        logger.warning(f"Could not fetch next outage info for group {group_id}: {e}")

    return None


def find_next_outage_home() -> Optional[Tuple[str, str, bool]]:
    """Find the next scheduled outage (home group only)"""
    return find_next_outage_for_group('home')


@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint"""
    return jsonify({'status': 'ok'}), 200


def _parse_power_request(data: dict):
    """
    Parse request data supporting:
    - before_relay / before-relay (bool)
    - after_relay / after-relay (bool)
    - voltage / napruga (float)
    - source (str)
    - status (str: on, off, unstable)
    """
    if not isinstance(data, dict):
        return None, None, None, None, None, "Expected JSON object"

    voltage_raw = data.get('voltage') if 'voltage' in data else data.get('napruga')
    voltage = None
    if voltage_raw is not None:
        try:
            voltage = float(voltage_raw)
        except (ValueError, TypeError):
            pass

    source = data.get('source')
    if source is not None:
        source = str(source).strip()

    def _parse_bool(val):
        if val is None:
            return None
        if isinstance(val, bool):
            return val
        s = str(val).lower()
        if s in ('true', '1', 'on', 'yes'):
            return True
        if s in ('false', '0', 'off', 'no'):
            return False
        return None

    raw_before = data.get('before_relay') if 'before_relay' in data else data.get('before-relay')
    raw_after = data.get('after_relay') if 'after_relay' in data else data.get('after-relay')

    before_relay = _parse_bool(raw_before)
    after_relay = _parse_bool(raw_after)

    # State resolution logic:
    if before_relay is not None and after_relay is not None:
        if before_relay and after_relay:
            resolved_status = 'on'
        elif before_relay and not after_relay:
            resolved_status = 'unstable'
        elif not before_relay and after_relay:
            # Impossible state
            return None, voltage, source, before_relay, after_relay, "Impossible state: after_relay cannot be True when before_relay is False"
        else:
            resolved_status = 'off'
    elif 'status' in data:
        raw_status = data['status'].lower() if isinstance(data['status'], str) else str(data['status']).lower()
        if raw_status not in ['on', 'off', 'unstable']:
            return None, voltage, source, before_relay, after_relay, f"Invalid status: {raw_status}. Must be 'on', 'off', or 'unstable'"
        resolved_status = raw_status
    else:
        return None, voltage, source, before_relay, after_relay, "Missing required field: status"

    return resolved_status, voltage, source, before_relay, after_relay, None


_location_locks: dict[str, threading.Lock] = {}
_location_locks_guard = threading.Lock()
_STATUS_QUORUM_RANK = {'on': 2, 'unstable': 1, 'off': 0}


def _get_location_lock(location_id: str) -> threading.Lock:
    with _location_locks_guard:
        lock = _location_locks.get(location_id)
        if lock is None:
            lock = threading.Lock()
            _location_locks[location_id] = lock
        return lock


def _resolve_quorum_state(
    fresh_states: list[dict],
    incoming_status: str,
    incoming_source: Optional[str],
    incoming_voltage: Optional[float],
    incoming_before_relay: Optional[bool],
    incoming_after_relay: Optional[bool],
):
    """
    Any-ON quorum across fresh sources:
    - 'on' if any fresh source reports 'on'
    - 'unstable' if none report 'on' and at least one reports 'unstable'
    - 'off' only if all fresh sources report 'off'
    """
    if not fresh_states:
        return (
            incoming_status,
            incoming_voltage,
            incoming_source,
            incoming_before_relay,
            incoming_after_relay,
        )

    best_rank = max(_STATUS_QUORUM_RANK.get(s['status'], 0) for s in fresh_states)
    winners = [s for s in fresh_states if _STATUS_QUORUM_RANK.get(s['status'], 0) == best_rank]

    # Prefer a winning source that carries voltage telemetry (e.g. 'ha'), then most recent update
    winners.sort(
        key=lambda s: (
            1 if s.get('voltage') is not None else 0,
            s.get('updated_at') or '',
        ),
        reverse=True,
    )
    rep = winners[0]
    rep_source = None if rep['source'] == 'default' and incoming_source is None else rep['source']
    return (
        rep['status'],
        rep.get('voltage'),
        rep_source,
        rep.get('before_relay'),
        rep.get('after_relay'),
    )


def _parse_telemetry_timestamp(raw_ts: Optional[str]) -> Optional[datetime]:
    """Parse optional ISO 8601 telemetry_timestamp into TIMEZONE-aware datetime."""
    if not raw_ts or not isinstance(raw_ts, str):
        return None
    s = raw_ts.strip()
    if not s:
        return None
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            return TIMEZONE.localize(dt)
        return dt.astimezone(TIMEZONE)
    except (ValueError, TypeError):
        return None


def _handle_power_status_update(
    status: str,
    location_id: Optional[str] = None,
    is_legacy_post: bool = False,
    voltage: Optional[float] = None,
    source: Optional[str] = None,
    before_relay: Optional[bool] = None,
    after_relay: Optional[bool] = None,
    voltage_min: Optional[float] = None,
    voltage_max: Optional[float] = None,
    telemetry_timestamp: Optional[datetime] = None,
    event_timestamp: Optional[datetime] = None,
):
    """Internal helper to process power status update for any location."""
    if status not in ['on', 'off', 'unstable']:
        return jsonify({'error': 'Status must be "on", "off", or "unstable"'}), 400

    loc = get_location_config(location_id)
    if not loc:
        return jsonify({'error': f'Unknown location: {location_id}'}), 404

    target_file = None if loc.id == 'home' else loc.status_file
    with _get_location_lock(loc.id):
        return _handle_power_status_update_locked(
            loc=loc,
            target_file=target_file,
            status=status,
            is_legacy_post=is_legacy_post,
            voltage=voltage,
            source=source,
            before_relay=before_relay,
            after_relay=after_relay,
            voltage_min=voltage_min,
            voltage_max=voltage_max,
            telemetry_timestamp=telemetry_timestamp,
            event_timestamp=event_timestamp,
        )


def _handle_power_status_update_locked(
    loc,
    target_file: Optional[str],
    status: str,
    is_legacy_post: bool = False,
    voltage: Optional[float] = None,
    source: Optional[str] = None,
    before_relay: Optional[bool] = None,
    after_relay: Optional[bool] = None,
    voltage_min: Optional[float] = None,
    voltage_max: Optional[float] = None,
    telemetry_timestamp: Optional[datetime] = None,
    event_timestamp: Optional[datetime] = None,
):
    """Locked implementation of power status update for a location."""
    now_ts = _now()
    reading_ts = telemetry_timestamp or now_ts
    event_ts = event_timestamp if (event_timestamp and event_timestamp <= now_ts) else now_ts

    # Record telemetry reading to voltage_readings table
    stats_service.record_reading(
        timestamp=reading_ts,
        location=loc.id,
        voltage=voltage,
        before_relay=before_relay,
        after_relay=after_relay,
        source=source,
        voltage_min=voltage_min,
        voltage_max=voltage_max
    )

    # Update per-source state and reject out-of-order stale telemetry for the same source
    if hasattr(stats_service, 'upsert_source_state') and hasattr(stats_service, 'get_fresh_source_states'):
        accepted = stats_service.upsert_source_state(
            location=loc.id,
            source=source,
            status=status,
            updated_at=now_ts,
            voltage=voltage,
            before_relay=before_relay,
            after_relay=after_relay,
            telemetry_timestamp=telemetry_timestamp,
        )
        if not accepted:
            current_status = read_power_status(target_file)
            cur_str = current_status.get('status', status) if current_status else status
            resp = {
                'status': 'success',
                'power_status': cur_str,
                'status_changed': False,
                'notification_sent': False,
                'ignored_stale': True,
            }
            if not is_legacy_post:
                resp['location'] = loc.id
            return jsonify(resp), 200

        fresh_states = stats_service.get_fresh_source_states(
            loc.id, now_ts, SOURCE_STALE_SECONDS
        )
        status, voltage, source, before_relay, after_relay = _resolve_quorum_state(
            fresh_states,
            status,
            source,
            voltage,
            before_relay,
            after_relay,
        )

    # Check if status actually changed
    current_status = read_power_status(target_file)
    status_changed = current_status.get('status', '').lower() != status if current_status else True

    # Calculate duration if we have a previous timestamp AND status changed
    duration_text = None
    if status_changed and current_status.get('timestamp'):
        try:
            current_timestamp = event_ts
            previous_timestamp = current_status['timestamp']

            # Ensure both timestamps are timezone-aware
            if previous_timestamp.tzinfo is None:
                # Timestamp is naive, assume it's in our configured timezone
                previous_timestamp = TIMEZONE.localize(previous_timestamp)
            elif previous_timestamp.tzinfo != current_timestamp.tzinfo:
                # Different timezone, convert to our configured timezone
                previous_timestamp = previous_timestamp.astimezone(TIMEZONE)

            duration = current_timestamp - previous_timestamp

            # Ignore negative durations (clock skew/system time changes)
            if duration.total_seconds() < 0:
                logger.warning(f"Negative duration detected ({duration.total_seconds()}s), skipping duration display")
                duration_text = None
            else:
                duration_text = DurationFormatter.format_duration(duration)
                logger.info(f"Duration calculated for {loc.id}: {duration_text}")

        except (TypeError, ValueError) as e:
            logger.error(f"Error calculating duration (timestamp issue): {e}")
            duration_text = None
        except Exception as e:
            logger.error(f"Unexpected error calculating duration: {e}", exc_info=True)
            duration_text = None

    # Write status to file
    if status_changed:
        if not write_power_status(
            status,
            target_file,
            voltage=voltage,
            before_relay=before_relay,
            after_relay=after_relay,
            source=source,
            timestamp=event_ts,
        ):
            return jsonify({'error': 'Failed to write status to file'}), 500
        
        # Record event in DB
        stats_service.record_event(
            status=status,
            timestamp=event_ts,
            location=loc.id,
            voltage=voltage,
            source=source,
            before_relay=before_relay,
            after_relay=after_relay
        )
    else:
        # Status unchanged: preserve timestamp while keeping latest telemetry fresh
        prev_ts = current_status.get('last_updated')
        tf = target_file or WATCHDOG_STATUS_FILE
        try:
            ts_str = prev_ts if prev_ts and prev_ts != 'Unknown' else f"Last updated: {now_ts.isoformat()}"
            if not ts_str.startswith('Last updated: '):
                ts_str = f"Last updated: {ts_str}"
            lines = [status, ts_str]
            if voltage is not None:
                lines.append(f"Voltage: {voltage}")
            if before_relay is not None:
                lines.append(f"Before relay: {str(before_relay).lower()}")
            if after_relay is not None:
                lines.append(f"After relay: {str(after_relay).lower()}")
            if source is not None:
                lines.append(f"Source: {source}")
            atomic_write_text(tf, "\n".join(lines) + "\n")
        except Exception as e:
            logger.warning(f"Failed to update metadata in status file: {e}")

    # Track intermediate voltage in unstable alert manager if pending or active
    unstable_alert_manager.record_voltage(loc.id, voltage)

    # Only send notification if status changed
    notification_sent = False
    if status_changed:
        timestamp = event_ts
        loc_display_name = None if loc.id == 'home' else loc.name
        prev_status_str = current_status.get('status', '').lower() if current_status else ''
        was_unstable = (prev_status_str == 'unstable')
        was_off = (prev_status_str == 'off')
        message = None

        if status == 'on':
            unstable_alert_was_sent, min_v, max_v = unstable_alert_manager.cancel(loc.id)
            outage_alert_was_sent = outage_alert_manager.cancel(loc.id)

            # Check duration from current_status timestamp to prevent false suppression across restarts
            last_ts = current_status.get('timestamp') if current_status else None
            unstable_duration_sec = 0.0
            off_duration_sec = 0.0
            if last_ts and isinstance(last_ts, datetime):
                if last_ts.tzinfo is None:
                    last_ts = last_ts.replace(tzinfo=TIMEZONE)
                elapsed = max(0.0, (now_ts - last_ts).total_seconds())
                if was_unstable:
                    unstable_duration_sec = elapsed
                elif was_off:
                    off_duration_sec = elapsed

            # Sustained if alert was explicitly fired OR duration was >= delay_seconds
            sustained_instability = unstable_alert_was_sent or (was_unstable and unstable_duration_sec >= unstable_alert_manager.delay_seconds)
            sustained_outage = outage_alert_was_sent or (was_off and off_duration_sec >= outage_alert_manager.delay_seconds)
            effective_was_unstable = was_unstable and sustained_instability

            # Check previous event before instability to know if light was OFF beforehand
            prior_was_off = False
            prior_off_timestamp = None
            if was_unstable and stats_service:
                try:
                    # Fetch recent events for this location to see what was before 'unstable'
                    recent_events = stats_service.get_recent_events(limit=20, location=loc.id)
                    # Filter events older than last_ts (skip the newly recorded event and current unstable event)
                    for ev in recent_events:
                        ev_ts = ev.timestamp
                        if ev_ts is not None:
                            if ev_ts.tzinfo is None:
                                ev_ts = TIMEZONE.localize(ev_ts)
                            if last_ts and ev_ts >= last_ts:
                                continue
                            if ev_ts >= now_ts:
                                continue
                        ev_status = ev.status.lower()
                        if ev_status == 'unstable':
                            continue
                        if ev_status == 'off':
                            prior_was_off = True
                            prior_off_timestamp = ev.timestamp
                        break
                except Exception as ex:
                    logger.warning(f"Failed to check prior event for {loc.id}: {ex}")

            if effective_was_unstable and not prior_was_off:
                # Treat recovery as confirmed only after a full hour without another trip.
                unstable_alert_manager.schedule_stabilization_alert(
                    loc,
                    voltage=voltage,
                    min_voltage=min_v,
                    max_voltage=max_v,
                    timestamp=now_ts,
                )
                message = None
            elif was_unstable and not sustained_instability and not prior_was_off:
                # Voltage spike was truly short-lived (< delay_seconds) when power was already ON,
                # and alert was never sent: suppress Telegram message so user is not spammed.
                logger.info(
                    f"Short-lived voltage instability resolved for {loc.id} without notification "
                    f"(spike lasted {unstable_duration_sec:.1f}s < {unstable_alert_manager.delay_seconds}s)"
                )
                message = None
            elif was_off and not sustained_outage:
                # Outage was a brief sub-minute glitch (< delay_seconds), and alert was never sent.
                # Suppress Telegram message so user is not spammed.
                logger.info(
                    f"Short-lived outage glitch resolved for {loc.id} without notification "
                    f"(glitch lasted {off_duration_sec:.1f}s < {outage_alert_manager.delay_seconds}s)"
                )
                message = None
            else:
                # If prior state was OFF, power actually came back after an outage (with a brief relay delay)!
                # In that case, format duration based on the total outage time from prior_off_timestamp.
                effective_was_unstable = was_unstable and sustained_instability
                effective_duration_text = duration_text
                effective_off_ts = None
                if was_unstable:
                    effective_off_ts = find_effective_power_off_timestamp(
                        loc.id,
                        before_ts=now_ts,
                        stats_service_inst=stats_service,
                        unstable_delay=unstable_alert_manager.delay_seconds
                    )
                    if effective_off_ts is None and prior_was_off and prior_off_timestamp:
                        effective_off_ts = prior_off_timestamp

                if effective_off_ts:
                    try:
                        if effective_off_ts.tzinfo is None:
                            effective_off_ts = TIMEZONE.localize(effective_off_ts)
                        outage_dur = now_ts - effective_off_ts
                        if outage_dur.total_seconds() >= 0:
                            effective_duration_text = DurationFormatter.format_duration(outage_dur)
                    except Exception as e:
                        logger.warning(f"Failed to calculate full outage duration: {e}")

                if effective_was_unstable and (min_v is None or max_v is None) and stats_service and last_ts:
                    db_min, db_max = stats_service.get_voltage_extrema(loc.id, since=last_ts)
                    if db_min is not None and min_v is None:
                        min_v = db_min
                    if db_max is not None and max_v is None:
                        max_v = db_max

                next_outage_info = find_next_outage_for_group(loc.yasno_group) if loc.yasno_group else None

                if next_outage_info:
                    start_time, end_time, is_today = next_outage_info
                    message = PowerStatusFormatter.format_power_on_message(
                        timestamp,
                        effective_duration_text,
                        next_outage_start=start_time,
                        next_outage_end=end_time,
                        is_today=is_today,
                        location_name=loc_display_name,
                        voltage=voltage,
                        was_unstable=effective_was_unstable,
                        min_voltage=min_v if effective_was_unstable else None,
                        max_voltage=max_v if effective_was_unstable else None
                    )
                else:
                    message = PowerStatusFormatter.format_power_on_message(
                        timestamp,
                        effective_duration_text,
                        location_name=loc_display_name,
                        voltage=voltage,
                        was_unstable=effective_was_unstable,
                        min_voltage=min_v if effective_was_unstable else None,
                        max_voltage=max_v if effective_was_unstable else None
                    )
        elif status == 'unstable':
            outage_alert_manager.cancel(loc.id)
            # Schedule delayed alert to filter out short-lived spikes;
            # will pick extreme voltage (furthest from 230V) if sustained.
            unstable_alert_manager.schedule_unstable_alert(
                loc,
                timestamp=now_ts,
                duration_text=duration_text,
                voltage=voltage
            )
            message = None
            logger.info(
                f"Status changed to unstable for {loc.id}, Telegram notification delayed by "
                f"{unstable_alert_manager.delay_seconds}s to filter short spikes"
            )
        else:
            # status == 'off'
            unstable_alert_was_sent, min_v, max_v = unstable_alert_manager.cancel(loc.id)
            unstable_alert_manager.cancel_stabilization_alert(loc.id)

            last_ts = current_status.get('timestamp') if current_status else None
            unstable_duration_sec = 0.0
            if last_ts and isinstance(last_ts, datetime):
                if last_ts.tzinfo is None:
                    last_ts = last_ts.replace(tzinfo=TIMEZONE)
                if was_unstable:
                    unstable_duration_sec = max(0.0, (now_ts - last_ts).total_seconds())

            sustained_instability = unstable_alert_was_sent or (was_unstable and unstable_duration_sec >= unstable_alert_manager.delay_seconds)

            # Check previous event before instability to know if light was already OFF or ON beforehand
            prior_was_off = False
            prior_was_on = False
            prior_on_timestamp = None
            if was_unstable and stats_service:
                try:
                    recent_events = stats_service.get_recent_events(limit=20, location=loc.id)
                    for ev in recent_events:
                        ev_ts = ev.timestamp
                        if ev_ts is not None:
                            if ev_ts.tzinfo is None:
                                ev_ts = TIMEZONE.localize(ev_ts)
                            if last_ts and ev_ts >= last_ts:
                                continue
                            if ev_ts >= now_ts:
                                continue
                        ev_status = ev.status.lower()
                        if ev_status == 'unstable':
                            continue
                        if ev_status == 'off':
                            prior_was_off = True
                        elif ev_status == 'on':
                            prior_was_on = True
                            prior_on_timestamp = ev.timestamp
                        break
                except Exception as ex:
                    logger.warning(f"Failed to check prior event for {loc.id}: {ex}")

            if was_unstable and prior_was_off and not sustained_instability:
                # Power was already OFF before this short-lived voltage spike; suppress duplicate outage alert
                logger.info(
                    f"Short-lived voltage instability resolved back to off for {loc.id} without notification "
                    f"(spike lasted {unstable_duration_sec:.1f}s, outage was already active)"
                )
            else:
                effective_duration_text = duration_text
                effective_on_ts = None
                if was_unstable:
                    effective_on_ts = find_effective_power_on_timestamp(
                        loc.id,
                        before_ts=now_ts,
                        stats_service_inst=stats_service,
                        unstable_delay=unstable_alert_manager.delay_seconds
                    )
                    if effective_on_ts is None and prior_was_on and prior_on_timestamp:
                        effective_on_ts = prior_on_timestamp

                if effective_on_ts:
                    try:
                        if effective_on_ts.tzinfo is None:
                            effective_on_ts = TIMEZONE.localize(effective_on_ts)
                        power_on_dur = now_ts - effective_on_ts
                        if power_on_dur.total_seconds() >= 0:
                            effective_duration_text = DurationFormatter.format_duration(power_on_dur)
                    except Exception as e:
                        logger.warning(f"Failed to calculate full power-on duration: {e}")

                outage_alert_manager.schedule_outage_alert(
                    loc,
                    timestamp=now_ts,
                    duration_text=effective_duration_text,
                    voltage=voltage
                )
                if outage_alert_manager.delay_seconds <= 0:
                    notification_sent = True
                logger.info(
                    f"Status changed to off for {loc.id}, Telegram notification delayed by "
                    f"{outage_alert_manager.delay_seconds}s to filter transient glitches "
                    f"(effective duration on: {effective_duration_text})"
                )
            message = None

        if message:
            loop = get_or_create_eventloop()
            keyboard = get_webapp_inline_keyboard(loc.id)
            if loc.channel_id and loc.channel_id != telegram_bot.channel_id:
                coro = telegram_bot.send_message(message, chat_id=loc.channel_id, reply_markup=keyboard)
            else:
                coro = telegram_bot.send_message(message, reply_markup=keyboard)
            loop.run_until_complete(coro)
            notification_sent = True
            logger.info(f"Status changed to {status} for {loc.id}, notification sent")
            if stats_service and hasattr(stats_service, 'set_notification_state'):
                stats_service.set_notification_state(loc.id, 'on', timestamp)

        # Notify Home Assistant dedicated webhook
        notify_ha_webhook(
            loc,
            status,
            timestamp,
            voltage=voltage,
            before_relay=before_relay,
            after_relay=after_relay,
            source=source
        )
    else:
        logger.info(f"Status unchanged ({status}) for {loc.id}, no notification sent")

    response_data = {
        'status': 'success',
        'power_status': status,
        'status_changed': status_changed,
        'notification_sent': notification_sent
    }
    if voltage is not None:
        response_data['voltage'] = voltage
    if before_relay is not None:
        response_data['before_relay'] = before_relay
    if after_relay is not None:
        response_data['after_relay'] = after_relay
    if source is not None:
        response_data['source'] = source
    if not is_legacy_post:
        response_data['location'] = loc.id

    return jsonify(response_data), 200


@app.route('/power-status', methods=['POST'])
@require_api_token
def update_power_status():
    """
    Update power status and send notification to Telegram channel

    Expected JSON body (supports both legacy and dual-relay reporting):
    {
        "status": "on" | "off" | "unstable",
        "before_relay": true | false,
        "after_relay": true | false,
        "voltage": 228.0,
        "source": "ha",
        "location": "home" (optional)
    }

    Requires Authorization header with API token
    """
    try:
        data = request.get_json()
        if data is None:
            return jsonify({'error': 'Missing required field: status'}), 400

        resolved_status, voltage, source, before_relay, after_relay, err = _parse_power_request(data)
        if err:
            return jsonify({'error': err}), 400

        voltage_min = None
        if 'voltage_min' in data and data['voltage_min'] is not None:
            try:
                voltage_min = float(data['voltage_min'])
            except (ValueError, TypeError):
                pass

        voltage_max = None
        if 'voltage_max' in data and data['voltage_max'] is not None:
            try:
                voltage_max = float(data['voltage_max'])
            except (ValueError, TypeError):
                pass

        loc_id = data.get('location')
        is_legacy = (loc_id is None or loc_id.lower() == 'home')
        telemetry_ts = _parse_telemetry_timestamp(data.get('telemetry_timestamp'))
        event_ts = _parse_telemetry_timestamp(data.get('event_timestamp'))

        return _handle_power_status_update(
            resolved_status,
            loc_id,
            is_legacy_post=is_legacy,
            voltage=voltage,
            source=source,
            before_relay=before_relay,
            after_relay=after_relay,
            voltage_min=voltage_min,
            voltage_max=voltage_max,
            telemetry_timestamp=telemetry_ts,
            event_timestamp=event_ts,
        )

    except Exception as e:
        logger.error(f"Error updating power status: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/power-status/<location_id>', methods=['POST'])
@require_api_token
def update_location_power_status(location_id: str):
    """
    Update power status for a specific location.

    Expected JSON body:
    {
        "status": "on" | "off" | "unstable",
        "before_relay": true | false,
        "after_relay": true | false,
        "voltage": 228.0,
        "source": "ha"
    }
    """
    try:
        data = request.get_json()
        if data is None:
            return jsonify({'error': 'Missing required field: status'}), 400

        resolved_status, voltage, source, before_relay, after_relay, err = _parse_power_request(data)
        if err:
            return jsonify({'error': err}), 400

        voltage_min = None
        if 'voltage_min' in data and data['voltage_min'] is not None:
            try:
                voltage_min = float(data['voltage_min'])
            except (ValueError, TypeError):
                pass

        voltage_max = None
        if 'voltage_max' in data and data['voltage_max'] is not None:
            try:
                voltage_max = float(data['voltage_max'])
            except (ValueError, TypeError):
                pass

        telemetry_ts = _parse_telemetry_timestamp(data.get('telemetry_timestamp'))
        event_ts = _parse_telemetry_timestamp(data.get('event_timestamp'))

        return _handle_power_status_update(
            resolved_status,
            location_id,
            is_legacy_post=False,
            voltage=voltage,
            source=source,
            before_relay=before_relay,
            after_relay=after_relay,
            voltage_min=voltage_min,
            voltage_max=voltage_max,
            telemetry_timestamp=telemetry_ts,
            event_timestamp=event_ts,
        )

    except Exception as e:
        logger.error(f"Error updating power status for location {location_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/power-status', methods=['GET'])
@require_api_token
def get_power_status():
    """
    Get current power status for default location (home)

    Requires Authorization header with API token
    """
    try:
        status = read_power_status()
        resp = dict(status)
        if resp.get('timestamp') and hasattr(resp['timestamp'], 'isoformat'):
            resp['timestamp'] = resp['timestamp'].isoformat()
        return jsonify(resp), 200
    except Exception as e:
        logger.error(f"Error getting power status: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/power-status/<location_id>', methods=['GET'])
@require_api_token
def get_location_power_status(location_id: str):
    """
    Get current power status for a specific location

    Requires Authorization header with API token
    """
    try:
        loc = get_location_config(location_id)
        if not loc:
            return jsonify({'error': f'Unknown location: {location_id}'}), 404

        target_file = None if loc.id == 'home' else loc.status_file
        status = read_power_status(target_file)
        resp = {
            'location': loc.id,
            'name': loc.name,
            'status': status.get('status'),
            'last_updated': status.get('last_updated'),
            'timestamp': status.get('timestamp').isoformat() if status.get('timestamp') else None
        }
        if status.get('voltage') is not None:
            resp['voltage'] = status.get('voltage')
        if status.get('before_relay') is not None:
            resp['before_relay'] = status.get('before_relay')
        if status.get('after_relay') is not None:
            resp['after_relay'] = status.get('after_relay')
        if status.get('source') is not None:
            resp['source'] = status.get('source')
        return jsonify(resp), 200
    except Exception as e:
        logger.error(f"Error getting power status for location {location_id}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/locations', methods=['GET'])
@require_api_token
def list_locations():
    """
    List all configured locations with their current status

    Requires Authorization header with API token
    """
    try:
        result = []
        for loc in LOCATIONS.values():
            target_file = None if loc.id == 'home' else loc.status_file
            st = read_power_status(target_file)
            result.append({
                'id': loc.id,
                'name': loc.name,
                'status': st.get('status'),
                'last_updated': st.get('last_updated'),
                'yasno_group': loc.yasno_group
            })
        return jsonify({'locations': result}), 200
    except Exception as e:
        logger.error(f"Error listing locations: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/schedule-history/<group_id>', methods=['GET'])
def schedule_history(group_id: str):
    """Render schedule history for a group"""
    try:
        history = stats_service.get_schedule_history(group_id)
        return render_template('schedule_history.html', history=history, group_id=group_id)
    except Exception as e:
        logger.error(f"Error getting schedule history: {e}")
        return "Error", 500


def run_server(port=5000):
    """Run the Flask server"""
    logger.info(f"Starting Flask server on port {port}")
    app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)
