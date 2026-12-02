"""Read-only Core journals and paper-broker evidence. Never submits orders."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re

from health import reference_missing_sessions
from strategy import ET
from transport import Broker, fingerprint

JOURNALS = ('core-state.json', 'core-reference-state.json', 'core-reference-orders.json')


def capture(folder, broker, since):
    now = datetime.now(timezone.utc)
    day = now.astimezone(ET).date().isoformat()
    result = dict(captured_at=now.isoformat(), environment='paper', since=since,
                  read_errors={}, files={}, broker={})
    for name in JOURNALS + ('core-status.json', 'core-config.json'):
        try:
            raw = (folder / name).read_bytes()
            value = json.loads(raw)
            if name == 'core-config.json':
                value = {k: value.get(k) for k in ('enabled', 'account_fingerprint')}
            result['files'][name] = dict(sha256=hashlib.sha256(raw).hexdigest(), value=value)
        except (OSError, ValueError) as exc:
            result['read_errors'][name] = type(exc).__name__

    def read(label, path, **kwargs):
        try:
            return broker.request('GET', path, **kwargs)
        except Exception as exc:
            # Exception bodies can contain headers or credentials in third-party clients.
            detail = str(exc)
            result['read_errors'][label] = detail if re.fullmatch(r'Broker HTTP [0-9]{3}', detail) else type(exc).__name__
            return None

    account = read('account', '/v2/account')
    if account:
        result['broker']['account'] = {k: account.get(k) for k in (
            'status', 'cash', 'equity', 'options_buying_power', 'options_trading_level',
            'trading_blocked', 'account_blocked')}
        result['broker']['account_fingerprint'] = fingerprint(account)
    result['broker']['clock'] = read('clock', '/v2/clock')
    positions = read('positions', '/v2/positions')
    if positions is not None:
        result['broker']['positions'] = [{k: p.get(k) for k in (
            'symbol', 'qty', 'side', 'market_value', 'cost_basis', 'unrealized_pl')}
            for p in positions]
    calendar = read('calendar', '/v2/calendar', params={
        'start': (now.astimezone(ET).date()-timedelta(days=50)).isoformat(), 'end': day})
    if calendar is not None:
        result['broker']['calendar'] = calendar
        reference = result['files'].get('core-reference-state.json', {}).get('value', {})
        result['reference_missing_sessions'] = reference_missing_sessions(
            reference, {s['date']: s for s in calendar}, day)

    # Both open and terminal orders are needed to distinguish no submissions
    # from unfilled or rejected entries. Bound pagination and report truncation.
    orders, until, seen = {}, now.isoformat(), set()
    for _ in range(20):
        batch = read('orders', '/v2/orders', params={
            'status': 'all', 'after': since, 'until': until,
            'direction': 'desc', 'limit': 500, 'nested': 'false'})
        if batch is None:
            break
        for order in batch:
            orders[order['id']] = {k: order.get(k) for k in (
                'id', 'client_order_id', 'symbol', 'side', 'qty', 'filled_qty',
                'filled_avg_price', 'status', 'submitted_at', 'filled_at',
                'canceled_at', 'failed_at', 'type', 'limit_price')}
        if len(batch) < 500:
            break
        # Timestamp-only pagination cannot prove that orders tied at the page
        # boundary were all returned. Preserve the evidence and flag the limit.
        result['read_errors']['orders_boundary_coverage'] = 'TimestampTieCoverageUnverified'
        cursor = batch[-1]['submitted_at']
        if not cursor or cursor == until or cursor in seen:
            result['read_errors']['orders_pagination'] = 'NonAdvancingCursor'
            break
        seen.add(cursor)
        until = cursor
    else:
        result['read_errors']['orders_pagination'] = 'PageLimitReached'
    result['broker']['orders'] = list(orders.values())

    changed = []
    for name in JOURNALS:
        prior = result['files'].get(name)
        if not prior:
            changed.append(name)
            continue
        try:
            if hashlib.sha256((folder/name).read_bytes()).hexdigest() != prior['sha256']:
                changed.append(name)
        except OSError:
            changed.append(name)
    result['journal_files_changed_during_capture'] = changed
    result['journal_snapshot_stable'] = not changed
    result['source_sha256'] = {name: hashlib.sha256((Path(__file__).parent/name).read_bytes()).hexdigest()
                               for name in ('worker.py', 'transport.py', 'strategy.py', 'engine.py')}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, default=Path('/data'))
    parser.add_argument('--since', default='2026-11-14T00:37:50Z')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if datetime.fromisoformat(args.since.replace('Z', '+00:00')).tzinfo is None:
        parser.error('--since must include a timezone')
    os.umask(0o077)
    keys = json.loads(os.environ['ALPACA_PAPER_CONFIG'])
    result = capture(args.data_dir, Broker(keys), args.since)
    payload = json.dumps(result, indent=2)+'\n'
    if args.output:
        with args.output.open('x') as stream:
            stream.write(payload)
        print(json.dumps(dict(output=str(args.output), read_errors=result['read_errors'],
                              journal_snapshot_stable=result['journal_snapshot_stable'])))
    else:
        print(payload, end='')
    return 1 if result['read_errors'] or not result['journal_snapshot_stable'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
