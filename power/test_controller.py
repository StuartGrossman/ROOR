import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import unittest
from unittest.mock import patch

from controller import choose_action, TargetController, TARGETS, remote_command
from probe import calendar_gate, enceladus_blockers, snapshot_stable


NOW = datetime.fromisoformat('2026-12-02T21:31:00+00:00')
WAKE = datetime.fromisoformat('2026-12-03T13:30:00+00:00')


def evidence(now=NOW):
    return dict(profile='core', observed_at=now.isoformat(),
                next_wake_at=(now+timedelta(hours=16)).isoformat(),
                eligible_to_stop=True, blockers=[])


class ControllerTest(unittest.TestCase):
    def test_default_mode_never_mutates_even_unknown_stopped_machine(self):
        for state in ('started', 'stopped', 'suspended', 'starting'):
            self.assertEqual(choose_action(state, NOW, None, evidence(), 'observe', True), 'observe')

    def test_no_stop_without_verified_external_wake(self):
        self.assertEqual(choose_action('started', NOW, None, evidence(), 'active', False), 'keep_running')
        self.assertEqual(choose_action('started', NOW, None, evidence(), 'wake', True), 'keep_running')

    def test_wake_at_deadline_and_cold_start(self):
        self.assertEqual(choose_action('stopped', NOW, WAKE, None, 'active', True), 'wait')
        self.assertEqual(choose_action('stopped', WAKE, WAKE, None, 'active', True), 'start')
        self.assertEqual(choose_action('stopped', NOW, None, None, 'active', False), 'start')
        self.assertEqual(choose_action('suspended', NOW, None, None, 'wake', False), 'start')

    def test_only_fresh_clean_evidence_allows_stop(self):
        self.assertEqual(choose_action('started', NOW, None, evidence(), 'active', True), 'stop')
        for bad in (None, {}, evidence(NOW-timedelta(seconds=61)), evidence(NOW+timedelta(seconds=1)),
                    evidence() | {'blockers': ['open_position']},
                    evidence() | {'eligible_to_stop': False},
                    evidence() | {'next_wake_at': None},
                    evidence() | {'next_wake_at': (NOW+timedelta(minutes=2)).isoformat()}):
            with self.subTest(evidence=bad):
                self.assertEqual(choose_action('started', NOW, None, bad, 'active', True), 'keep_running')

    def test_unknown_stop_outcome_causes_conservative_wake(self):
        class FakeFly:
            state = 'started'
            actions = []
            def call(self, method='GET', path='', payload=None):
                if method == 'GET':
                    return dict(id=TARGETS[1]['machine'], state=self.state)
                self.actions.append(path)
                if path == '/stop':
                    self.state = 'stopped'
                    raise TimeoutError()
                if path == '/start':
                    self.state = 'started'
                return {}
            def audit(self, profile):
                return evidence(datetime.now(timezone.utc))
        fake = FakeFly()
        controller = TargetController(TARGETS[1], 'active', fake)
        controller.wake_verified = True
        with contextlib.redirect_stdout(io.StringIO()):
            controller.cycle()
            self.assertIsNone(controller.next_wake)
            controller.cycle()
        self.assertEqual(fake.actions, ['/stop', '/start'])

    def test_wake_verified_only_after_start_and_fresh_probe(self):
        class FakeFly:
            state = 'stopped'
            def call(self, method='GET', path='', payload=None):
                if path == '/start':
                    self.state = 'started'
                    return {}
                return dict(id=TARGETS[1]['machine'], state=self.state)
            def audit(self, profile):
                return evidence(datetime.now(timezone.utc))
        controller = TargetController(TARGETS[1], 'wake', FakeFly())
        with contextlib.redirect_stdout(io.StringIO()):
            controller.cycle()
            self.assertFalse(controller.wake_verified)
            controller.cycle()
        self.assertTrue(controller.wake_verified)

    def test_probe_payload_is_bounded_and_read_only(self):
        for profile in ('core', 'enceladus'):
            command = remote_command(profile)
            self.assertLess(len(command.encode()), 16000)
            self.assertTrue(command.startswith('python -B -c '))

    def test_commission_proves_restart_before_overnight_stop(self):
        class FakeFly:
            state = 'started'
            actions = []
            def call(self, method='GET', path='', payload=None):
                if method == 'GET':
                    return dict(id=TARGETS[1]['machine'], state=self.state)
                self.actions.append(path)
                self.state = 'stopped' if path == '/stop' else 'started'
                return {}
            def audit(self, profile):
                return evidence(datetime.now(timezone.utc))
        fake = FakeFly()
        controller = TargetController(TARGETS[1], 'active', fake)
        with contextlib.redirect_stdout(io.StringIO()):
            controller.cycle()
            self.assertFalse(controller.wake_verified)
            self.assertIsNone(controller.next_wake)
            controller.cycle()
            self.assertFalse(controller.wake_verified)
            controller.cycle()
        self.assertTrue(controller.wake_verified)
        self.assertIsNotNone(controller.next_wake)
        self.assertEqual(fake.actions, ['/start', '/stop', '/start', '/stop'])

    def test_commission_rejects_open_market_and_failed_start_route(self):
        class FakeFly:
            blocked = True
            actions = []
            def call(self, method='GET', path='', payload=None):
                if method == 'GET':
                    return dict(id=TARGETS[1]['machine'], state='started')
                self.actions.append(path)
                raise PermissionError()
            def audit(self, profile):
                result = evidence(datetime.now(timezone.utc))
                if self.blocked:
                    result.update(eligible_to_stop=False, blockers=['trading_or_closeout_window'])
                return result
        fake = FakeFly()
        controller = TargetController(TARGETS[1], 'active', fake)
        with contextlib.redirect_stdout(io.StringIO()):
            controller.cycle()
            self.assertEqual(fake.actions, [])
            fake.blocked = False
            controller.cycle()
        self.assertEqual(fake.actions, ['/start'])
        self.assertFalse(controller.wake_verified)


class ScheduleTest(unittest.TestCase):
    def test_early_close_holiday_weekend(self):
        now = datetime.fromisoformat('2026-11-27T18:31:00+00:00')
        clock = dict(timestamp=now.isoformat(), is_open=False, next_open='2026-11-30T09:30:00-05:00')
        calendar = [dict(date='2026-11-25', open='09:30', close='16:00'),
                    dict(date='2026-11-27', open='09:30', close='13:00'),
                    dict(date='2026-11-30', open='09:30', close='16:00')]
        wake, last, blockers = calendar_gate(clock, calendar, now)
        self.assertEqual(wake.isoformat(), '2026-11-30T08:30:00-05:00')
        self.assertEqual(last, '2026-11-27')
        self.assertEqual(blockers, [])
        early = now-timedelta(minutes=10)
        clock['timestamp'] = early.isoformat()
        self.assertIn('trading_or_closeout_window', calendar_gate(clock, calendar, early)[2])

    def test_dst_weekend_next_open_keeps_local_time(self):
        now = datetime.fromisoformat('2027-03-12T21:31:00+00:00')
        clock = dict(timestamp=now.isoformat(), is_open=False, next_open='2027-03-15T09:30:00-04:00')
        calendar = [dict(date='2027-03-12', open='09:30', close='16:00'),
                    dict(date='2027-03-15', open='09:30', close='16:00')]
        self.assertEqual(calendar_gate(clock, calendar, now)[0].isoformat(), '2027-03-15T08:30:00-04:00')

    def test_mismatched_calendar_rejects_stop(self):
        clock = dict(timestamp=NOW.isoformat(), is_open=False, next_open='2026-12-04T09:30:00-05:00')
        calendar = [dict(date='2026-12-02', open='09:30', close='16:00'),
                    dict(date='2026-12-03', open='09:30', close='16:00')]
        with self.assertRaises(ValueError):
            calendar_gate(clock, calendar, NOW)

    def test_running_or_incomplete_enceladus_keeps_power(self):
        state = dict(version=3, market_day='2026-12-02', positions={}, pending_entries={})
        row = ['beta', '2026-12-02', 1, json.dumps(state)]
        session = ['beta', 'owner', 'completed_flat', NOW.isoformat()]
        args = ('2026-12-02', NOW, NOW.timestamp())
        self.assertEqual(enceladus_blockers((row, session), *args), [])
        for key in ('positions', 'pending_entries', 'entry_reservations',
                    'prior_day_positions', 'prior_day_pending_entries', 'pending_signals'):
            modified = row.copy()
            modified[3] = json.dumps(state | {key: {'fixture': {}}})
            self.assertIn(key+'_not_empty', enceladus_blockers((modified, session), *args))
        session[2] = 'failed_runtime'
        self.assertIn('worker_not_completed', enceladus_blockers((row, session), *args))

    def test_supervisor_freshness_and_journal_race(self):
        row = ['beta', '2026-12-02', 1, json.dumps(dict(version=3, market_day='2026-12-02',
                                                    positions={}, pending_entries={}))]
        session = ['beta', 'owner', 'completed_flat', NOW.isoformat()]
        self.assertIn('supervisor_not_fresh', enceladus_blockers((row, session), '2026-12-02', NOW,
                                                              NOW.timestamp()-61))
        before = {'core-status.json': b'old', 'core-state.json': b'flat'}
        self.assertTrue(snapshot_stable('core', before, before | {'core-status.json': b'new'}))
        self.assertFalse(snapshot_stable('core', before, before | {'core-state.json': b'open'}))
        self.assertFalse(snapshot_stable('enceladus', (row, session), (row, [])))


if __name__ == '__main__':
    unittest.main()
