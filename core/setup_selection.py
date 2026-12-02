"""Source-fed daily scenarios plus causal completed/partially formed 5m setups."""
from detector import features_for_day

def scenario_features(rows,plan,bias_basis='completed_five'):
    if bias_basis not in ['completed_five','current_price']:raise ValueError('Unknown bias basis')
    basic=features_for_day(rows,{})
    result=[]
    for i,(bar,base) in enumerate(zip(rows,basic)):
        close=float(bar['c']);prior=float(rows[i-1]['c']) if i else float(bar['o'])
        start=(i//5)*5;five_open=float(rows[start]['o']);last_complete=((i+1)//5)*5-1
        closed_close=float(rows[last_complete]['c']) if last_complete>=0 else None
        closed_available=int(rows[last_complete]['t'])+60000 if last_complete>=0 else None
        if base['decision_ms']<plan['available_ms']:bias='plan_unavailable'
        else:
            bias_price=closed_close if bias_basis=='completed_five' else close
            bias='neutral' if bias_price is None else 'calls' if bias_price>plan['bull'] else 'puts' if bias_price<plan['bear'] else 'neutral'
        scores={family:{'calls':0,'puts':0} for family in ['confirm','flip','resume','turn']}
        previous_start=start-5
        previous_direction=(float(rows[start-1]['c'])-float(rows[previous_start]['o'])) if previous_start>=0 else 0
        for side,sign,boundary in [('calls',1,plan['bull']),('puts',-1,plan['bear'])]:
            momentum=sign*(close-float(bar['o']))>0 and sign*(close-prior)>0
            previous_bias=result[-1]['bias'] if result else 'plan_unavailable'
            if bias==side and previous_bias!=side and momentum:scores['confirm'][side]=1
            prior_partial=prior if i>start else five_open
            flipped=sign*(prior_partial-five_open)<=0<sign*(close-five_open)
            if previous_start>=0 and sign*previous_direction<0 and flipped and momentum:scores['flip'][side]=1
            if i%5==4 and previous_start>=0 and sign*previous_direction<0 and sign*(close-five_open)>0 and momentum:
                scores['resume'][side]=1
            # A turn must have an actual pullback in the current/previous candle,
            # not just another one-minute directional bar in a continuous trend.
            tolerance=.15*base['atr'];preceding=rows[max(0,i-3):i]
            pullback=sign*previous_direction<0 or (i>start and sign*(prior-five_open)<=0)
            touched=any(float(r['l'])<=level+tolerance and float(r['h'])>=level-tolerance
                        for r in preceding for level in [boundary,base['vwap']])
            beyond_previous=bool(i) and sign*(close-float(rows[i-1]['h' if sign==1 else 'l']))>0
            if pullback and touched and beyond_previous and momentum:scores['turn'][side]=1
        stays=bias in ['calls','puts'] and (close>plan['bull'] if bias=='calls' else close<plan['bear'])
        result.append({k:base[k] for k in ['decision_ms','close','vwap','atr','ema9','ema20']} | {
            'day':plan.get('day',''),'five_bucket':start//5,'five_open':five_open,
            'five_close_so_far':close,'five_complete':i%5==4,'closed_five_close':closed_close,
            'closed_five_available_ms':closed_available,'bias':bias,'current_stays_in_bias':stays,
            'bull_confirmed':i>0 and close>prior and close>float(bar['o']) and close>float(rows[i-1]['h']),
            'bear_confirmed':i>0 and close<prior and close<float(bar['o']) and close<float(rows[i-1]['l']),
            'bull_threshold':plan['bull'],'bear_threshold':plan['bear'],'scores':scores})
    return result

def emit_setups(features,rule):
    events=[];last={};candle_used=set();cooldown=rule['cooldown_minutes']*60000
    for row in features:
        side=row['bias']
        if side not in ['calls','puts'] or not row['current_stays_in_bias']:continue
        sign=1 if side=='calls' else -1
        if rule['require_vwap'] and sign*(row['close']-row['vwap'])<=0:continue
        family=next((f for f in rule['families'] if row['scores'][f][side]),None)
        if family is None:continue
        key=(row['day'],side);candle=(*key,row['five_bucket'])
        if candle in candle_used or row['decision_ms']-last.get(key,-10**20)<cooldown:continue
        last[key]=row['decision_ms'];candle_used.add(candle)
        events.append({k:row[k] for k in ['decision_ms','day','close','vwap','atr','ema9','ema20','bull_threshold','bear_threshold']} |
                      {'side':side,'family':family,'score':1})
    return events
