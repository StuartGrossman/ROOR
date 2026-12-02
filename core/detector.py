"""Original completed-bar indicator calculation."""

def features_for_day(rows, daily_levels, tolerance_atr=.15):
    features=[]
    ema9=ema20=None
    total_volume=total_value=0.0
    ranges=[]
    vwap_history=[]
    for i, row in enumerate(rows):
        close, high, low, opening = (float(row[k]) for k in ['c','h','l','o'])
        volume=float(row['v'])
        total_volume+=volume
        total_value+=volume*float(row['vw'])
        vwap=total_value/total_volume if total_volume else close
        previous_close=float(rows[i-1]['c']) if i else opening
        ranges.append(max(high-low,abs(high-previous_close),abs(low-previous_close)))
        atr=max(sum(ranges[-20:])/len(ranges[-20:]),.01)
        ema9=close if ema9 is None else ema9+.2*(close-ema9)
        ema20=close if ema20 is None else ema20+2/21*(close-ema20)
        tolerance=tolerance_atr*atr
        preceding=rows[max(0,i-3):i]
        trailing=rows[max(0,i-30):i]
        levels=[float(v) for v in daily_levels.values() if v is not None]
        if i>=5: levels.extend([max(float(r['h']) for r in rows[:5]),min(float(r['l']) for r in rows[:5])])
        if i>=15: levels.extend([max(float(r['h']) for r in rows[:15]),min(float(r['l']) for r in rows[:15])])
        if len(trailing)>=5: levels.extend([max(float(r['h']) for r in trailing),min(float(r['l']) for r in trailing)])
        relative_volume=volume/(sum(float(r['v']) for r in rows[max(0,i-20):i])/min(i,20)) if i else 1.0
        position=(close-low)/max(high-low,.0001)
        slope=vwap-vwap_history[max(0,i-3)] if i else 0.0
        scores={name:{'calls':0,'puts':0} for name in ['vwap','level','pullback','reversal']}
        if i>=3:
            prior_lows=min(float(r['l']) for r in preceding)
            prior_highs=max(float(r['h']) for r in preceding)
            near_vwap=prior_lows<=vwap+tolerance and prior_highs>=vwap-tolerance
            bullish=close>previous_close and close>opening
            bearish=close<previous_close and close<opening
            crossed_up=previous_close<=vwap_history[-1] and close>vwap
            crossed_down=previous_close>=vwap_history[-1] and close<vwap
            vwap_long=close>vwap and near_vwap and bullish and (crossed_up or close>float(rows[i-1]['h'])) and slope>=-.05*atr
            vwap_short=close<vwap and near_vwap and bearish and (crossed_down or close<float(rows[i-1]['l'])) and slope<=.05*atr
            level_long=bullish and any(previous_close<=level<close and low<=level+tolerance for level in levels)
            level_short=bearish and any(close<level<=previous_close and high>=level-tolerance for level in levels)
            pullback_long=bullish and close>vwap and close>ema9 and prior_lows<=ema9+tolerance and position>=.6
            pullback_short=bearish and close<vwap and close<ema9 and prior_highs>=ema9-tolerance and position<=.4
            reversal_long=bool(trailing) and close<vwap-.5*atr and low<=min(float(r['l']) for r in trailing)+tolerance and bullish and position>=.6
            reversal_short=bool(trailing) and close>vwap+.5*atr and high>=max(float(r['h']) for r in trailing)-tolerance and bearish and position<=.4
            signals={'vwap':(vwap_long,vwap_short),'level':(level_long,level_short),
                     'pullback':(pullback_long,pullback_short),'reversal':(reversal_long,reversal_short)}
            for family,(long_signal,short_signal) in signals.items():
                if long_signal: scores[family]['calls']=1+int(relative_volume>=1)+int(ema9>ema20)+int(position>=.75)
                if short_signal: scores[family]['puts']=1+int(relative_volume>=1)+int(ema9<ema20)+int(position<=.25)
        features.append({'decision_ms':int(row['t'])+60_000,'close':close,'vwap':vwap,'atr':atr,
                         'ema9':ema9,'ema20':ema20,'relative_volume':relative_volume,'scores':scores})
        vwap_history.append(vwap)
    return features
