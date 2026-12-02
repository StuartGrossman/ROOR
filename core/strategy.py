"""Frozen Core 2× decisions, independent of the broker transport."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import math
from detector import features_for_day
from setup_selection import scenario_features, emit_setups
from volume import volume_features
from regime_policy import regime
from independent_replay import nearest_strike

ET = ZoneInfo('America/New_York')

def budget(day, history):
    if any(r['day'] >= day for r in history):
        raise ValueError('Reference contains unfinished/future session')
    state = regime('dual1000', day, [r | {'values':r.get('values',[])} for r in history])
    amount = 750 if state['label']=='strong' else state['budget']
    if sum(r['shadow'] for r in history if r['day'][:7]==day[:7]) <= -249.995:
        amount = 0
    return 2 * max(250, amount)

def timestamp(value):
    if isinstance(value,datetime):return round(value.timestamp()*1000)
    if hasattr(value,'seconds') and hasattr(value,'nanoseconds'):return value.seconds*1000+value.nanoseconds//1000000
    return round(datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()*1000) if isinstance(value,str) else int(value)

def eligible_quote(q, now, side='buy'):
    if not q or not 0 <= now-timestamp(q['t']) <= 3000:return False
    if q.get('c') in {'F','I','R','T','X','Y'}:return False
    values=[q.get(k,0) for k in ('bp','ap','bs','as')]
    if not all(isinstance(v,(int,float)) and math.isfinite(v) for v in values):return False
    return 0<=q['bp']<=q['ap'] and q['ap']>0 and (True if side=='mark' else q['as']>0 if side=='buy' else q['bp']>0 and q['bs']>0)

def select_contract(close, contracts, quotes, decision):
    for c in sorted(contracts,key=lambda c:c['strike']):
        strike=c['strike'];q=quotes.get(c['symbol'])
        if strike<nearest_strike(close) or strike!=int(strike):continue
        if eligible_quote(q,decision) and .5<=q['ap']<=.8:return c,q
    return None

def lock_observation(lot, quote, now):
    target=lot['filled_ms']+((now-lot['filled_ms'])//10000)*10000
    if target<=lot.get('sample_ms',lot['filled_ms']):return False
    # A missed scheduled observation never counts as confirmation.
    if target-lot.get('sample_ms',lot['filled_ms'])>10000:lot['breaches']=0
    lot['sample_ms']=target
    if not eligible_quote(quote,target,'sell'):
        lot['breaches']=0;return False
    gain=quote['bp']/lot['entry_price']-1
    lot['peak']=max(lot.get('peak',0),gain)
    lot['armed']=lot.get('armed',False) or gain>=.75-1e-9
    lot['breaches']=lot.get('breaches',0)+1 if lot['armed'] and gain<=.6*lot['peak']+1e-9 else 0
    return lot['breaches']>=2

def signals(grouped, session):
    day=session['date'];rows=grouped.get(day,[])
    if len(rows)<5:return [],[]
    previous=max(d for d in grouped if d<day)
    pdh=max(r['h'] for r in grouped[previous]);pdl=min(r['l'] for r in grouped[previous])
    close=datetime.fromisoformat(day+'T'+session['close']).replace(tzinfo=ET)
    cutoff=min(datetime.fromisoformat(day+'T15:15:00').replace(tzinfo=ET),close-timedelta(minutes=15))
    plan=dict(bull=pdh,bear=pdl,available_ms=rows[4]['t']+60000,day=day)
    features=scenario_features(rows,plan)
    volume=volume_features(grouped)
    events=emit_setups([f for f in features if f['decision_ms']<=int(cutoff.timestamp()*1000)-600000],
        dict(families=['confirm','flip','resume','turn'],require_vwap=True,cooldown_minutes=20))
    result=[];retests=[];basic=features_for_day(rows,{})
    for i in range(1,len(rows)):
        prev,cur=rows[i-1:i+1];before,now=basic[i-1:i+1];tol=.15*before['atr']
        touch=any(prev['l']<=level+tol and prev['h']>=level-tol for level in (pdh,before['vwap']))
        pressure=volume[now['decision_ms']]['pressure']
        if prev['c']<prev['o'] and touch and cur['c']>max(prev['h'],cur['o'],pdh,now['vwap']) and pressure is not None and pressure>0:
            retests.append(now['decision_ms'])
    for e in events:
        e.update(volume[e['decision_ms']])
        if e['side']!='calls' or e['pressure'] is None or e['pressure']<=0:continue
        e.update(signal_id=f"core-{e['decision_ms']}",ticker='SPY',cutoff=cutoff.isoformat(),
                 fetch_end=(cutoff+timedelta(seconds=30)).isoformat(),accepted_pressure=True)
        result.append(e)
    return result,retests

def afternoon_allowed(event,retests):
    t=event['decision_ms'];local=datetime.fromtimestamp(t/1000,ET)
    if local.hour<12:return True
    noon=int(local.replace(hour=12,minute=0,second=0,microsecond=0).timestamp()*1000)
    return any(max(noon,t-1200000)<=r<=t for r in retests)
