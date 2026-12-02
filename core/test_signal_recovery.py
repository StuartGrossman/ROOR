import copy
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from engine import Engine
from strategy import timestamp
from worker import Worker, complete_session


class SignalRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.folder=tempfile.TemporaryDirectory();self.addCleanup(self.folder.cleanup)
        self.day='2026-11-19';self.t=timestamp(self.day+'T09:44:00-05:00')
        self.w=Worker.__new__(Worker)
        self.w.actual=Engine(Path(self.folder.name)/'actual.json',None,'core200')
        self.w.shadow=Engine(Path(self.folder.name)/'reference.json',None,'core-ref')
        self.w.shadow.state['history']=[dict(day='2026-11-18',shadow=0,net=0,values=[])]
        self.w.day=self.day
        self.session=dict(date=self.day,open='09:30',close='16:00')
        self.w.calendar={self.day:self.session}
        self.w.grouped={self.day:[]}
        self.w.contracts=[dict(symbol='SPY261119C00738000',strike=738)]
        self.quote=None
        self.w.quotes=SimpleNamespace(connected=True,asof=lambda symbol,now:self.quote)
        self.event=dict(signal_id='core-'+str(self.t),day=self.day,decision_ms=self.t,
                        family='turn',close=738,cutoff=self.day+'T15:15:00-05:00')
        self.addCleanup(patch.stopall)
        patch('worker.contiguous',return_value=True).start()
        patch('worker.signals',side_effect=lambda *args:([copy.deepcopy(self.event)],[])).start()
        patch('worker.budget',return_value=1000).start()

    def test_late_arriving_original_quote_retries_without_double_plan(self):
        self.w.process(self.t+1323)
        self.assertEqual(self.w.actual.state['processed'],[])
        self.assertNotIn('incomplete_day',self.w.shadow.state)
        self.quote=dict(t=self.t-100,bp=.59,ap=.60,bs=50,**{'as':50})
        self.w.process(self.t+4000);self.w.process(self.t+5000)
        self.assertEqual(self.w.actual.state['processed'],[self.event['signal_id']])
        self.assertEqual(len(self.w.actual.state['plans']),1)
        self.assertEqual(len(self.w.shadow.state['plans']),1)
        self.assertEqual(self.w.actual.state['plans'][self.event['signal_id']]['anchor']['t'],self.t-100)

    def test_newer_quote_cannot_replace_missing_signal_time_quote(self):
        self.quote=dict(t=self.t+100,bp=.59,ap=.60,bs=50,**{'as':50})
        self.w.process(self.t+1323)
        self.assertFalse(self.w.actual.state['plans'])
        self.w.process(self.t+16000)
        self.assertEqual(self.w.shadow.state['incomplete_day'],self.day)
        self.assertFalse(self.w.actual.state['plans'])

    def test_disconnected_stream_does_not_consume_pending_signal(self):
        self.quote=dict(t=self.t-100,bp=.59,ap=.60,bs=50,**{'as':50})
        self.w.quotes.connected=False
        self.w.process(self.t+1323)
        self.assertFalse(self.w.actual.state['processed'])
        self.assertFalse(self.w.shadow.state['plans'])
        self.w.quotes.connected=True
        self.w.process(self.t+4000)
        self.assertEqual(len(self.w.shadow.state['plans']),1)

    def test_expensive_reference_quote_is_observed_without_fake_fill(self):
        self.quote=dict(t=self.t-100,bp=3.0,ap=3.01,bs=50,**{'as':50})
        self.w.process(self.t+1323)
        self.assertEqual(self.w.shadow.state['observed'],[self.event['signal_id']])
        self.assertFalse(self.w.shadow.state['plans'])
        self.assertNotIn('incomplete_day',self.w.shadow.state)


class CompletedSessionTest(unittest.TestCase):
    def test_full_and_early_close_lengths_and_missing_minute(self):
        for day,close,count in [('2026-11-19','16:00',390),('2026-11-27','13:00',210)]:
            session=dict(date=day,open='09:30',close=close)
            start=timestamp(day+'T09:30:00-05:00')
            rows=[dict(t=start+i*60000) for i in range(count)]
            self.assertTrue(complete_session(rows,session))
            self.assertFalse(complete_session(rows[:-1],session))
            self.assertFalse(complete_session(rows[:100]+rows[101:],session))

    def test_close_refreshes_final_bar_and_retries_incomplete_download(self):
        day='2026-11-27';session=dict(date=day,open='09:30',close='13:00')
        start=timestamp(day+'T09:30:00-05:00')
        rows=[dict(t=start+i*60000) for i in range(210)]
        w=Worker.__new__(Worker);w.day=day;w.calendar={day:session};w.grouped={day:rows[:-1]}
        state=dict(current_day=day,history=[dict(day='2026-11-25',shadow=0)],
                   orders={},plans={},cash=10000,session_openings={day:10000})
        w.shadow=SimpleNamespace(state=state,persist=lambda:None)
        w.broker=SimpleNamespace(bars=lambda *args:rows[:-1])
        now=timestamp(day+'T13:02:00-05:00')
        with patch('worker.signals',return_value=([],[])):
            with self.assertRaisesRegex(RuntimeError,'Completed stock bars incomplete'):
                w.close_reference(now)
            self.assertNotIn('incomplete_day',state)
            w.broker.bars=lambda *args:rows
            w.close_reference(now)
        self.assertEqual(state['history'][-1]['day'],day)
        self.assertEqual(len(w.grouped[day]),210)


if __name__=='__main__':unittest.main()
