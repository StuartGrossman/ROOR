import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from health import entry_blockers, reference_missing_sessions
from worker import Worker
import worker


class HealthTest(unittest.TestCase):
    def test_calendar_gaps_exclude_weekend_and_current_day(self):
        reference = {'history': [{'day': '2026-11-25'}]}
        calendar = {d: {} for d in ('2026-11-25', '2026-11-27', '2026-11-30', '2026-12-01')}
        self.assertEqual(reference_missing_sessions(reference, calendar, '2026-12-01'),
                         ['2026-11-27', '2026-11-30'])
        self.assertEqual(reference_missing_sessions(reference, calendar, '2026-11-27'), [])

    def test_reports_all_gates_without_mutating_reference(self):
        reference = {'history': [{'day': '2026-11-25'}], 'incomplete_day': '2026-11-27'}
        before = copy.deepcopy(reference)
        reasons = entry_blockers({'enabled': False}, reference,
            {'plans': {'p': {'lifecycle_review': 'unresolved'}}},
            {'2026-11-27': {}}, '2026-11-30', market_open=True,
            prepared_day=None, connected=False, foreign=True, uncertain=True)
        self.assertEqual(set(reasons), {'entries_disabled', 'reference_incomplete',
            'reference_missing_sessions', 'broker_disposition', 'account_reconciliation',
            'broker_order_uncertain', 'opra_disconnected', 'session_not_prepared'})
        self.assertEqual(reference, before)

    def test_recovery_error_still_exposes_reference_lockout(self):
        w = Worker.__new__(Worker)
        w.shadow = SimpleNamespace(state={'history': [{'day': '2026-11-25'}],
            'incomplete_day': '2026-11-27'}, persist=Mock())
        w.actual = SimpleNamespace(state={'cash': 10000, 'orders': {}, 'plans': {}},
            uncertain=lambda: False, free_cash=lambda: 10000)
        w.config = {'enabled': True, 'account_fingerprint': 'fixture'}
        w.calendar = {}; w.day = None; w.grouped = {}; w.clock = {'is_open': True}
        w.error = 'RuntimeError: Reference needs recovery before new entries'
        w.quotes = SimpleNamespace(connected=False, error='OPRA stream rejected 409', disconnects=2)
        with tempfile.TemporaryDirectory() as folder, patch.object(worker, 'DATA', Path(folder)), \
             patch.object(worker, 'budget', return_value=1500):
            w.status('recovering')
            status = json.loads((Path(folder)/'core-status.json').read_text())
        self.assertEqual(status['status'], 'blocked_reference_recovery')
        self.assertFalse(status['reference_complete'])
        self.assertEqual(status['reference_incomplete_day'], '2026-11-27')
        self.assertEqual(status['opra_error'], 'OPRA stream rejected 409')
        self.assertEqual(status['error'], w.error)

    def test_failure_reason_persists_and_repeated_polls_do_not_flood_journal(self):
        w = Worker.__new__(Worker)
        w.shadow = SimpleNamespace(state={}, persist=Mock())
        w.block_reference('2026-11-27', 'missed_stale_signal', 'core-example')
        w.block_reference('2026-11-27', 'missed_stale_signal', 'core-example')
        state = json.loads(json.dumps(w.shadow.state))
        self.assertEqual(state['incomplete_day'], '2026-11-27')
        self.assertEqual(len(state['reference_failures']), 1)
        self.assertEqual(state['reference_failures'][0]['signal_id'], 'core-example')
        self.assertEqual(w.shadow.persist.call_count, 2)
