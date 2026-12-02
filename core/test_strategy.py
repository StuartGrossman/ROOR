import unittest
from strategy import budget, eligible_quote, select_contract, lock_observation

class RulesTest(unittest.TestCase):
    def test_native_opra_messagepack_timestamp(self):
        import msgpack
        from strategy import timestamp
        raw=msgpack.packb([{'t':msgpack.Timestamp(1794839400,123000000)}])
        self.assertEqual(timestamp(msgpack.unpackb(raw,raw=False)[0]['t']),1794839400123)
    def test_prior_reference_only_and_minimum_tier(self):
        self.assertEqual(budget('2026-11-16', []), 1000)
        self.assertEqual(budget('2026-11-16', [{'day':'2026-11-13','shadow':-300}]), 500)
        with self.assertRaises(ValueError): budget('2026-11-16',[{'day':'2026-11-16','shadow':1000}])

    def test_quote_future_stale_crossed_and_depth(self):
        q=dict(t=10000,bp=.5,ap=.6,bs=10,**{'as':20})
        self.assertTrue(eligible_quote(q,11000))
        self.assertFalse(eligible_quote(q,9000))
        self.assertFalse(eligible_quote(q,14000))
        self.assertFalse(eligible_quote(q|{'bp':.7},11000))
        self.assertFalse(eligible_quote(q|{'as':0},11000))

    def test_lowest_whole_strike_not_nearest_premium(self):
        q=lambda a:dict(t=10000,bp=a-.01,ap=a,bs=10,**{'as':20})
        contracts=[dict(symbol='b',strike=601),dict(symbol='a',strike=600),dict(symbol='c',strike=600.5)]
        self.assertEqual(select_contract(600,contracts,{'a':q(.79),'b':q(.55),'c':q(.6)},10000)[0]['symbol'],'a')

    def test_lock_requires_two_timed_breaches_and_resets_on_bad_quote(self):
        state={'entry_price':1.,'filled_ms':0,'peak':0.,'armed':False,'breaches':0,'sample_ms':0}
        def q(t,b):return dict(t=t,bp=b,ap=b+.01,bs=20,**{'as':20})
        self.assertFalse(lock_observation(state,q(10000,2),10000))
        self.assertFalse(lock_observation(state,q(20000,1.6),20000))
        self.assertFalse(lock_observation(state,q(21000,1.5),21000))
        self.assertTrue(lock_observation(state,q(30000,1.5),30000))
        state['breaches']=1
        self.assertFalse(lock_observation(state,q(30000,1.5),40000))
        self.assertEqual(state['breaches'],0)

if __name__=='__main__':unittest.main()
