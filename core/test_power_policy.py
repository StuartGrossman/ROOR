import copy
from datetime import datetime
import unittest
from power_policy import assess


def evidence(now='2026-11-27T18:31:00Z', next_open='2026-11-30T09:30:00-05:00'):
    state = dict(orders={}, plans={})
    return dict(environment='paper', captured_at=now, read_errors={}, journal_snapshot_stable=True,
        broker=dict(account_fingerprint='fixture', positions=[], orders=[],
            clock=dict(timestamp=now, is_open=False, next_open=next_open),
            calendar=[dict(date='2026-11-25', open='09:30', close='16:00'),
                      dict(date='2026-11-27', open='09:30', close='13:00')]),
        files={
            'core-config.json': {'value': {'account_fingerprint': 'fixture'}},
            'core-state.json': {'value': copy.deepcopy(state)},
            'core-reference-state.json': {'value': state|{'history': [{'day': '2026-11-25'}, {'day': '2026-11-27'}]}},
            'core-reference-orders.json': {'value': {}},
            'core-status.json': {'value': {'updated_at': now, 'error': None}}})


class PowerPolicyTest(unittest.TestCase):
    def test_early_close_and_weekend_wake_use_exchange_calendar(self):
        audit = evidence(); before = copy.deepcopy(audit)
        result = assess(audit, datetime.fromisoformat(audit['captured_at']))
        self.assertTrue(result['eligible_to_stop'])
        self.assertEqual(result['next_wake_at'], '2026-11-30T08:30:00-05:00')
        self.assertFalse(result['schedule_activated'])
        self.assertEqual(before, audit)

    def test_closeout_buffer_is_not_skipped_when_flat(self):
        audit = evidence('2026-11-27T18:10:00Z')
        result = assess(audit, datetime.fromisoformat(audit['captured_at']))
        self.assertIn('trading_or_closeout_window', result['blockers'])

    def test_missing_reference_day_prevents_stop(self):
        audit = evidence()
        audit['files']['core-reference-state.json']['value']['history'].pop()
        self.assertIn('reference_sessions_missing_or_future',
                      assess(audit, datetime.fromisoformat(audit['captured_at']))['blockers'])

    def test_uncertain_broker_order_or_open_position_prevents_stop(self):
        for field, value, expected in (
            ('orders', [{'status': 'new'}], 'broker_orders_pending'),
            ('positions', [{'symbol': 'SPY', 'qty': '1'}], 'broker_positions_not_flat')):
            audit = evidence(); audit['broker'][field] = value
            self.assertIn(expected, assess(audit, datetime.fromisoformat(audit['captured_at']))['blockers'])

    def test_stale_or_incomplete_audit_never_approves_stop(self):
        self.assertFalse(assess({}, datetime.fromisoformat('2026-11-27T18:31:00Z'))['eligible_to_stop'])
        self.assertIn('audit_not_fresh', assess(evidence(), datetime.fromisoformat('2026-11-27T18:33:00Z'))['blockers'])

    def test_reference_position_keeps_machine_running(self):
        audit = evidence()
        audit['files']['core-reference-state.json']['value']['orders']['trade'] = dict(
            status='filled', filled=1, payload=dict(symbol='SPY', side='buy'))
        self.assertIn('reference_positions_not_flat', assess(audit, datetime.fromisoformat(audit['captured_at']))['blockers'])

    def test_missing_fill_quantity_is_not_assumed_zero(self):
        audit = evidence()
        audit['files']['core-reference-state.json']['value']['orders']['trade'] = dict(
            status='filled', payload=dict(symbol='SPY', side='buy'))
        self.assertIn('missing_or_invalid_evidence', assess(audit, datetime.fromisoformat(audit['captured_at']))['blockers'])

    def test_dst_wakeup_uses_new_york_offset(self):
        audit = evidence('2026-11-27T18:31:00Z', '2027-03-15T09:30:00-04:00')
        self.assertEqual(assess(audit, datetime.fromisoformat(audit['captured_at']))['next_wake_at'],
                         '2027-03-15T08:30:00-04:00')

    def test_preparation_window_stays_awake(self):
        audit = evidence('2026-11-30T13:45:00Z')
        self.assertIn('market_preparation_window', assess(audit, datetime.fromisoformat(audit['captured_at']))['blockers'])
