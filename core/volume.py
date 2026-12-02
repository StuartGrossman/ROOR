from statistics import median

def volume_features(grouped):
    history=[];result={}
    for day,rows in sorted(grouped.items()):
        ratios=[];signed=[]
        for i,b in enumerate(rows):
            known=[float(prior[i]['v']) for prior in history[-20:] if len(prior)>i]
            normal=median(known) if len(known)>=5 else 0
            ratio=float(b['v'])/normal if normal>0 else None
            ratios.append(ratio)
            signed.append(None if ratio is None else (1 if b['c']>b['o'] else -1 if b['c']<b['o'] else 0)*ratio)
            pressure=sum(signed[-6:]) if len(signed)>=6 and all(x is not None for x in signed[-6:]) else None
            result[b['t']+60000]={'participation_ratio':ratio,'pressure':pressure}
        history.append(rows)
    return result
