"""Read-only power audit, executed inside an existing paper-trading Machine.

Only GETs the paper broker and reads journals. Never imports the trading worker,
submits orders, changes state, or prints credentials/account balances.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
PAPER = 'https://paper-api.alpaca.markets'


def moment(value):
    value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Timezone required')
    return value


def calendar_gate(clock, calendar, now):
    """Return a wake deadline and stop blockers, using exchange-local sessions."""
    blockers = []
    if not 0 <= (now - moment(clock['timestamp'])).total_seconds() <= 60:
        blockers.append('broker_clock_not_fresh')
    if clock['is_open'] is not False:
        blockers.append('market_not_confirmed_closed')
    if not calendar or not isinstance(calendar, list):
        raise ValueError('Calendar missing')
    sessions = []
    for row in calendar:
        opened = datetime.fromisoformat(row['date'] + 'T' + row['open']).replace(tzinfo=ET)
        closed = datetime.fromisoformat(row['date'] + 'T' + row['close']).replace(tzinfo=ET)
        if opened >= closed:
            raise ValueError('Invalid calendar')
        sessions.append((opened, closed))
        if opened - timedelta(hours=1) <= now < closed + timedelta(minutes=30):
            blockers.append('trading_or_closeout_window')
    next_open = moment(clock['next_open'])
    if next_open <= now or next_open > now + timedelta(days=7):
        raise ValueError('Next open invalid')
    if next_open != min(opened for opened, _ in sessions if opened > now):
        raise ValueError('Clock and calendar disagree')
    wake = next_open - timedelta(hours=1)
    if now >= wake:
        blockers.append('market_preparation_window')
    completed = max(closed.date().isoformat() for _, closed in sessions if closed <= now)
    return wake, completed, blockers


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Redirect refused')


def paper_reader(profile, market=False):
    if profile == 'core':
        keys = json.loads(os.environ['ALPACA_PAPER_CONFIG'])
        key, secret = keys['key_id'], keys['secret_key']
    else:
        if os.environ.get('LEGION_ENVIRONMENT') != 'paper':
            raise ValueError('Not paper')
        key, secret = os.environ['ALPACA_API_KEY'], os.environ['ALPACA_SECRET_KEY']
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

    def get(path, **params):
        url = ('https://data.alpaca.markets' if market else PAPER) + path + ('?' + urllib.parse.urlencode(params) if params else '')
        request = urllib.request.Request(url, headers={
            'APCA-API-KEY-ID': key.strip(), 'APCA-API-SECRET-KEY': secret.strip()})
        with opener.open(request, timeout=5) as response:
            return json.load(response)
    return get


def core_snapshot():
    names = ('core-config.json', 'core-state.json', 'core-reference-state.json',
             'core-reference-orders.json', 'core-status.json')
    snapshot = {}
    for name in names:
        try:
            snapshot[name] = (Path('/data') / name).read_bytes()
        except FileNotFoundError:
            snapshot[name] = None
    return snapshot


def snapshot_stable(profile, before, after):
    if profile == 'core':
        # Status is expected to refresh while the independent journals stay flat.
        return all(before[name] == after[name] for name in before if name != 'core-status.json')
    return before == after


def enceladus_snapshot():
    # mode=ro cannot create a missing database; query_only also rejects writes.
    with sqlite3.connect('file:/data/s2.sqlite3?mode=ro', uri=True, timeout=2) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        states = db.execute('SELECT account, day, version, payload FROM states').fetchall()
        sessions = db.execute('SELECT account, owner, status, observed_at FROM sessions').fetchall()
    if len(states) != 1 or len(sessions) != 1 or states[0][0] != 'beta' or sessions[0][0] != 'beta':
        raise ValueError('Unexpected state accounts')
    return states[0], sessions[0]


def enceladus_blockers(snapshot, completed_day, now, heartbeat_time):
    state_row, session = snapshot
    state = json.loads(state_row[3])
    reasons = []
    if state['version'] not in (1, 2, 3):
        reasons.append('unknown_state_schema')
    if state['market_day'] != state_row[1] or state_row[1] != completed_day:
        reasons.append('session_state_not_completed_day')
    if session[2] not in ('completed_flat', 'completed'):
        reasons.append('worker_not_completed')
    finished = moment(session[3])
    if finished.astimezone(ET).date().isoformat() != completed_day or finished > now:
        reasons.append('worker_completion_date_invalid')
    if not 0 <= now.timestamp() - heartbeat_time <= 60:
        reasons.append('supervisor_not_fresh')
    for key in ('positions', 'pending_entries'):
        if not isinstance(state[key], dict) or state[key]:
            reasons.append(key + '_not_empty')
    for key in ('entry_reservations', 'prior_day_positions', 'prior_day_pending_entries', 'pending_signals'):
        value = state.get(key, {})
        if not isinstance(value, dict) or value:
            reasons.append(key + '_not_empty')
    return reasons


def probe(profile, core_assess=None):
    started = datetime.now(timezone.utc)
    snapshot_fn = core_snapshot if profile == 'core' else enceladus_snapshot
    before = snapshot_fn()
    get = paper_reader(profile)
    account = get('/v2/account')
    positions = get('/v2/positions')
    orders = get('/v2/orders', status='open', limit=500, nested='false')
    today = started.astimezone(ET).date()
    calendar = get('/v2/calendar', start=(today-timedelta(days=50)).isoformat(),
                   end=(today+timedelta(days=14)).isoformat())
    clock = get('/v2/clock')
    after = snapshot_fn()
    now = datetime.now(timezone.utc)
    wake, completed, reasons = calendar_gate(clock, calendar, now)
    stable = snapshot_stable(profile, before, after)
    if not stable:
        reasons.append('journal_changed_during_capture')
    if not isinstance(positions, list) or positions:
        reasons.append('broker_positions_not_flat')
    if not isinstance(orders, list) or orders:
        reasons.append('broker_orders_not_empty')
    if account.get('status') != 'ACTIVE':
        reasons.append('account_not_active')
    diagnostics = None
    if profile == 'core':
        missing = [name for name, raw in before.items() if raw is None]
        reasons.extend('missing_core_journal:' + name for name in missing)
        audit = dict(environment='paper', captured_at=started.isoformat(),
            read_errors={name: 'FileNotFoundError' for name in missing},
            journal_snapshot_stable=stable,
            files={name: {'value': json.loads(raw)} for name, raw in before.items() if raw is not None},
            broker=dict(account_fingerprint=hashlib.sha256(account['id'].encode()).hexdigest()[:16],
                        clock=clock, calendar=calendar, positions=positions, orders=orders))
        reasons.extend(core_assess(audit, now)['blockers'])
        files = {name: item['value'] for name, item in audit['files'].items()}
        status = files.get('core-status.json', {})
        reference = files.get('core-reference-state.json', {})
        actual = files.get('core-state.json', {})
        error = status.get('error')
        safe_error = error if isinstance(error, str) and re.fullmatch(
            r'(RuntimeError: )?(Reference (missing a completed session|needs recovery before new entries)|Historical stock bars incomplete: [0-9-]+|Current stock bar sequence incomplete|No same-day SPY calls available|Twenty prior stock sessions required|Broker HTTP [0-9]+|Broker connection unavailable|Broker rate-limit backoff|Protective reconciliation retry: [A-Za-z,]+)', error) else ('unrecognized_worker_error' if error else None)
        past_orders = get('/v2/orders', status='all', after='2026-11-14T00:00:00Z', limit=500)
        # Explicitly test historical OPRA availability with existing Alpaca
        # credentials on this same machine. Never print response/error bodies.
        try:
            quote_response=paper_reader('core',market=True)('/v1beta1/options/quotes',
                symbols='SPY261119C00738000',start='2026-11-19T14:43:56Z',
                end='2026-11-19T14:44:00Z',feed='opra',limit=10,sort='asc')
            quote_probe=dict(http_status=200,quotes=len((quote_response.get('quotes') or {}).get('SPY261119C00738000',[])),
                             next_page=bool(quote_response.get('next_page_token')))
        except urllib.error.HTTPError as exc:quote_probe=dict(http_status=exc.code)
        except Exception as exc:quote_probe=dict(error_type=type(exc).__name__)
        diagnostics = dict(worker_status=status.get('status'), worker_error=safe_error,
            updated_at=status.get('updated_at'), orders_enabled=files.get('core-config.json', {}).get('enabled'),
            reference_incomplete_day=reference.get('incomplete_day'),
            reference_current_day=reference.get('current_day'),
            reference_history_days=[row['day'] for row in reference.get('history', [])][-25:],
            last_signal=actual.get('last_signal'), actual_order_count=len(actual.get('orders', {})),
            reference_order_count=len(reference.get('orders', {})),
            actual_plan_count=len(actual.get('plans', {})), reference_plan_count=len(reference.get('plans', {})),
            broker_positions=len(positions), broker_open_orders=len(orders),
            broker_orders_since_deploy=len(past_orders), orders_result_truncated=len(past_orders)>=500,
            account_trading_blocked=account.get('trading_blocked'), account_blocked=account.get('account_blocked'),
            options_trading_level=account.get('options_trading_level'),
            opra_connected=status.get('opra_connected'), opra_error=status.get('opra_error'),
            historical_opra_probe=quote_probe)
    else:
        if not os.environ.get('ALPACA_ACCOUNT_ID') or account['id'] != os.environ['ALPACA_ACCOUNT_ID']:
            reasons.append('account_identity_mismatch')
        reasons.extend(enceladus_blockers(before, completed, now,
                                        Path('/data/supervisor-heartbeat').stat().st_mtime))
    return dict(profile=profile, observed_at=now.isoformat(),
                next_wake_at=wake.isoformat(), eligible_to_stop=not reasons,
                blockers=sorted(set(reasons)), diagnostics=diagnostics)


def run(profile, core_assess=None):
    def deadline(*args):
        raise TimeoutError('Read-only audit deadline')
    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(40)
    try:
        result = probe(profile, core_assess)
    except Exception as exc:
        result = dict(profile=profile, observed_at=datetime.now(timezone.utc).isoformat(),
                      eligible_to_stop=False, next_wake_at=None,
                      blockers=['audit_unavailable:' + type(exc).__name__])
    finally:
        signal.alarm(0)
    print(json.dumps(result, allow_nan=False))
