"""Causal, quote-based hypothetical fills; never calls a broker or market API."""
import json, math
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import numpy as np
import polars as pl

ET=ZoneInfo('America/New_York')
def ms(s):return round(datetime.fromisoformat(s).timestamp()*1000)
def stamp(t):return datetime.fromtimestamp(int(t)/1000,ET).isoformat(timespec='milliseconds')
def first(mask):
 ix=np.flatnonzero(mask)
 return int(ix[0]) if len(ix) else None

class Quotes:
 def __init__(self,f):
  # Preserve provider ordering within a millisecond. Duplicate boundary
  # updates do not advance time or satisfy the 20-second confirmation rule.
  f=f.sort('timestamp',maintain_order=True)
  self.f=f;self.t=f['timestamp'].dt.epoch('ms').to_numpy()
  self.b=f['bid'].to_numpy();self.a=f['ask'].to_numpy()
  self.bs=f['bid_size'].to_numpy();self.az=f['ask_size'].to_numpy()
  self.ok=(self.b>=0)&(self.a>0)&(self.a>=self.b)&(f['bid_condition'].to_numpy()==50)&(f['ask_condition'].to_numpy()==50)
  self.buyok=self.ok&(self.az>0)
  self.sellok=self.ok&(self.b>0)&(self.bs>0)
  self.used={}
 def buy(self,decision,budget,latency,slip=0):
  start=int(np.searchsorted(self.t,decision+latency));stop=int(np.searchsorted(self.t,decision+latency+30000,side='right'))
  for i in range(start,stop):
   if not self.buyok[i]:continue
   p=round(float(self.a[i])+slip,4);q=math.floor((budget+1e-8)/(100*p))
   # An unaffordable initial ask skips the order; don't cherry-pick a later dip.
   if not q:return None,'over_budget'
   if self.az[i]>=q:return (i,p,q),'filled'
  return None,'no_executable_ask'
 def sell(self,decision,qty,latency,limit,slip=0):
  a=int(np.searchsorted(self.t,decision+latency));b=int(np.searchsorted(self.t,min(limit,decision+latency+30000),side='right'))
  for j in np.flatnonzero(self.sellok[a:b]&(self.bs[a:b]>=qty)):
   i=a+int(j)
   if self.bs[i]-self.used.get(int(self.t[i]),0)>=qty:
    return i,max(0,round(float(self.b[i])-slip,4))
  return None
 def decision_index(self,begin,limit,mask):
  a=int(np.searchsorted(self.t,begin));b=int(np.searchsorted(self.t,limit,side='right'))
  j=first(self.sellok[a:b]&mask[a:b]);return None if j is None else a+j
 def target_index(self,begin,limit,threshold):
  return self.decision_index(begin,limit,self.b>=threshold-1e-9)
 def stop_index(self,begin,limit,threshold):
  a=int(np.searchsorted(self.t,begin));b=int(np.searchsorted(self.t,limit,side='right'))
  j=first(self.ok[a:b]&(self.b[a:b]<=threshold+1e-9))
  return None if j is None else a+j
 def buy_limit(self,decision,budget,latency,price_limit,deadline=10**20):
  qty=math.floor((budget+1e-8)/(100*price_limit))
  if qty<=0:return None,'over_budget'
  a=int(np.searchsorted(self.t,decision+latency));b=int(np.searchsorted(self.t,min(deadline,decision+latency+60000),side='right'))
  for i in range(a,b):
   if self.buyok[i] and self.a[i]<=price_limit+1e-9 and self.az[i]>=qty:
    return (i,float(self.a[i]),qty),'filled'
  return None,'limit_not_filled'

def lock_time(q,entry_i,entry_price,limit,policy,lock_arm=.75,lock_retention=.8,lock_confirmations=2,lock_interval_ms=20000):
 a=entry_i+1;b=int(np.searchsorted(q.t,limit,side='right'))
 if b<=a:return None
 if policy=='user':
  valid=q.sellok[a:b];prices=q.b[a:b]
  armed=np.maximum.accumulate(valid&(prices>entry_price*2+1e-9))
  j=first(armed&valid&(prices<entry_price*1.75-1e-9))
  return None if j is None else int(q.t[a+j])
 # Bird2-style sensitivity: +75% arm, 80% peak profit retention,
 # two consecutive 20-second observations; all-day adaptation, not vintage hours.
 peak=0;armed=False;breaches=0
 for t in range(int(q.t[entry_i])+lock_interval_ms,limit+1,lock_interval_ms):
  i=int(np.searchsorted(q.t,t,side='right'))-1
  if i<0 or t-q.t[i]>3000 or not q.sellok[i]:breaches=0;continue
  ret=float(q.b[i])/entry_price-1;peak=max(peak,ret)
  if ret>=lock_arm-1e-9:armed=True
  breaches=breaches+1 if armed and ret<=lock_retention*peak+1e-9 else 0
  if breaches>=lock_confirmations:return t
 return None

def replay_lot(quotes,entry,initial_qty,price,close_decision,close_reason,limit,latency,policy='user',slip=0,stop_loss=None,targets=(.2,.5),target_fractions=(.5,.5),lock_arm=.75,lock_retention=.8,lock_confirmations=2,lock_interval_ms=20000):
 q=quotes;remaining=initial_qty;events=[]
 if not (0<targets[0]<targets[1]) or not all(0<=x<1 for x in target_fractions):raise ValueError('Invalid partial targets')
 stage20=min(initial_qty-1,math.floor(initial_qty*target_fractions[0]))
 stage50=min(initial_qty-stage20-1,math.floor((initial_qty-stage20)*target_fractions[1]))
 done20=stage20==0;done50=stage50==0
 now=int(q.t[entry])+1
 lock=q.matrix_lock(entry,price,min(close_decision,limit),lock_arm,lock_retention,lock_confirmations,lock_interval_ms) if hasattr(q,'matrix_lock') and policy=='bird2' else lock_time(q,entry,price,min(close_decision,limit),policy,lock_arm,lock_retention,lock_confirmations,lock_interval_ms)
 stop=None
 if stop_loss is not None:
  if not 0<stop_loss<1:raise ValueError('stop_loss must be between zero and one')
  # A zero bid can trigger a stop but can never provide an invented fill.
  hit=q.stop_index(now,min(close_decision,limit),price*(1-stop_loss))
  if hit is not None:stop=int(q.t[hit])
 while remaining>0 and now<=limit:
  choices=[]
  if close_decision<=limit:choices.append((max(close_decision,now),0,close_reason,remaining))
  if stop is not None:choices.append((max(stop,now),1,'stop_loss',remaining))
  if lock is not None and lock>=now:choices.append((lock,2,'retracement_100_to_75' if policy=='user' else 'bird2_profit_lock',math.ceil(remaining/2) if policy=='user' else remaining))
  if not done20:
   i=q.target_index(now,min(close_decision,limit),price*(1+targets[0]))
   if i is not None:choices.append((int(q.t[i]),3,'take_profit_20',min(stage20,remaining)))
  elif not done50:
   i=q.target_index(now,min(close_decision,limit),price*(1+targets[1]))
   if i is not None:choices.append((int(q.t[i]),4,'take_profit_50',min(stage50,remaining)))
  if not choices:break
  decision,_,reason,qty=min(choices)
  fill=q.sell(decision,qty,latency,limit,slip)
  # A hard stop closes the whole residual lot, including a pending partial.
  # Once triggered it stays active through a bounce or an unfilled attempt.
  pending_end=int(q.t[fill[0]]) if fill is not None else min(limit,decision+latency+30000)
  if stop is not None and reason not in ('stop_loss','chat_exit','risk_close') and max(stop,now)<pending_end and stop<close_decision:
   decision=max(stop,now);reason='stop_loss';qty=remaining
   fill=q.sell(decision,qty,latency,limit,slip)
  if fill is not None and reason not in ('chat_exit','risk_close') and close_decision<int(q.t[fill[0]]):
   decision=close_decision;reason=close_reason;qty=remaining;fill=q.sell(decision,qty,latency,limit,slip)
  if fill is None:
   events.append({'side':'unfilled_sell','decision':stamp(decision),'reason':reason,'qty':qty})
   if reason in ('chat_exit','risk_close'):break
   now=decision+latency+30001
   # Failed partial is not counted as executed; lock continues to attempt.
   if lock is not None and lock<now:lock=now
   continue
  i,p=fill
  q.used[int(q.t[i])]=q.used.get(int(q.t[i]),0)+qty
  events.append({'side':'sell','decision':stamp(decision),'time':stamp(q.t[i]),'price':p,'qty':qty,'reason':reason,'bid_size':int(q.bs[i]),'quote_bid':float(q.b[i]),'quote_ask':float(q.a[i])})
  remaining-=qty;now=int(q.t[i])+1
  if reason=='take_profit_20':done20=True
  if reason=='take_profit_50':done50=True
  if reason in ('retracement_100_to_75','bird2_profit_lock'):lock=None
  # A lock breach while a target order was pending remains actionable.
  elif lock is not None and lock<now:lock=now
 return events,remaining

def run_trade(e,q,latency=1000,policy='user',slip=0,include_adds=True,stop_loss=None,addon_stop_loss=None,max_adds=None,entry_budget=200,addon_budget=100,targets=(.2,.5),target_fractions=(.5,.5),lock_arm=.75,lock_retention=.8,lock_confirmations=2,lock_interval_ms=20000,entry_mode='ask',entry_discount=0,entry_lifetime_seconds=60):
 q.used={}
 end=ms(e['cutoff']);closed_day=True
 limit=ms(e['fetch_end'])
 chat=next((v for v in e['events'] if v['kind']=='chat_exit'),None)
 close_decision=min(ms(chat['sent_at']) if chat else 10**20,end if closed_day else 10**20)
 close_reason='chat_exit' if chat and close_decision==ms(chat['sent_at']) else 'risk_close'
 out={k:e[k] for k in ('message_id','day','ticker','strike','side','symbol','premium','sent_at','notes','expiry_basis')}
 out.update({'lots':[],'skipped_adds':[],'latency_seconds':latency/1000,'policy':policy,'chat_exit_id':chat['message_id'] if chat else None})
 for event in e['events']:
  if event['kind']=='chat_exit':continue
  decision=ms(event['sent_at'])
  if event['kind']=='add':
   if not include_adds:continue
   if max_adds is not None and sum(l.get('kind','add' if l['budget']==100 else 'entry')=='add' for l in out['lots'])>=max_adds:
    out['skipped_adds'].append({'message_id':event['message_id'],'reason':'add_count_cap'});continue
   # Only completed sales available by the original add timestamp affect state.
   held=sum(l['qty']-sum(f['qty'] for f in l['exits'] if f['side']=='sell' and ms(f['time'])<=decision) for l in out['lots'] if ms(l['time'])<=decision)
   if held<=0 or decision>=close_decision:
    out['skipped_adds'].append({'message_id':event['message_id'],'reason':'position_already_closed'});continue
  budget=entry_budget if event['kind']=='entry' else addon_budget
  entry_meta=None
  if event['kind']=='entry' and entry_mode!='ask':
   from entry_limits import fill as limit_fill
   fill,status,entry_meta=limit_fill(q,decision,budget,latency,float(e['premium']),entry_discount,entry_lifetime_seconds,entry_mode,close_decision)
   out['entry_order']=entry_meta
  else:fill,status=q.buy(decision,budget,latency,slip)
  if fill is None:
   if event['kind']=='entry':out.update(status=status,capital=0,pnl=None,realized_pnl=None,unrealized_pnl=None,qty_bought=0,qty_open=0);return out
   out['skipped_adds'].append({'message_id':event['message_id'],'reason':status});continue
  i,p,n=fill
  if q.t[i]>close_decision:
   out['skipped_adds'].append({'message_id':event['message_id'],'reason':'exit_before_buy_fill'});continue
  lot_stop=addon_stop_loss if event['kind']=='add' and addon_stop_loss is not None else stop_loss
  exits,rem=replay_lot(q,i,n,p,close_decision,close_reason,limit,latency,policy,slip,lot_stop,targets,target_fractions,lock_arm,lock_retention,lock_confirmations,lock_interval_ms)
  lot={'message_id':event['message_id'],'kind':event['kind'],'decision':stamp(decision),'time':stamp(q.t[i]),'price':p,'qty':n,'budget':budget,'ask_size':int(q.az[i]),'quote_bid':float(q.b[i]),'quote_ask':float(q.a[i]),'exits':exits,'remaining':rem}
  if lot_stop is not None:lot['stop_loss']=lot_stop
  if entry_meta is not None:lot['limit_order']=entry_meta
  out['lots'].append(lot)
 capital=sum(l['qty']*l['price']*100 for l in out['lots'])
 realized=sum(f['qty']*(f['price']-l['price'])*100 for l in out['lots'] for f in l['exits'] if f['side']=='sell')
 remaining=sum(l['remaining'] for l in out['lots']);qty=sum(l['qty'] for l in out['lots'])
 mark_i=int(np.searchsorted(q.t,end,side='right'))-1
 # A zero bid is a conservative mark, never an invented sale.
 mark_ok=mark_i>=0 and end-q.t[mark_i]<=3000 and q.ok[mark_i]
 mark=float(q.b[mark_i]) if mark_ok else None
 unreal=sum(l['remaining']*(mark-l['price'])*100 for l in out['lots']) if mark is not None else (0 if not remaining else None)
 status='closed' if not remaining else ('unliquidated_at_close' if closed_day else 'open_at_cutoff')
 if remaining and mark is None:status='unpriced_remainder'
 out.update(status=status,capital=round(capital,2),pnl=round(realized+unreal,2) if unreal is not None else None,realized_pnl=round(realized,2),unrealized_pnl=round(unreal,2) if unreal is not None else None,qty_bought=qty,qty_open=remaining,mark=mark if remaining else None,mark_time=stamp(q.t[mark_i]) if remaining and mark_i>=0 else None)
 return out

