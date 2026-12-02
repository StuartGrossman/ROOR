import json
from pathlib import Path
import tempfile
import unittest

from audit import capture, JOURNALS


class AuditTest(unittest.TestCase):
    def test_capture_is_read_only_redacts_account_and_does_not_repair_state(self):
        class Broker:
            calls = []
            def request(self, method, path, **kwargs):
                self.calls.append((method, path))
                if path == '/v2/account':
                    return {'id': 'private-account', 'cash': '10000', 'secret_key': 'never-export'}
                if path == '/v2/clock':return {'is_open': False}
                return []
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in JOURNALS + ('core-status.json',):
                (root/name).write_text(json.dumps({'history': [{'day': '2026-11-13'}],
                                                  'incomplete_day': '2026-11-19'}))
            (root/'core-config.json').write_text(json.dumps({'enabled': True, 'secret_key': 'never-export'}))
            before = {p.name: p.read_bytes() for p in root.iterdir()}
            broker = Broker()
            result = capture(root, broker, '2026-11-14T00:37:50Z')
            self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir()})
        self.assertTrue(result['journal_snapshot_stable'])
        self.assertEqual(result['read_errors'], {})
        self.assertTrue(all(method == 'GET' for method, _ in broker.calls))
        self.assertNotIn('never-export', json.dumps(result))
        self.assertNotIn('private-account', json.dumps(result))

    def test_changed_journal_or_failed_broker_read_is_not_reported_as_clean(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in JOURNALS + ('core-status.json','core-config.json'):
                (root/name).write_text('{}')
            class Broker:
                def request(self, method, path, **kwargs):
                    if path == '/v2/account':
                        (root/'core-state.json').write_text('{"changed":true}')
                        raise RuntimeError('secret credential detail')
                    return []
            result = capture(root, Broker(), '2026-11-14T00:37:50Z')
        self.assertFalse(result['journal_snapshot_stable'])
        self.assertEqual(result['journal_files_changed_during_capture'], ['core-state.json'])
        self.assertEqual(result['read_errors']['account'], 'RuntimeError')
        self.assertNotIn('secret credential detail', json.dumps(result))
