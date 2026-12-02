import tempfile,unittest
from pathlib import Path
from engine import Engine
from worker import entries,create_plan,grouped_bars,contiguous
from test_engine import Fake

class Quotes:
    def __init__(self,q):self.q=q
    def asof(self,*_):return self.q

class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.b=Fake();self.e=Engine(Path(self.tmp.name)/'state.json',self.b,'core',10000)
        self.e.state['plans']['signal']=dict(symbol='SPY261116C00760000',status='waiting',qty=20,limit=.6,decision_ms=10000,expires_ms=610000,cutoff_ms=1000000)
        self.q=dict(t=11000,bp=.59,ap=.6,bs=30,**{'as':30})
    def test_no_order_without_full_depth_or_with_late_price_chase(self):
        entries(self.e,Quotes(self.q|{'as':19}),11000,10000);self.assertEqual(self.b.calls,0)
        entries(self.e,Quotes(self.q|{'ap':.61}),11000,10000);self.assertEqual(self.b.calls,0)
        entries(self.e,Quotes(self.q),11000,10000);self.assertEqual(self.b.calls,1)
        entries(self.e,Quotes(self.q),11000,10000);self.assertEqual(self.b.calls,1)
    def test_account_and_allocated_cash_both_limit_entries(self):
        entries(self.e,Quotes(self.q),11000,1100)
        self.assertEqual(self.b.calls,0);self.assertEqual(self.e.state['plans']['signal']['status'],'insufficient_cash')
    def test_stop_cancels_entry_before_selling_partial_fill(self):
        p=self.e.state['plans']['signal'];self.e.order('signal',p['symbol'],20,'buy',.6,10000)
        o=self.e.state['orders']['signal'];self.e.apply(o,dict(id='id',status='partially_filled',filled_qty='4',filled_avg_price='.6',filled_at=10000))
        self.b.cancel=lambda oid:None
        self.b.found=dict(id='id',status='canceled',filled_qty='4',filled_avg_price='.6',filled_at=10000)
        self.e.manage(Quotes(self.q|{'bp':.2}),11000)
        self.assertEqual(p['exit_reason'],'stop_loss')
        exit_order=self.e.state['orders']['signal-exit-0']
        self.assertEqual(exit_order['payload']['qty'],4)
    def test_buffered_stop_survives_rebound_between_polls(self):
        p=self.e.state['plans']['signal'];self.e.order('signal',p['symbol'],20,'buy',.6,10000)
        self.e.apply(self.e.state['orders']['signal'],dict(id='id',status='filled',filled_qty='20',filled_avg_price='.6',filled_at=10000))
        quotes=Quotes(self.q)
        quotes.since=lambda *args:[self.q|{'t':10500,'bp':0,'as':0},self.q]
        self.e.manage(quotes,11000)
        self.assertEqual(p['exit_reason'],'stop_loss')
        self.assertIn('signal-exit-0',self.e.state['orders'])
    def test_session_end_does_not_spam_expired_contract_orders(self):
        p=self.e.state['plans']['signal'];p['session_end_ms']=11000
        self.e.order('signal',p['symbol'],20,'buy',.6,10000)
        self.e.apply(self.e.state['orders']['signal'],dict(id='id',status='filled',filled_qty='20',filled_avg_price='.6',filled_at=10000))
        self.e.manage(Quotes(self.q),12000)
        self.assertIn('lifecycle_review',p);self.assertEqual(self.b.calls,1)
    def test_incomplete_current_bar_never_enters_indicator_history(self):
        s={'2026-11-16':dict(date='2026-11-16',open='09:30',close='16:00')}
        from strategy import timestamp
        t=timestamp('2026-11-16T09:30:00-05:00')
        grouped=grouped_bars([dict(t=t,o=1,h=1,l=1,c=1,v=1,vw=1)],s,t+59999)
        self.assertEqual(grouped,{})
