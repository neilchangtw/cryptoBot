"""T133 監控門檻與空月對照。只處理已平倉的監控損益，不下單。"""
import numpy as np
import pandas as pd
import edge_falsify as ef

CUT = pd.Timestamp('2024-11-01')


def cusum(x, k):
    seq = np.cumsum(k - np.array(x, float))
    return seq - np.minimum.accumulate(np.minimum(seq, 0))


def red_rate(x, k, shock):
    windows = np.lib.stride_tricks.sliding_window_view(x, 30)
    return np.mean([max(cusum(block-shock, k)) > 800 for block in windows])


def red_stats(frame, k):
    x = frame.r.to_numpy()
    s = cusum(x, k)
    red = s > 800
    entries = np.flatnonzero(red & ~np.r_[False, red[:-1]])
    future = [x[i+1:i+31].sum() for i in entries if i+31 <= len(x)]
    return dict(k=k, peak=max(s), yellow=((s>600) & ~red).sum(), red=red.sum(),
                fraction=red.mean(), first=frame.exit.iloc[entries[0]] if len(entries) else None,
                episodes=len(entries), followed=len(future), positive=sum(v>0 for v in future),
                subsequent_mean=np.mean(future) if future else None, starts=len(x)-29,
                ordinary=red_rate(x,k,0), stress=red_rate(x,k,30))


def check(frame):
    codes = [ef._norm_exit(c) for c in frame.reason]
    pnls = frame.r.tolist()
    hp = [ef._check_edge(pnls)[0], ef._check_continuation(codes)[0], ef._check_tail(pnls,codes)[0]]
    worst = min(round(x,1) for x in hp if x is not None)
    tp, mh = codes.count('TP'), codes.count('MH')
    return dict(n=len(frame), average=np.mean(pnls), mh=mh, tp=tp,
                ratio=tp/(tp+mh) if tp+mh>=5 else np.nan, sn=codes.count('SN'),
                worst=min(pnls), edge_hp=hp[0], cont_hp=hp[1], tail_hp=hp[2],
                light='綠' if worst>=60 else '黃' if worst>=25 else '紅')


def month_step(previous, n, added, pending, light):
    if pending:
        return '當月預覽', previous
    if added == 0:
        return '無新增平倉', previous
    if n < 30:
        return '樣本不足', previous
    if light not in ('綠','黃','紅'):
        return '待核對', previous
    return light, 0 if light == '綠' else previous+1


def month_history(name, frame):
    result = []
    old = new = 0
    for start in pd.date_range('2022-11-01','2026-10-01',freq='MS'):
        last = start + pd.DateOffset(months=1)
        seen = frame[frame.exit < last]
        tail = seen.tail(30)
        added = int((seen.exit >= start).sum())
        light = check(tail)['light'] if len(tail)>=10 else None
        old = min(6,old+1) if light in ('紅','黃') else 0
        status, new = month_step(new, len(tail), added, False, light)
        result.append(dict(series=name, month=start.strftime('%Y-%m'), added=added, n=len(tail),
                           legacy=light, legacy_streak=old, proposed=status, active_streak=new,
                           repeated=added==0 and old>=2, new_alarm=added>0 and new==2))
    return result


def analyse(ledgers, out):
    samples, monthly, alerts, windows = [], [], [], []
    for key, t in ledgers.items():
        before = t[t.exit<CUT]
        after = t[t.exit>=CUT]
        monthly.extend(month_history(key,t))
        for stage, f in [('前段',before),('後段',after),('全段',t)]:
            samples.append(dict(series=key, part=stage, **check(f)))
            for label, k in [('V29',14.3),('前段均值一半',before.r.mean()/2),('純回撤',0.)]:
                alerts.append(dict(series=key, part=stage, model=label, **red_stats(f,k)))
            for i in range(30,len(f)+1):
                chunk = f.iloc[i-30:i]
                windows.append(dict(series=key, part=stage, end=chunk.exit.iloc[-1],
                                    span=(chunk.exit.iloc[-1]-chunk.exit.iloc[0]).days,
                                    **check(chunk)))
    w = pd.DataFrame(windows)
    stats = []
    for (key, stage), z in w.groupby(['series','part']):
        row = dict(series=key, part=stage, n=len(z), red=(z.light=='紅').sum(),
                   yellow=(z.light=='黃').sum())
        for metric in ['average','ratio','sn','worst','span']:
            for q in (10,50,90):
                row[metric+str(q)] = z[metric].quantile(q/100)
        stats.append(row)
    for file, rows in [('reference',samples),('months',monthly),('alerts',alerts),('windows',stats)]:
        pd.DataFrame(rows).to_csv(out/(file+'.csv'), index=False, float_format='%.8g',
                                  encoding='utf-8-sig',lineterminator='\n')
