"""Memoized tick predicates and vectorized Bird 2 observation rules."""
import numpy as np
from replay import Quotes

class MatrixQuotes(Quotes):
 def __init__(self,frame):
  super().__init__(frame);self.thresholds={};self.locks={};self.samples={}
 def crossing(self,begin,limit,threshold,stop=False):
  key=(round(threshold,10),stop)
  if key not in self.thresholds:
   mask=self.ok&(self.b<=threshold+1e-9) if stop else self.sellok&(self.b>=threshold-1e-9)
   self.thresholds[key]=np.flatnonzero(mask)
  indices=self.thresholds[key]
  ix=int(np.searchsorted(indices,np.searchsorted(self.t,begin)))
  return int(indices[ix]) if ix<len(indices) and self.t[indices[ix]]<=limit else None
 def target_index(self,begin,limit,threshold):return self.crossing(begin,limit,threshold)
 def stop_index(self,begin,limit,threshold):return self.crossing(begin,limit,threshold,True)
 def matrix_lock(self,entry,price,limit,arm,retention,confirmations,interval):
  key=(entry,price,limit,arm,retention,confirmations,interval)
  if key in self.locks:return self.locks[key]
  samplekey=(entry,price,limit,interval)
  if samplekey not in self.samples:
   times=np.arange(int(self.t[entry])+interval,limit+1,interval,dtype=np.int64)
   ix=np.searchsorted(self.t,times,side='right')-1
   valid=(ix>=0)&(times-self.t[np.maximum(ix,0)]<=3000)&self.sellok[np.maximum(ix,0)]
   ret=self.b[np.maximum(ix,0)]/price-1
   peak=np.maximum.accumulate(np.where(valid,np.maximum(ret,0),0))
   self.samples[samplekey]=(times,valid,ret,peak)
  times,valid,ret,peak=self.samples[samplekey]
  if not len(times):answer=None
  else:
   armed=np.maximum.accumulate(valid&(ret>=arm-1e-9))
   below=valid&armed&(ret<=retention*peak+1e-9)
   runs=np.convolve(below.astype(np.int8),np.ones(confirmations,dtype=np.int8),mode='full')[:len(times)]
   hit=np.flatnonzero(runs>=confirmations)
   answer=int(times[hit[0]]) if len(hit) else None
  self.locks[key]=answer;return answer
