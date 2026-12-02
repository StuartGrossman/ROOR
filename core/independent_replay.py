from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
from bisect import bisect_right
import math
ET=ZoneInfo('America/New_York')

def nearest_strike(price):return math.floor(float(price)+.5-1e-9)

def reference_ask(times,asks,valid,decision):
    index=bisect_right(times,decision)-1
    if index<0 or decision-times[index]>3000 or not valid[index]:return None
    return float(asks[index]),int(times[index])

def stamp(milliseconds):return datetime.fromtimestamp(milliseconds/1000,ET).isoformat(timespec='milliseconds')

def plan_for_signal(signal,ask,later_signals):
    day=signal['day'];strike=nearest_strike(signal['close']);side=signal['side']
    symbol=f'SPY{day[2:4]}{day[5:7]}{day[8:10]}{"C" if side=="calls" else "P"}{strike*1000:08d}'
    events=[{'kind':'entry','message_id':signal['signal_id'],'sent_at':stamp(signal['decision_ms'])}]
    for other in later_signals:
        elapsed=other['decision_ms']-signal['decision_ms']
        if other['day']==day and other['side']==side and 120_000<=elapsed<=1_800_000:
            events.append({'kind':'add','message_id':signal['signal_id']+':add:'+other['signal_id'],
                           'sent_at':stamp(other['decision_ms'])})
    cutoff=datetime.fromisoformat(day+'T15:15:00').replace(tzinfo=ET)
    return {'message_id':signal['signal_id'],'day':day,'ticker':'SPY','strike':strike,'side':side,
            'symbol':symbol,'premium':ask,'sent_at':stamp(signal['decision_ms']),
            'notes':'Independent market signal; causal nearest strike and ask anchor; market-signal adds; no chat exits.',
            'expiry_basis':'Fixed same-day expiration; valid historical quote proves contract existence at decision.',
            'cutoff':cutoff.isoformat(),'fetch_end':(cutoff+timedelta(seconds=30)).isoformat(),
            'events':sorted(events,key=lambda e:e['sent_at'])}

def compact_metrics(rows,calendar,fee,starting_capital):
    from performance_metrics import metrics
    result=metrics(rows,calendar,starting_capital,fee_per_contract_side=fee)
    result['risk_basis']=f'Daily returns on beginning-of-day equity, ${starting_capital:,.0f} initial capital; end-of-day drawdown.'
    net_values=[]
    for row in rows:
        if row.get('pnl') is None:continue
        sides=sum(lot['qty']+sum(fill['qty'] for fill in lot['exits'] if fill['side']=='sell') for lot in row['lots'])
        net_values.append(round(row['pnl']-fee*sides,2))
    wins=sum(v for v in net_values if v>0);losses=-sum(v for v in net_values if v<0)
    unresolved=[r['message_id'] for r in rows if r['status'] in ['unpriced_remainder','unliquidated_at_close','open_at_cutoff','missing_quote_path']]
    result['profit_factor']=wins/losses if losses and not unresolved else None
    result['unresolved_entries']=unresolved
    assert math.isclose(sum(net_values),result['net_pnl'],abs_tol=.001)
    result['best_trade_net']=max(net_values,default=None)
    result['net_excluding_best_three']=round(sum(net_values)-sum(sorted(net_values,reverse=True)[:3]),2)
    return result
