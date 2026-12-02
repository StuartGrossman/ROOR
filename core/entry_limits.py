"""Causal resting limits with at most one first-pullback replacement."""
import math
import numpy as np
from replay import stamp

def cents(value):return math.floor(value*100+1e-8)/100

def fill(q,decision,budget,latency,reference,discount,lifetime_seconds,mode,close_deadline):
 if not 0<=discount<1 or lifetime_seconds<=0:raise ValueError('Invalid limit entry rule')
 key=(decision,budget,latency,reference,discount,lifetime_seconds,mode,close_deadline)
 if not hasattr(q,'entry_cache'):q.entry_cache={}
 if key in q.entry_cache:return q.entry_cache[key]
 limit=cents(reference*(1-discount));qty=math.floor((budget+1e-8)/(100*limit)) if limit>0 else 0
 deadline=min(close_deadline,decision+lifetime_seconds*1000)
 meta=dict(mode=mode,reference_premium=reference,discount=discount,original_limit=limit,
           expires_at=stamp(deadline),lifetime_seconds=lifetime_seconds,
           original_qty=qty,original_active_at=stamp(decision+latency))
 if qty<=0:return None,'over_budget',meta
 a=int(np.searchsorted(q.t,decision+latency));b=int(np.searchsorted(q.t,deadline,side='right'))
 valid=np.flatnonzero(q.buyok[a:b])+a
 def find(limit_price,quantity,begin,end):
  candidates=valid[(q.t[valid]>=begin)&(q.t[valid]<=end)&(q.a[valid]<=limit_price+1e-9)&(q.az[valid]>=quantity)]
  return int(candidates[0]) if len(candidates) else None
 pullback=None;peak=None
 if mode=='pullback_limit' and len(valid):
  asks=q.a[valid];peaks=np.maximum.accumulate(np.maximum(asks,reference))
  hits=np.flatnonzero((peaks>reference+1e-9)&(asks<=peaks-.01+1e-9))
  if len(hits):pullback=int(q.t[valid[hits[0]]]);peak=float(peaks[hits[0]])
 original_until=min(deadline,pullback+latency) if pullback is not None else deadline
 ix=find(limit,qty,decision+latency,original_until)
 if ix is None and pullback is not None:
  replacement=cents(peak*(1-discount));new_qty=math.floor((budget+1e-8)/(100*replacement))
  meta.update(pullback_trigger=stamp(pullback),peak_ask=peak,replacement_limit=replacement,
              replacement_qty=new_qty,original_cancel_at=stamp(min(deadline,pullback+latency)),
              replacement_active_at=stamp(pullback+2*latency))
  if new_qty>0:
   ix=find(replacement,new_qty,pullback+2*latency,deadline);qty=new_qty
 answer=((ix,float(q.a[ix]),qty),'filled',meta) if ix is not None else (None,'limit_not_filled',meta)
 q.entry_cache[key]=answer;return answer
