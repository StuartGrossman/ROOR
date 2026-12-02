import tempfile,unittest
from pathlib import Path
from engine import Engine
from transport import UncertainOrder

class Fake:
    def __init__(self):self.calls=0;self.found=None;self.fail=False
    def lookup(self,cid):return self.found
    def submit(self,p,**kwargs):
        self.calls+=1
        if self.fail:raise UncertainOrder()
        return dict(id='id',status='new',filled_qty='0',filled_avg_price=None,client_order_id=p['client_order_id'])

class EngineTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'state.json';self.b=Fake();self.e=Engine(self.path,self.b,'core',10000)
        self.addCleanup(self.tmp.cleanup)
    def test_old_closed_entry_does_not_manage_a_new_position_in_same_symbol(self):
        symbol='SPY261116C00760000'
        for key,side,qty in [('first','buy',10),('first-exit-0','sell',10),('second','buy',5)]:
            self.e.state['orders'][key]=dict(payload={'symbol':symbol,'side':side},filled=qty)
        self.assertEqual(self.e.lot_held('first'),0)
        self.assertEqual(self.e.lot_held('second'),5)
    def test_uncertain_submission_never_blindly_resubmits_after_restart(self):
        self.b.fail=True
        self.e.order('entry','SPY261116C00760000',10,'buy',.6,10000)
        self.assertEqual(self.b.calls,1)
        restarted=Engine(self.path,self.b,'core',10000);restarted.reconcile()
        self.assertEqual(self.b.calls,1)
        self.assertTrue(restarted.uncertain())
    def test_lookup_failure_before_post_can_retry_safely(self):
        def unavailable(cid):raise RuntimeError('Unavailable')
        self.b.lookup=unavailable
        with self.assertRaises(RuntimeError):self.e.order('entry','SPY261116C00760000',10,'buy',.6,10000)
        self.assertEqual(self.b.calls,0);self.assertFalse(self.e.state['orders'])
        self.b.lookup=lambda cid:None
        self.e.order('entry','SPY261116C00760000',10,'buy',.6,10000)
        self.assertEqual(self.b.calls,1)
    def test_partial_fill_cash_applied_once_and_again_only_for_increment(self):
        self.e.order('entry','SPY261116C00760000',10,'buy',.6,10000)
        o=self.e.state['orders']['entry']
        fill=dict(id='id',status='partially_filled',filled_qty='4',filled_avg_price='.59',filled_at='2026-11-16T15:00:00Z')
        self.e.apply(o,fill);self.e.apply(o,fill)
        self.assertAlmostEqual(self.e.state['cash'],9763.6)
        self.e.apply(o,fill|dict(status='filled',filled_qty='10'))
        self.assertAlmostEqual(self.e.state['cash'],9409)
        self.assertEqual(self.e.held('SPY261116C00760000'),10)
    def test_pending_reservations_reduce_available_allocation(self):
        self.e.order('entry','SPY261116C00760000',10,'buy',.6,10000)
        self.assertAlmostEqual(self.e.free_cash(),9399)
    def test_reference_cannot_fill_from_quote_before_order_active(self):
        from engine import SimBroker
        from transport import Quotes
        from unittest.mock import patch
        quotes=Quotes({});symbol='SPY261116C00760000'
        quotes.buffers[symbol].extend([dict(t=1900,bp=.59,ap=.6,bs=20,**{'as':20}),dict(t=2050,bp=.66,ap=.67,bs=20,**{'as':20})])
        sim=SimBroker(Path(self.tmp.name)/'sim.json',quotes)
        payload=dict(client_order_id='test',symbol=symbol,side='buy',qty=10,limit_price=.6)
        sim.submit(payload,decision_ms=1000,deadline_ms=10000)
        with patch('engine.time.time',return_value=2.5):result=sim.lookup('test')
        self.assertEqual(result['status'],'new')
        quotes.buffers[symbol].append(dict(t=2600,bp=.58,ap=.59,bs=20,**{'as':20}))
        with patch('engine.time.time',return_value=2.7):sim.cancel('test')
        self.assertEqual(sim.orders['test']['status'],'filled')
        self.assertEqual(sim.orders['test']['filled_at'],2600)

if __name__=='__main__':unittest.main()
