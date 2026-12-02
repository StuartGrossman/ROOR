"""Fixed paper-only REST transport and timestamped OPRA quote buffer."""
import asyncio
from collections import defaultdict, deque
from datetime import datetime, timezone
import hashlib, json, threading, time
import requests
from strategy import timestamp

PAPER='https://paper-api.alpaca.markets'
DATA='https://data.alpaca.markets'

class UncertainOrder(RuntimeError):pass
class RejectedOrder(RuntimeError):pass
class StreamRejected(RuntimeError):
    def __init__(self,code):
        # Do not retain the provider's free-text response or authentication data.
        self.code=code if isinstance(code,int) else 'unknown'
        super().__init__('OPRA stream rejected '+str(self.code))

class Broker:
    def __init__(self, keys):
        self.keys=keys
        self.http=requests.Session();self.http.trust_env=False
        self.http.headers.update({'APCA-API-KEY-ID':keys['key_id'].strip(),'APCA-API-SECRET-KEY':keys['secret_key'].strip()})

    def request(self, method, path, *, market=False, absent=False, **kwargs):
        if time.time()<getattr(self,'backoff_until',0):raise RuntimeError('Broker rate-limit backoff')
        try:r=self.http.request(method,(DATA if market else PAPER)+path,timeout=(3,8),allow_redirects=False,**kwargs)
        except requests.RequestException:
            raise UncertainOrder('Order response unavailable') if method=='POST' else RuntimeError('Broker connection unavailable') from None
        if absent and r.status_code==404:return None
        if not 200<=r.status_code<300:
            if r.status_code==429:
                self.backoff_until=time.time()+max(5,min(60,float(r.headers.get('Retry-After','5'))))
                if method=='POST':raise RejectedOrder('Paper order throttled before acceptance')
            if method=='POST':
                if r.status_code in (400,401,403) or r.status_code==422 and 'client_order_id' not in r.text:raise RejectedOrder('Paper order rejected')
                raise UncertainOrder('Order acceptance needs reconciliation')
            raise RuntimeError(f'Broker HTTP {r.status_code}')
        if r.status_code==204:return None
        try:return r.json()
        except ValueError:raise UncertainOrder('Invalid order response') if method=='POST' else RuntimeError('Invalid broker response') from None

    def account(self):
        a=self.request('GET','/v2/account')
        if a['status']!='ACTIVE' or a.get('trading_blocked') or int(a.get('options_trading_level',0))<2:raise RuntimeError('Paper account unavailable for long options')
        return a
    def lookup(self,cid):return self.request('GET','/v2/orders:by_client_order_id',absent=True,params={'client_order_id':cid})
    def submit(self,payload,*,decision_ms=None,deadline_ms=None):return self.request('POST','/v2/orders',json=payload)
    def cancel(self,oid):
        try:return self.request('DELETE','/v2/orders/'+oid,absent=True)
        except RuntimeError as exc:
            if str(exc)!='Broker HTTP 422':raise
            # Engine immediately re-reads the order to resolve fill/cancel races.
    def positions(self):return self.request('GET','/v2/positions')
    def assert_close(self,symbol,quantity,known):
        p=self.request('GET','/v2/positions/'+symbol,absent=True)
        orders=self.request('GET','/v2/orders',params={'status':'open','symbols':symbol,'limit':500})
        if not p or int(float(p['qty']))!=quantity or len(orders)>=500 or any(o['client_order_id'] not in known for o in orders):
            raise RuntimeError('Symbol ownership needs reconciliation before exit')
    def orders(self):
        rows=self.request('GET','/v2/orders',params={'status':'open','limit':500})
        if len(rows)>=500:raise RuntimeError('Open order response truncated')
        return rows
    def calendar(self,start,end):return self.request('GET','/v2/calendar',params={'start':start,'end':end})
    def bars(self,start,end):
        params=dict(timeframe='1Min',start=start,end=end,feed='sip',adjustment='raw',limit=10000,sort='asc');rows=[]
        while True:
            r=self.request('GET','/v2/stocks/SPY/bars',market=True,params=params);rows.extend(r.get('bars') or [])
            if not r.get('next_page_token'):return rows
            params['page_token']=r['next_page_token']
    def contracts(self,day):
        params=dict(underlying_symbols='SPY',root_symbol='SPY',expiration_date=day,type='call',status='active',limit=1000);out=[]
        while True:
            r=self.request('GET','/v2/options/contracts',params=params)
            for c in r.get('option_contracts',[]):
                strike=float(c['strike_price'])
                if c.get('tradable') and c['expiration_date']==day and c['type']=='call' and c['root_symbol']=='SPY' and int(c['size'])==100 and strike==int(strike):
                    out.append(dict(symbol=c['symbol'],strike=strike))
            if not r.get('next_page_token'):return sorted(out,key=lambda c:c['strike'])
            params['page_token']=r['next_page_token']

class Quotes:
    def __init__(self,keys):
        self.keys=keys;self.lock=threading.Lock();self.buffers=defaultdict(lambda:deque(maxlen=4096));self.symbols=[]
        self.connected=False;self.error=None;self.stop=threading.Event();self.thread=None
        self.loop=None;self.ws=None
        self.disconnects=0
    def close(self):
        self.stop.set()
        if self.loop and self.ws:self.loop.call_soon_threadsafe(lambda:asyncio.create_task(self.ws.close()))
        if self.thread:self.thread.join(timeout=3)
    def asof(self,symbol,now):
        with self.lock:
            for q in reversed(self.buffers[symbol]):
                if q['t']<=now:return dict(q)
        return None
    def since(self,symbol,begin,end):
        with self.lock:return [dict(q) for q in self.buffers[symbol] if begin<q['t']<=end]
    def start(self,symbols):
        self.symbols=sorted(set(symbols))
        self.thread=threading.Thread(target=lambda:asyncio.run(self.run()),daemon=True);self.thread.start()
    async def run(self):
        import msgpack,websockets
        self.loop=asyncio.get_running_loop()
        while not self.stop.is_set():
            try:
                async with websockets.connect('wss://stream.data.alpaca.markets/v1beta1/opra',additional_headers={'Content-Type':'application/msgpack'},max_size=8*1024*1024,ping_interval=20) as ws:
                    self.ws=ws
                    await ws.send(msgpack.packb(dict(action='auth',key=self.keys['key_id'],secret=self.keys['secret_key'])))
                    async for payload in ws:
                        rows=msgpack.unpackb(payload,raw=False) if isinstance(payload,bytes) else json.loads(payload)
                        for r in rows:
                            if r.get('T')=='error':raise StreamRejected(r.get('code'))
                            if r.get('T')=='success' and r.get('msg')=='authenticated':
                                await ws.send(msgpack.packb(dict(action='subscribe',quotes=self.symbols)))
                            if r.get('T')=='subscription':
                                if set(r.get('quotes',[]))!=set(self.symbols):raise RuntimeError('Incomplete OPRA subscriptions')
                                self.connected=True;self.error=None
                            if r.get('T')=='q':
                                q={k:r[k] for k in ('bp','ap','bs','as')};q['t']=timestamp(r['t']);q['c']=r.get('c')
                                q['received_ms']=int(time.time()*1000)
                                with self.lock:
                                    b=self.buffers[r['S']]
                                    if not b or q['t']>=b[-1]['t']:b.append(q)
                                    while b and b[0]['t']<q['t']-120000:b.popleft()
                        if self.stop.is_set():break
            except Exception as e:self.error=str(e) if isinstance(e,StreamRejected) else type(e).__name__
            finally:
                self.connected=False;self.ws=None
                if not self.stop.is_set():self.disconnects+=1
            await asyncio.sleep(3)

def fingerprint(account):return hashlib.sha256(account['id'].encode()).hexdigest()[:16]
