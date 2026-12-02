"""Daily state is fixed before the open, from completed shadow observations."""
from datetime import date,timedelta
import math

RULES=['fixed500','monthly375625','allday500','allday1000','month750',
       'month1000','month1000cap350','rolling1000','dual1000','mtd3_1000',
       'mtd5_1000','brake250_1000','brake500_1000','loss3_month1000']

def regime(rule,day,history):
    assert all(r['day']<day for r in history),'Future observation in regime'
    previous=(date.fromisoformat(day).replace(day=1)-timedelta(days=1)).isoformat()[:7]
    prior=[r for r in history if r['day'][:7]==previous]
    current=[r for r in history if r['day'][:7]==day[:7]]
    monthly=sum(r['shadow'] for r in prior);mtd=sum(r['shadow'] for r in current)
    rolling=sum(r['shadow'] for r in history[-20:]) if len(history)>=20 else 0
    n=sum(len(r['values']) for r in current)
    label='neutral';size=1000
    if rule=='fixed500':pass
    elif rule=='monthly375625':
        net=sum(r['net'] for r in prior)
        return dict(budget=625 if net>.005 else 375 if net<-.005 else 500,
                    all_day=False,cap=250,attempts=None,label='monthly_control')
    elif rule.startswith('allday'):
        return dict(budget=int(rule[6:]),all_day=True,cap=250,attempts=None,label='all_day_control')
    elif rule=='rolling1000':label='strong' if rolling>.005 else 'cold' if rolling<-.005 else 'neutral'
    elif rule=='dual1000':
        label=('strong' if monthly>.005 and rolling>.005 else 'pause' if monthly<-.005 and rolling<-.005
               else 'cold' if monthly<-.005 or rolling<-.005 else 'neutral')
    elif rule.startswith('mtd'):
        need=3 if rule=='mtd3_1000' else 5
        if n>=need:label='strong' if mtd>.005 else 'cold' if mtd<-.005 else 'neutral'
    else:
        label='strong' if monthly>.005 else 'cold' if monthly<-.005 else 'neutral'
        if rule=='month750':size=750
        if rule.startswith('brake'):
            threshold=250 if rule=='brake250_1000' else 500
            if mtd<=-threshold+.005:label='cold'
        if rule=='loss3_month1000':
            values=[v for r in history for v in r['values']]
            if len(values)>=3 and all(v<0 for v in values[-3:]):label='pause'
    return dict(budget=size if label=='strong' else 250 if label=='cold' else 0 if label=='pause' else 500,
        all_day=label=='strong',cap=350 if rule=='month1000cap350' and label=='strong' else 250,
        attempts=1 if label=='cold' else 0 if label=='pause' else None,label=label)


def accept(state,afternoon,reference,submitted):
    if not state['budget']:return 'regime_pause'
    if afternoon and not state['all_day']:return 'afternoon'
    if math.floor(reference*100+1e-8)>state['cap']:return 'contract_price_cap'
    if state['attempts'] is not None and submitted>=state['attempts']:return 'regime_attempt_limit'
    return None
