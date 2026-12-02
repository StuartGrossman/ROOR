"""Conservative stop eligibility from a fresh read-only Core audit.

This module cannot start or stop a machine. A controller must establish a
working external wake schedule and recheck fresh evidence before stopping.
"""
from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')
TERMINAL = {'filled', 'canceled', 'expired', 'rejected', 'replaced'}


def moment(value):
    value = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Timezone required')
    return value


def assess(audit, now):
    if now.tzinfo is None:
        raise ValueError('Timezone required')
    reasons = []
    result = dict(eligible_to_stop=False, blockers=reasons, next_wake_at=None,
                  schedule_activated=False)
    try:
        if audit['environment'] != 'paper':reasons.append('not_paper')
        if audit['read_errors']:reasons.append('audit_read_failed')
        if audit['journal_snapshot_stable'] is not True:reasons.append('journal_changed')
        age = (now-moment(audit['captured_at'])).total_seconds()
        if not 0 <= age <= 60:reasons.append('audit_not_fresh')
        broker = audit['broker']
        clock = broker['clock']
        clock_age = (now-moment(clock['timestamp'])).total_seconds()
        if not 0 <= clock_age <= 60:reasons.append('broker_clock_not_fresh')
        if clock['is_open'] is not False:reasons.append('market_not_confirmed_closed')
        next_open = moment(clock['next_open'])
        result['next_wake_at'] = (next_open-timedelta(hours=1)).astimezone(ET).isoformat()
        if next_open <= now:reasons.append('next_open_not_future')
        elif now >= next_open-timedelta(hours=1):reasons.append('market_preparation_window')
        files = {name: item['value'] for name, item in audit['files'].items()}
        config, actual, reference, status = (files[name] for name in (
            'core-config.json', 'core-state.json', 'core-reference-state.json', 'core-status.json'))
        if not config['account_fingerprint'] or config['account_fingerprint'] != broker['account_fingerprint']:
            reasons.append('account_identity_mismatch')
        if not isinstance(broker['positions'], list) or broker['positions']:
            reasons.append('broker_positions_not_flat')
        if not isinstance(broker['orders'], list):raise ValueError('Orders missing')
        if any(o.get('status') not in TERMINAL for o in broker['orders']):
            reasons.append('broker_orders_pending')
        status_age = (now-moment(status['updated_at'])).total_seconds()
        if not 0 <= status_age <= 60:reasons.append('worker_status_not_fresh')
        if status.get('error'):reasons.append('worker_error')
        if reference.get('incomplete_day'):reasons.append('reference_incomplete')
        history = reference['history']
        if not history:raise ValueError('Reference seed missing')
        days = [row['day'] for row in history]
        if days != sorted(set(days)):reasons.append('reference_history_not_ordered')
        calendar = broker['calendar']
        if not isinstance(calendar, list) or not calendar:raise ValueError('Calendar missing')
        completed = []
        for session in calendar:
            opened = datetime.fromisoformat(session['date']+'T'+session['open']).replace(tzinfo=ET)
            closed = datetime.fromisoformat(session['date']+'T'+session['close']).replace(tzinfo=ET)
            if opened-timedelta(hours=1) <= now < closed+timedelta(minutes=30):
                reasons.append('trading_or_closeout_window')
            if closed <= now:completed.append(session['date'])
        if not completed:raise ValueError('Completed session missing')
        expected = max(completed)
        if days[-1] != expected or any(days[0] <= day <= expected and day not in days for day in completed):
            reasons.append('reference_sessions_missing_or_future')
        for label, state in (('actual', actual), ('reference', reference)):
            holdings = {}
            orders = state['orders']
            for order in orders.values():
                payload = order['payload']
                if order.get('status') not in TERMINAL:reasons.append(label+'_orders_pending')
                side = payload['side']
                if side not in ('buy', 'sell'):raise ValueError('Unknown side')
                symbol = payload['symbol']
                filled = order['filled']
                if not isinstance(filled, (int, float)) or not math.isfinite(filled) or filled < 0:
                    raise ValueError('Invalid filled quantity')
                holdings[symbol] = holdings.get(symbol, 0) + filled*(1 if side == 'buy' else -1)
            if any(qty != 0 for qty in holdings.values()):reasons.append(label+'_positions_not_flat')
            for key, plan in state['plans'].items():
                if plan.get('lifecycle_review'):reasons.append(label+'_disposition_unresolved')
                if plan.get('status') == 'waiting' and key not in orders:reasons.append(label+'_entry_waiting')
        # Virtual broker orders must also be settled, even if a journal is flat.
        virtual = files['core-reference-orders.json']
        if any(o.get('status') not in TERMINAL for o in virtual.values()):
            reasons.append('virtual_broker_orders_pending')
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        reasons.append('missing_or_invalid_evidence')
    result['blockers'] = sorted(set(reasons))
    result['eligible_to_stop'] = not result['blockers']
    return result
