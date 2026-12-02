"""Standalone SPY paper worker. No Telegram dependency or live-trading URL."""
from collections import Counter
from datetime import datetime,timedelta,timezone
import fcntl,json,math,os,signal,time
from pathlib import Path
from engine import Engine,SimBroker,TERMINAL,save
from strategy import ET,timestamp,signals,budget,select_contract,afternoon_allowed,eligible_quote,nearest_strike
from transport import Broker,Quotes,fingerprint
from health import entry_blockers,reference_missing_sessions

DATA=Path(os.getenv('PAPER_PRIVATE','/data'))

def utc():return datetime.now(timezone.utc).isoformat()

def grouped_bars(rows,sessions,now):
    result={}
    for b in rows:
        t=timestamp(b['t']);dt=datetime.fromtimestamp(t/1000,ET);day=dt.date().isoformat();s=sessions.get(day)
        if s and s['open']<=dt.strftime('%H:%M')<s['close'] and t+60000<=now:
            result.setdefault(day,{})[t]=b|{'t':t}
    return {day:[d[t] for t in sorted(d)] for day,d in sorted(result.items())}

def contiguous(rows,session):
    start=timestamp(datetime.fromisoformat(session['date']+'T'+session['open']).replace(tzinfo=ET).isoformat())
    return bool(rows) and [r['t'] for r in rows]==list(range(start,start+len(rows)*60000,60000))

def complete_session(rows,session):
    start=timestamp(datetime.fromisoformat(session['date']+'T'+session['open']).replace(tzinfo=ET))
    end=timestamp(datetime.fromisoformat(session['date']+'T'+session['close']).replace(tzinfo=ET))
    return contiguous(rows,session) and len(rows)==(end-start)//60000

def create_plan(engine,e,contract,quote,allowance):
    limit=math.floor(quote['ap']*100+1e-8)/100;qty=math.floor((allowance+1e-8)/(100*limit))
    if not qty:return
    engine.state['plans'][e['signal_id']]=dict(symbol=contract['symbol'],day=e['day'],decision_ms=e['decision_ms'],
        cutoff_ms=timestamp(e['cutoff']),expires_ms=min(timestamp(e['cutoff']),e['decision_ms']+600000),
        qty=qty,limit=limit,budget=allowance,anchor=quote,status='waiting',family=e['family'])
    engine.state['plans'][e['signal_id']]['session_end_ms']=e.get('session_end_ms',timestamp(e['cutoff'])+3600000)
    engine.persist()

def entries(engine,quotes,now,external_cash):
    if engine.uncertain():return
    for key,p in engine.state['plans'].items():
        if p['status']!='waiting' or key in engine.state['orders']:continue
        if now>p['expires_ms']:p['status']='expired';continue
        if engine.owned(p['symbol']):p['status']='contract_owned';continue
        required=p['qty']*(100*p['limit']+.1)
        if required>min(engine.free_cash(),external_cash)+1e-8:p['status']='insufficient_cash';continue
        q=quotes.asof(p['symbol'],now)
        if engine.prefix!='core-ref' and (now<p['decision_ms']+1000 or not eligible_quote(q,now) or q['ap']>p['limit'] or q['as']<p['qty']):continue
        p['submission_delay_ms']=now-p['decision_ms'];engine.persist()
        engine.order(key,p['symbol'],p['qty'],'buy',p['limit'],p['decision_ms'] if engine.prefix=='core-ref' else now,p['expires_ms'])
        p['status']='submitted'
        external_cash-=required
    engine.persist()

class Worker:
    def __init__(self):
        self.config=json.loads((DATA/'core-config.json').read_text())
        self.keys=json.loads(os.environ['ALPACA_PAPER_CONFIG'])
        self.broker=Broker(self.keys);a=self.broker.account()
        if fingerprint(a)!=self.config['account_fingerprint']:raise RuntimeError('Paper account identity changed')
        self.quotes=Quotes(self.keys)
        self.actual=Engine(DATA/'core-state.json',self.broker,'core200',10000)
        self.shadow=Engine(DATA/'core-reference-state.json',SimBroker(DATA/'core-reference-orders.json',self.quotes),'core-ref',10000)
        if not self.shadow.broker.path.exists() and not self.shadow.state['orders'] and not self.shadow.state['plans']:
            # The virtual broker previously created this file only on its first
            # order. An explicitly empty ledger is valid only with empty journals.
            save(self.shadow.broker.path,{})
        self.day=None;self.calendar={};self.grouped={};self.contracts=[];self.last_bars=0;self.last_reconcile=0;self.last_clock=0
        self.last_tick=0;self.clock={};self.account=a;self.error=None;self.running=True
        protected={o['payload']['symbol'] for engine in (self.actual,self.shadow) for o in engine.state['orders'].values() if engine.held(o['payload']['symbol']) or o['status'] not in TERMINAL}
        if protected:self.quotes.start(protected)
        if any(self.shadow.held(s) for s in protected) or any(o['status'] not in TERMINAL for o in self.shadow.state['orders'].values()) or any(p['status']=='waiting' and k not in self.shadow.state['orders'] for k,p in self.shadow.state['plans'].items()):
            self.block_reference(self.shadow.state.get('current_day','restart_with_reference_position'),'restart_with_reference_exposure')
    def block_reference(self,day,reason,signal_id=None):
        self.shadow.state['incomplete_day']=day
        events=self.shadow.state.setdefault('reference_failures',[])
        event=dict(day=day,reason=reason,signal_id=signal_id)
        if not events or any(events[-1].get(k)!=v for k,v in event.items()):
            events.append(event|{'observed_at':utc()})
            del events[:-50]
        self.shadow.persist()
    def status(self,status):
        history=self.shadow.state['history'];day=datetime.now(ET).date().isoformat()
        missing=reference_missing_sessions(self.shadow.state,self.calendar,day)
        blockers=entry_blockers(self.config,self.shadow.state,self.actual.state,self.calendar,day,
            market_open=self.clock.get('is_open'),prepared_day=self.day,connected=self.quotes.connected,
            foreign=getattr(self,'foreign',False),uncertain=self.actual.uncertain())
        if status in ('running','market_closed','recovering'):
            if status=='running' and not self.quotes.connected:status='recovering_market_data'
            if any(r in blockers for r in ('reference_incomplete','reference_missing_sessions','reference_seed_missing')):status='blocked_reference_recovery'
            if any(p.get('lifecycle_review') for p in self.actual.state['plans'].values()):status='blocked_broker_disposition'
        value=dict(status=status,updated_at=utc(),environment='paper',strategy_profile='spy-core-200-v1',
            source='independent_spy_market_signals',error=self.error,
            orders_enabled=self.config.get('enabled',False),account_fingerprint=self.config['account_fingerprint'],
            allocation_initial=10000,allocation_cash=round(self.actual.state['cash'],2),available_allocation=round(self.actual.free_cash(),2),
            reference_last_day=history[-1]['day'] if history else None,
            reference_complete=bool(history) and not self.shadow.state.get('incomplete_day') and not missing,
            reference_incomplete_day=self.shadow.state.get('incomplete_day'),reference_missing_sessions=missing,
            reference_failures=self.shadow.state.get('reference_failures',[]),entry_blockers=blockers,
            position_budget=budget(day,[r for r in history if r['day']<day]),
            orders_by_status=dict(Counter(o['status'] for o in self.actual.state['orders'].values())),
            open_positions={s:self.actual.held(s) for s in {o['payload']['symbol'] for o in self.actual.state['orders'].values()} if self.actual.held(s)},
            opra_connected=self.quotes.connected,opra_error=self.quotes.error,opra_disconnects=self.quotes.disconnects,
            prepared_session=self.day,last_completed_bar_open_ms=(self.grouped.get(day) or [{}])[-1].get('t'),
            market_open=self.clock.get('is_open'),next_open=self.clock.get('next_open'),
            last_signal=self.actual.state.get('last_signal'),strategy_rules={'entry_budgets':[500,1000,1500],'adds':False,'stop_loss':.55,'lock_arm':.75,'lock_retention':.6})
        save(DATA/'core-status.json',value)
    def prepare(self,day,now):
        start=(datetime.fromisoformat(day)-timedelta(days=50)).date().isoformat()
        sessions=self.broker.calendar(start,day);self.calendar={s['date']:s for s in sessions}
        rows=self.broker.bars(start,datetime.fromtimestamp(now/1000,timezone.utc).isoformat())
        self.grouped=grouped_bars(rows,self.calendar,now)
        prior=[d for d in self.calendar if d<day][-20:]
        if len(prior)<20:raise RuntimeError('Twenty prior stock sessions required')
        for d in prior:
            s=self.calendar[d];bars=self.grouped.get(d,[])
            if not complete_session(bars,s):raise RuntimeError('Historical stock bars incomplete: '+d)
        self.grouped={d:r for d,r in self.grouped.items() if d in prior or d==day}
        # Sizing history must have every completed session since the reference seed.
        latest=self.shadow.state['history'][-1]['day']
        if any(latest<d<day for d in self.calendar):raise RuntimeError('Reference missing a completed session')
        if self.shadow.state.get('incomplete_day'):raise RuntimeError('Reference needs recovery before new entries')
        self.contracts=self.broker.contracts(day)
        if not self.contracts:raise RuntimeError('No same-day SPY calls available')
        if self.quotes.thread:
            self.quotes.close();self.quotes=Quotes(self.keys);self.shadow.broker.quotes=self.quotes
        self.quotes.start([c['symbol'] for c in self.contracts])
        self.day=day;self.last_bars=now
        self.shadow.state.setdefault('session_openings',{}).setdefault(day,self.shadow.state['cash'])
        self.shadow.state['current_day']=day
        self.shadow.persist()
    def reconcile(self):
        positions=self.broker.positions();orders=self.broker.orders();self.account=self.broker.account()
        if fingerprint(self.account)!=self.config['account_fingerprint']:raise RuntimeError('Paper account identity changed')
        held={p['symbol']:int(float(p['qty'])) for p in positions}
        ours={o['payload']['symbol']:self.actual.held(o['payload']['symbol']) for o in self.actual.state['orders'].values()}
        known={o['payload']['client_order_id'] for o in self.actual.state['orders'].values()}
        self.foreign=any(o['client_order_id'] not in known for o in orders) or any(held.get(s,0)!=ours.get(s,0) for s in set(held)|set(ours))
        # A mismatch prevents new exposure; existing managed exits continue.
    def process(self,now):
        session=self.calendar[self.day];rows=self.grouped.get(self.day,[])
        if not contiguous(rows,session):raise RuntimeError('Current stock bar sequence incomplete')
        events,retests=signals(self.grouped,session)
        for e in events:
            if e['signal_id'] in self.actual.state['processed']:continue
            if e['decision_ms']>now:continue
            e['session_end_ms']=timestamp(datetime.fromisoformat(self.day+'T'+session['close']).replace(tzinfo=ET).isoformat())+900000
            age=now-e['decision_ms']
            self.actual.state['last_signal']=dict(time=e['decision_ms'],family=e['family'],delay_ms=age)
            if age>15000:
                self.actual.state['processed'].append(e['signal_id'])
                self.actual.state['last_signal']['result']='missed_stale_signal'
                if datetime.fromtimestamp(e['decision_ms']/1000,ET).hour<12:self.block_reference(self.day,'missed_stale_signal',e['signal_id'])
                self.shadow.persist()
                continue
            asof={c['symbol']:self.quotes.asof(c['symbol'],e['decision_ms']) for c in self.contracts}
            nearest=next((c for c in self.contracts if c['strike']==nearest_strike(e['close'])),None)
            if datetime.fromtimestamp(e['decision_ms']/1000,ET).hour<12 and nearest:
                q=asof[nearest['symbol']]
                if not self.quotes.connected or not q or not 0<=e['decision_ms']-timestamp(q['t'])<=3000:
                    # OPRA and completed stock bars arrive independently. Retry
                    # the ORIGINAL timestamp inside the existing 15-second gate.
                    # Never substitute a newer price or consume the signal early.
                    self.actual.state['last_signal']['result']='waiting_reference_quote'
                    self.actual.state['last_signal']['reference_quote_ms']=timestamp(q['t']) if q else None
                    if age<15000:continue
                    self.block_reference(self.day,'missing_fresh_reference_quote',e['signal_id'])
                if eligible_quote(q,e['decision_ms']) and math.floor(q['ap']*100+1e-8)<=250:
                    create_plan(self.shadow,e,nearest,q,500)
            elif datetime.fromtimestamp(e['decision_ms']/1000,ET).hour<12:self.block_reference(self.day,'reference_contract_missing',e['signal_id'])
            self.actual.state['processed'].append(e['signal_id'])
            self.shadow.state.setdefault('observed',[]).append(e['signal_id']);self.shadow.persist()
            selected=select_contract(e['close'],self.contracts,asof,e['decision_ms'])
            if selected and afternoon_allowed(e,retests):
                create_plan(self.actual,e,*selected,budget(self.day,self.shadow.state['history']))
            self.actual.state['last_signal']['result']='planned' if e['signal_id'] in self.actual.state['plans'] else 'filtered'
        self.shadow.persist();self.actual.persist()
    def close_reference(self,now):
        pending=self.shadow.state.get('current_day')
        if not pending or pending<=self.shadow.state['history'][-1]['day']:return
        if self.day!=pending:
            start=(datetime.fromisoformat(pending)-timedelta(days=50)).date().isoformat()
            self.calendar={s['date']:s for s in self.broker.calendar(start,pending)}
            self.grouped=grouped_bars(self.broker.bars(start,pending+'T23:59:59Z'),self.calendar,now)
            self.day=pending
        s=self.calendar[self.day];end=timestamp(datetime.fromisoformat(self.day+'T'+s['close']).replace(tzinfo=ET).isoformat())
        if now<end+60000:return
        if any(o['status'] not in TERMINAL for o in self.shadow.state['orders'].values()) or any(self.shadow.held(o['payload']['symbol']) for o in self.shadow.state['orders'].values()):
            self.block_reference(self.day,'unclosed_reference_exposure');return
        if self.shadow.state.get('incomplete_day'):return
        # The clock can close before the final minute is fetched. Refresh the
        # completed session before deciding whether its evidence is complete.
        rows=self.broker.bars(self.day,self.day+'T23:59:59Z')
        self.grouped[self.day]=grouped_bars(rows,self.calendar,now).get(self.day,[])
        rows=self.grouped[self.day]
        if not complete_session(rows,s):
            # SIP history is recoverable; a transient incomplete REST response
            # must not permanently invalidate the already-observed quote path.
            raise RuntimeError('Completed stock bars incomplete: '+self.day)
        events,_=signals(self.grouped,s)
        if any(e['signal_id'] not in self.shadow.state.get('observed',[]) for e in events if datetime.fromtimestamp(e['decision_ms']/1000,ET).hour<12):
            self.block_reference(self.day,'unobserved_reference_signal');return
        net=round(self.shadow.state['cash']-self.shadow.state['session_openings'][self.day],2)
        self.shadow.state['history'].append(dict(day=self.day,shadow=net,net=net,values=[]));self.shadow.persist()
    def cycle(self):
        now=int(time.time()*1000);day=datetime.now(ET).date().isoformat()
        reference_exposed=any(o['status'] not in TERMINAL or self.shadow.held(o['payload']['symbol']) for o in self.shadow.state['orders'].values())
        disconnected=self.quotes.disconnects>getattr(self,'observed_disconnects',0)
        self.observed_disconnects=self.quotes.disconnects
        if reference_exposed and (not self.quotes.connected or disconnected):
            self.block_reference(self.shadow.state.get('current_day',day),'reference_quote_stream_interrupted')
        # Isolate protective work from entry configuration, clock, reference,
        # account and stock-data failures. A failed lot cannot starve another.
        protective_errors=[]
        for engine in (self.actual,self.shadow):
            if now-self.last_reconcile>=2000:
                try:engine.reconcile()
                except Exception as exc:protective_errors.append(type(exc).__name__)
            try:engine.manage(self.quotes,now)
            except Exception as exc:protective_errors.append(type(exc).__name__)
        if protective_errors:raise RuntimeError('Protective reconciliation retry: '+','.join(protective_errors))
        if now-self.last_reconcile>=2000:self.last_reconcile=now
        self.config=json.loads((DATA/'core-config.json').read_text())
        if now-self.last_clock>=30000:
            self.clock=self.broker.request('GET','/v2/clock');self.last_clock=now
        pending=self.shadow.state.get('current_day')
        if pending and pending<day:self.close_reference(now)
        # Reconcile and protect inherited Core positions even if entry data fails.
        if now-getattr(self,'last_account_check',0)>=10000:
            self.reconcile();self.last_account_check=now
        if self.day==day and self.last_tick and now-self.last_tick>10000 and any(self.shadow.held(c['symbol']) for c in self.contracts):
            self.block_reference(day,'reference_processing_gap')
        self.last_tick=now
        if not self.clock['is_open']:
            self.close_reference(now);self.status('market_closed');return
        if self.day!=day:self.prepare(day,now)
        if now-self.last_bars>=3000:
            r=self.broker.bars(day,datetime.fromtimestamp(now/1000,timezone.utc).isoformat())
            self.grouped[day]=grouped_bars(r,self.calendar,now).get(day,[]);self.last_bars=now
        # Retry pending signals between bar refreshes, without another REST read.
        if self.grouped.get(day):self.process(now)
        entries(self.shadow,self.quotes,int(time.time()*1000),self.shadow.free_cash())
        if self.config.get('enabled') and not self.foreign and self.quotes.connected and not self.shadow.state.get('incomplete_day') and not any(p.get('lifecycle_review') for p in self.actual.state['plans'].values()):
            entries(self.actual,self.quotes,int(time.time()*1000),min(float(self.account['cash']),float(self.account.get('options_buying_power',self.account['cash']))))
        self.status('running' if not self.foreign else 'blocked_account_reconciliation')
    def run(self):
        while self.running:
            begin=time.monotonic()
            try:self.error=None;self.cycle()
            except Exception as exc:
                self.error=type(exc).__name__+': '+str(exc)[:180];self.status('recovering')
            time.sleep(max(.05,1-(time.monotonic()-begin)) if self.clock.get('is_open') else 5)

def main():
    os.umask(0o077);DATA.mkdir(exist_ok=True)
    with (DATA/'core.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        worker=Worker()
        def stop(*_):worker.running=False;worker.quotes.stop.set()
        signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
        worker.run()

if __name__=='__main__':main()
