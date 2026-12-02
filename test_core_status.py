import json,os,tempfile,unittest
from pathlib import Path
from datetime import datetime,timezone
from unittest.mock import patch
from fastapi.testclient import TestClient
from cloud_api import create_cloud_app
from archive import Archive
from live_api import make_password_record

class CoreStatusTest(unittest.TestCase):
    def test_closed_market_is_healthy_without_telegram_and_secrets_hidden(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'messages.sqlite3';Archive(path).close()
            (Path(d)/'core-status.json').write_text(json.dumps(dict(status='market_closed',updated_at=datetime.now(timezone.utc).isoformat(),
                environment='paper',strategy_profile='spy-core-200-v1',orders_enabled=False,secret_key='never',source='independent_spy_market_signals',
                entry_blockers=['entries_disabled'],reference_incomplete_day='2026-11-19',opra_error='OPRA stream rejected 409')))
            with patch.dict(os.environ,{'STRATEGY_MODE':'core_200'}):app=create_cloud_app(path,make_password_record('test'),123)
            c=TestClient(app);headers={'Authorization':'Bearer test'}
            self.assertEqual(c.get('/api/v1/execution').status_code,401)
            result=c.get('/api/v1/execution',headers=headers).json()
            self.assertEqual(result['strategy_profile'],'spy-core-200-v1');self.assertNotIn('secret_key',result)
            self.assertEqual(result['entry_blockers'],['entries_disabled'])
            self.assertEqual(result['reference_incomplete_day'],'2026-11-19')
            self.assertEqual(result['opra_error'],'OPRA stream rejected 409')
            self.assertTrue(c.get('/api/v1/status',headers=headers).json()['reader']['isConnected'])
