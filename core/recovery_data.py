"""Acquire private evidence only; never updates journals or submits orders.

Run manually after installing the optional recovery requirements. ThetaData's
existing key is supplied as CORE_RECOVERY_THETA_KEY. Credentials never enter
output files, source control, or diagnostic messages. Quotes are retained at
provider tick frequency, with condition codes and displayed sizes unchanged.
"""
from datetime import date,datetime,timedelta,timezone
import hashlib,json,logging,os
from pathlib import Path

from engine import save
from strategy import ET,signals,nearest_strike
from transport import Broker
from worker import grouped_bars,complete_session


def acquisition_plan(reference,calendar,grouped,now):
    latest=reference['history'][-1]['day']
    sessions={s['date']:s for s in calendar}
    completed=[d for d,s in sessions.items() if latest<d and
        datetime.fromisoformat(d+'T'+s['close']).replace(tzinfo=ET)+timedelta(minutes=1)<=now]
    result=[]
    for day in sorted(completed):
        prior=sorted(d for d in sessions if d<day)[-20:]
        if len(prior)!=20 or any(not complete_session(grouped.get(d,[]),sessions[d]) for d in prior+[day]):
            raise ValueError('Incomplete SIP evidence for '+day)
        events,_=signals({d:grouped[d] for d in prior+[day]},sessions[day])
        for event in events:
            if datetime.fromtimestamp(event['decision_ms']/1000,ET).hour>=12:continue
            strike=nearest_strike(event['close'])
            result.append(event|dict(strike=strike,symbol='SPY'+day[2:4]+day[5:7]+day[8:10]+'C'+f'{strike*1000:08d}'))
    return dict(sessions=sorted(completed),signals=result)


def windows(event):
    start=datetime.fromtimestamp(event['decision_ms']/1000,ET)-timedelta(seconds=4)
    end=datetime.fromisoformat(event['cutoff'])+timedelta(seconds=30)
    while start<end:
        stop=min(start+timedelta(minutes=2),end)
        yield start,stop
        start=stop


class DeadlineStub:
    def __init__(self,delegate):self.delegate=delegate
    def GetOptionHistoryQuote(self,request):
        return self.delegate.GetOptionHistoryQuote(request,timeout=90)


def acquire_quotes(client,plan,root):
    receipts=[]
    for event in plan['signals']:
        folder=root/event['symbol'];folder.mkdir(parents=True,exist_ok=True)
        for start,end in windows(event):
            path=folder/(start.strftime('%H%M%S')+'_'+end.strftime('%H%M%S')+'.parquet')
            receipt=path.with_suffix('.json')
            if receipt.exists():
                old=json.loads(receipt.read_text())
                if old.get('complete') and ((old.get('rows')==0 and not path.exists()) or
                        (path.exists() and hashlib.sha256(path.read_bytes()).hexdigest()==old.get('sha256'))):
                    receipts.append(old);continue
            item=dict(symbol=event['symbol'],start=start.isoformat(),end=end.isoformat(),
                      interval='tick',complete=False,provider='ThetaData')
            try:
                frame=client.option_history_quote(symbol='SPY',expiration=date.fromisoformat(event['day']),
                    date=date.fromisoformat(event['day']),strike=f"{event['strike']:.3f}",right='call',interval='tick',
                    start_time=start.strftime('%H:%M:%S'),end_time=end.strftime('%H:%M:%S'))
                required={'timestamp','bid','ask','bid_size','ask_size','bid_condition','ask_condition'}
                if not required<=set(frame.columns):raise ValueError('Quote schema incomplete')
                frame.write_parquet(path,compression='zstd')
                item.update(complete=True,rows=frame.height,sha256=hashlib.sha256(path.read_bytes()).hexdigest())
            except Exception as exc:
                # NoDataFound is not silently converted into a complete zero-P&L
                # session; missing provider coverage remains visible for review.
                item['error_type']=type(exc).__name__
            item['retrieved_at']=datetime.now(timezone.utc).isoformat()
            save(receipt,item);receipts.append(item)
        save(root/'receipts.json',receipts)
        print(json.dumps(dict(event='reference_evidence',day=event['day'],symbol=event['symbol'],
            chunks=len(receipts),unresolved=sum(not r['complete'] for r in receipts))),flush=True)
    return receipts


def main():
    os.umask(0o077);logging.disable(logging.CRITICAL)
    root=Path(os.environ.get('PAPER_PRIVATE','/data'))
    reference=json.loads((root/'core-reference-state.json').read_text())
    now=datetime.now(timezone.utc)
    start=(date.fromisoformat(reference['history'][-1]['day'])-timedelta(days=50)).isoformat()
    broker=Broker(json.loads(os.environ['ALPACA_PAPER_CONFIG']))
    calendar=broker.calendar(start,now.astimezone(ET).date().isoformat())
    bars=broker.bars(start,now.isoformat())
    grouped=grouped_bars(bars,{s['date']:s for s in calendar},int(now.timestamp()*1000))
    plan=acquisition_plan(reference,calendar,grouped,now)
    output=root/'core-recovery-evidence';output.mkdir(exist_ok=True)
    save(output/'stock-calendar.json',dict(calendar=calendar,bars=bars,retrieved_at=now.isoformat()))
    save(output/'plan.json',plan)
    # Import only in this explicit, read-only recovery job, never in the worker.
    from thetadata import ThetaClient
    key=os.environ['CORE_RECOVERY_THETA_KEY']
    client=ThetaClient(api_key=key,dataframe_type='polars',
        auth_url='https://nexus-api.thetadata.us/identity/terminal/auth_user',
        mdds_host='mdds-01.thetadata.us',mdds_port='443',insecure_channel=False)
    client.stub=DeadlineStub(client.stub)
    receipts=acquire_quotes(client,plan,output)
    print(json.dumps(dict(event='reference_evidence_finished',sessions=plan['sessions'],
        signals=len(plan['signals']),unresolved=sum(not r['complete'] for r in receipts))),flush=True)


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print(json.dumps(dict(event='reference_evidence_failed',error_type=type(exc).__name__)),flush=True)
        raise SystemExit(1)
