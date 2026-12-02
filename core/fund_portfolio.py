"""Enforce available-cash purchases causally; sale proceeds are reusable."""
from copy import deepcopy
from collections import defaultdict
from functools import lru_cache
import polars as pl
from replay import Quotes,run_trade,ms

def reservation_events(r,fee_per_contract_side=0):
 meta=r.get('entry_order')
 if not meta or not meta.get('original_qty'):return []
 buy=next((l for l in r.get('lots',[]) if l.get('kind','entry')=='entry'),None)
 filled=ms(buy['time']) if buy else 10**20
 deadline=ms(meta['expires_at']);events=[];tid=r['message_id'];symbol=r['symbol']
 def add(stage,start,end,qty,limit):
  if qty>0 and start<end or qty>0 and start==end and filled==start:
   reservation=qty*(100*limit+fee_per_contract_side)
   events.append((start,0,reservation,tid,tid,symbol,stage))
   events.append((end,2,-reservation,tid,tid,symbol,stage))
 cancel=ms(meta.get('original_cancel_at',meta['expires_at']))
 add('original',ms(meta['original_active_at']),min(filled,deadline,cancel),meta['original_qty'],meta['original_limit'])
 if 'replacement_active_at' in meta and filled>cancel:
  add('replacement',ms(meta['replacement_active_at']),min(filled,deadline),meta.get('replacement_qty',0),meta['replacement_limit'])
 return events

def first_shortfall(rows,starting_cash,fee_per_contract_side=0,unique_contract=False,reserve_limits=False,report=False):
 events=[]
 for r in rows:
  if reserve_limits:events.extend(reservation_events(r,fee_per_contract_side))
  for l in r.get('lots',[]):
   events.append((ms(l['time']),1,-round(l['price']*l['qty']*100+l['qty']*fee_per_contract_side,8),r['message_id'],l['message_id'],r['symbol'],l['qty']))
   for f in l['exits']:
    if f['side']=='sell':events.append((ms(f['time']),3,round(f['price']*f['qty']*100-f['qty']*fee_per_contract_side,8),r['message_id'],l['message_id'],r['symbol'],-f['qty']))
 cash=starting_cash;owned=defaultdict(lambda:defaultdict(int));reserved={};minimum_free=cash;peak_reserved=0
 for t,kind,flow,trade,lot,symbol,qty in sorted(events):
  if kind==2:
   reserved.pop((trade,qty),None);continue
  outstanding=sum(v[0] for v in reserved.values() if v[1]!=trade)
  pending_other=any(s==symbol and owner!=trade for amount,owner,s in reserved.values())
  buying=kind in (0,1);initial=lot==trade
  needed=flow if kind==0 else -flow
  available=cash-outstanding
  reason='contract_already_owned' if buying and initial and unique_contract and (pending_other or any(n>0 for owner,n in owned[symbol].items() if owner!=trade)) else 'insufficient_cash' if buying and available+1e-7<needed else None
  if reason:return {'time_ms':t,'trade':trade,'lot':lot,'available_cash':round(available,2),'planned_cost':round(needed,2),'reason':reason}
  if kind==0:
   reserved[(trade,qty)]=(flow,trade,symbol)
   total_reserved=sum(v[0] for v in reserved.values())
   peak_reserved=max(peak_reserved,total_reserved);minimum_free=min(minimum_free,cash-total_reserved)
   continue
  if kind==1:
   for key in [key for key in reserved if key[0]==trade]:reserved.pop(key)
  cash+=flow
  owned[symbol][trade]+=qty
  minimum_free=min(minimum_free,cash-sum(v[0] for v in reserved.values()))
 return dict(minimum_available_cash=round(minimum_free,2),peak_pending_reservation=round(peak_reserved,2)) if report else None

@lru_cache(maxsize=8)
def cached_matrix_quotes(parts):
 from matrix_quotes import MatrixQuotes
 return MatrixQuotes(pl.concat([pl.read_parquet(x) for x in parts]))

def enforce(rows,plans,manifest,kwargs,starting_cash=1000,fee_per_contract_side=0,unique_contract=False,reserve_limits=False):
 rows=deepcopy(rows);index={r['message_id']:i for i,r in enumerate(rows)};blocked=defaultdict(set);denials=[]
 while (bad:=first_shortfall(rows,starting_cash,fee_per_contract_side,unique_contract,reserve_limits)) is not None:
  tid=bad['trade'];mid=bad['lot'];denials.append(bad);blocked[tid].add(mid)
  p=deepcopy(plans[tid]);old=rows[index[tid]]
  if mid==tid:
   r={k:p[k] for k in ('message_id','day','ticker','symbol','side','strike','sent_at','notes','expiry_basis','premium')}
   r.update(status=bad['reason'],pnl=None,capital=0,realized_pnl=None,unrealized_pnl=None,qty_bought=0,qty_open=0,lots=[],skipped_adds=[],cash_denial=bad)
  else:
   p['events']=[e for e in p['events'] if e['message_id'] not in blocked[tid]]
   m=manifest[tid]
   if 'entry_mode' in kwargs:
    q=cached_matrix_quotes(tuple(m['parts']))
   else:q=Quotes(pl.concat([pl.read_parquet(x) for x in m['parts']]))
   r=run_trade(p,q,**kwargs);r['cash_denied_adds']=sorted(blocked[tid])
  # An order denied now must not change any already completed transaction.
  def before(x):
   ev=[]
   for l in x.get('lots',[]):
    if ms(l['time'])<bad['time_ms']:ev.append(('buy',l['time'],l['qty'],l['price']))
    ev.extend(('sell',f['time'],f['qty'],f['price']) for f in l['exits'] if f['side']=='sell' and ms(f['time'])<bad['time_ms'])
   return sorted(ev)
  assert before(r)==before(old),(tid,mid,'cash gate changed past fills')
  rows[index[tid]]=r
  assert len(denials)<1000,'unexpected repeated denial'
 return rows,denials
