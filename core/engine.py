"""Persistent order intents, cumulative-fill reconciliation and fixed exits."""
import hashlib,json,os,time
from pathlib import Path
from strategy import eligible_quote,lock_observation,timestamp
from transport import UncertainOrder,RejectedOrder

TERMINAL={'filled','canceled','expired','rejected','replaced'}

def save(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix('.tmp')
    with temp.open('w') as f:
        json.dump(value,f,separators=(',',':'),allow_nan=False);f.flush();os.fsync(f.fileno())
    os.chmod(temp,0o600);temp.replace(path)

class Engine:
    def __init__(self,path,broker,prefix,initial=10000):
        self.path=Path(path);self.broker=broker;self.prefix=prefix
        self.state=json.loads(self.path.read_text()) if self.path.exists() else dict(version=1,cash=initial,initial=initial,orders={},plans={},processed=[],history=[],errors=[])
    def persist(self):save(self.path,self.state)
    def uncertain(self):return any(o['status'] in ('submitting','unknown') for o in self.state['orders'].values())
    def held(self,symbol):return sum(o.get('filled',0)*(1 if o['payload']['side']=='buy' else -1) for o in self.state['orders'].values() if o['payload']['symbol']==symbol)
    def lot_held(self,key):return self.state['orders'][key].get('filled',0)-sum(o.get('filled',0) for k,o in self.state['orders'].items() if k.startswith(key+'-exit-'))
    def free_cash(self):
        return self.state['cash']-sum((o['payload']['qty']-o.get('filled',0))*(float(o['payload'].get('limit_price',0))*100+.1)
            for o in self.state['orders'].values() if o['payload']['side']=='buy' and o['status'] not in TERMINAL)
    def owned(self,symbol):
        return self.held(symbol)>0 or any(o['payload']['symbol']==symbol and o['status'] not in TERMINAL for o in self.state['orders'].values())
    def order(self,key,symbol,qty,side,limit,now,deadline_ms=None):
        if key in self.state['orders']:return self.state['orders'][key]
        if qty<=0 or int(qty)!=qty:raise ValueError('Whole positive contracts required')
        cid=self.prefix+'-'+hashlib.sha256(key.encode()).hexdigest()[:32]
        payload=dict(symbol=symbol,qty=qty,side=side,type='limit' if limit is not None else 'market',time_in_force='day',client_order_id=cid,position_intent='buy_to_open' if side=='buy' else 'sell_to_close')
        if limit is not None:payload['limit_price']=round(limit,2)
        # A failed read before POST is safe to retry; only journal a submission
        # after this lookup succeeds. Persist before the irreversible request.
        old=self.broker.lookup(cid)
        o=dict(payload=payload,status='submitting',filled=0,notional=0,submitted_ms=now)
        self.state['orders'][key]=o;self.persist()
        try:
            result=old if old else self.broker.submit(payload,decision_ms=now,deadline_ms=deadline_ms)
            self.apply(o,result)
        except UncertainOrder:o['status']='unknown'
        except RejectedOrder:o['status']='rejected'
        finally:self.persist()
        return o
    def apply(self,o,r):
        qty=int(float(r.get('filled_qty') or 0));value=qty*float(r.get('filled_avg_price') or 0)*100
        if qty<o['filled']:raise RuntimeError('Broker fill quantity regressed')
        delta=qty-o['filled'];cash=value-o['notional']
        self.state['cash']+=(-cash if o['payload']['side']=='buy' else cash)-delta*.1
        o.update(status=r['status'],id=r['id'],filled=qty,notional=value)
        if qty and o['payload']['side']=='buy':
            o['entry_price']=value/qty/100
            o.setdefault('filled_ms',timestamp(r.get('filled_at') or r.get('updated_at') or int(time.time()*1000)))
    def reconcile(self):
        errors=[]
        for o in self.state['orders'].values():
            if o['status'] in TERMINAL:continue
            try:
                r=self.broker.lookup(o['payload']['client_order_id'])
                if r:self.apply(o,r)
                elif o['status'] in ('submitting','unknown'):o['status']='unknown'
                else:raise RuntimeError('Previously acknowledged order unavailable')
            except Exception as exc:errors.append(type(exc).__name__)
        self.persist()
        if errors:raise RuntimeError('Order reconciliation retry: '+','.join(errors))
    def cancel(self,o):
        if o['status'] in TERMINAL:return
        if not o.get('id'):return
        self.broker.cancel(o['id'])
        r=self.broker.lookup(o['payload']['client_order_id'])
        if r:self.apply(o,r)
        self.persist()
    def manage(self,quotes,now):
        errors=[]
        for key,plan in self.state['plans'].items():
            try:self.manage_lot(key,plan,quotes,now)
            except Exception as exc:errors.append(type(exc).__name__)
        self.persist()
        if errors:raise RuntimeError('Exit management retry required: '+','.join(errors))
    def manage_lot(self,key,plan,quotes,now):
            o=self.state['orders'].get(key)
            if not o:return
            symbol=plan['symbol'];q=quotes.asof(symbol,now)
            if now>=plan['expires_ms']:self.cancel(o)
            held=self.lot_held(key)
            if held<=0:return
            if self.prefix=='core-ref' and now>plan['cutoff_ms']+30000:
                self.state['incomplete_day']=plan['day'];return
            if now>plan.get('session_end_ms',plan['cutoff_ms']+3600000):
                plan['lifecycle_review']='Unresolved holding after option session; broker disposition evidence required'
                return
            # Stop remains active once observed, even if the price bounces.
            seen=o.get('stop_scanned_ms',o['filled_ms'])
            observations=quotes.since(symbol,seen,now) if hasattr(quotes,'since') else [q]
            for observed in observations:
                if observed and eligible_quote(observed,timestamp(observed['t']),'mark') and observed['bp']<=o['entry_price']*.45+1e-9:
                    plan['exit_reason']='stop_loss';plan.setdefault('exit_decision_ms',timestamp(observed['t']));break
            o['stop_scanned_ms']=max([timestamp(v['t']) for v in observations if v]+[seen])
            for sample in range(o.get('sample_ms',o['filled_ms'])+10000,now+1,10000):
                if lock_observation(o,quotes.asof(symbol,sample),sample):
                    plan.setdefault('exit_reason','profit_lock');plan.setdefault('exit_decision_ms',sample);break
            if now>=plan['cutoff_ms']:
                plan['exit_reason']='risk_close';plan['exit_decision_ms']=plan['cutoff_ms']
            if not plan.get('exit_reason'):return
            self.cancel(o)
            if o['status'] not in TERMINAL:return
            held=self.lot_held(key)
            active=[x for x in self.state['orders'].values() if x['payload']['symbol']==symbol and x['payload']['side']=='sell' and x['status'] not in TERMINAL]
            if active or held<=0:return
            if self.prefix!='core-ref' and plan['exit_reason']!='risk_close' and (not eligible_quote(q,now,'sell') or q['bs']<held):return
            n=sum(x['payload']['symbol']==symbol and x['payload']['side']=='sell' for x in self.state['orders'].values())
            if hasattr(self.broker,'assert_close'):
                self.broker.assert_close(symbol,held,{x['payload']['client_order_id'] for x in self.state['orders'].values()})
            decision=plan.get('exit_decision_ms',now) if self.prefix=='core-ref' else now
            self.order(key+f'-exit-{n}',symbol,held,'sell',None,decision,plan['cutoff_ms']+30000)

class SimBroker:
    """Independent $500 morning reference; never sends broker orders."""
    def __init__(self,path,quotes):
        self.path=Path(path);self.quotes=quotes
        self.orders=json.loads(self.path.read_text()) if self.path.exists() else {}
    def submit(self,payload,*,decision_ms=None,deadline_ms=None):
        cid=payload['client_order_id']
        self.orders[cid]=dict(id=cid,status='new',filled_qty='0',filled_avg_price=None,payload=payload,active=(decision_ms if decision_ms is not None else int(time.time()*1000))+1000)
        self.orders[cid]['deadline_ms']=deadline_ms or self.orders[cid]['active']+600000
        save(self.path,self.orders);return self.orders[cid]
    def lookup(self,cid):
        r=self.orders.get(cid)
        if not r:return None
        p=r['payload'];now=int(time.time()*1000)
        if r['status']=='new':
            observations=self.quotes.since(p['symbol'],max(r['active']-1,r.get('scanned_ms',r['active']-1)),min(now,r['deadline_ms']))
            for q in observations:
                t=timestamp(q['t']);r['scanned_ms']=t
                if not eligible_quote(q,t,p['side']):continue
                price=q['ap'] if p['side']=='buy' else q['bp'];size=q['as'] if p['side']=='buy' else q['bs']
                if size>=p['qty'] and (p['side']=='sell' or price<=p['limit_price']):
                    r.update(status='filled',filled_qty=str(p['qty']),filled_avg_price=str(price),filled_at=t);break
            save(self.path,self.orders)
        return r
    def cancel(self,oid):
        r=self.lookup(oid)
        if r['status']=='new':r['status']='canceled';save(self.path,self.orders)
