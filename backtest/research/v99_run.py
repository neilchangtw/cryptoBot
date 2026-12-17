"""V99 進場後持倉診斷。參數為含行情的 cryptoBot 根目錄，使用專案 .venv。"""
from pathlib import Path
import sys
import hashlib
import numpy as np
import pandas as pd

project = Path(__file__).resolve().parents[2]
root = Path(sys.argv[1]).resolve() if len(sys.argv)>1 else project
sys.path.insert(0, str(project))
import strategy as st

base = project/'doc/research_results'
out = base/'v99'
out.mkdir(exist_ok=True, parents=True)
H = pd.Timedelta(hours=1)
assert st.BRK_LOOK == 15 and st.L_COND_CHECK_BAR == 2 and st.L_COND_REDUCED_MH == 5

def save(df, name):
    df.to_csv(out/(name+'.csv'), index=False, encoding='utf-8-sig', lineterminator='\n')

# 確認所用行情與 V98 相同。版本控制檔可因 CRLF 而不同。
for r in pd.read_csv(base/'v98/sources.csv').itertuples():
    if r.source.startswith('data/ETHUSDT_'):
        assert hashlib.sha256((root/r.source).read_bytes()).hexdigest()==r.sha256
bars = pd.read_csv(root/'data/ETHUSDT_1h_2020_2026.csv', parse_dates=['datetime'])
clock = pd.DatetimeIndex(bars.datetime+H)
assert clock.is_unique and (clock[1:]-clock[:-1]==H).all()
c,hi,lo = [bars[k].to_numpy() for k in ('close','high','low')]
rates = pd.read_csv(root/'data/ETHUSDT_funding_2020_2026.csv')
rates.index = (pd.to_datetime(rates.calc_time,unit='ms')+8*H).dt.round('h')
mark = pd.read_csv(root/'data/ETHUSDT_mark_1h.csv')
mark.index = pd.to_datetime(mark.open_time_utc)+8*H
assert (rates.index[1:]-rates.index[:-1]==8*H).all()
cash = rates.last_funding_rate * mark.o.reindex(rates.index)
print('缺標記價的結算時點',cash.isna().sum())

def path(cl, high, low, i, side, h):
    # 只切到檢查時點；不傳入最終出場類別或價格。
    sign = 1 if side=='L' else -1
    history = cl[i-st.BRK_LOOK:i]
    level = max(history) if sign==1 else min(history)
    pp = cl[i:i+1+h]
    ep = pp[0]
    assert sign*(ep-level)>0 and len(pp)==h+1
    fav = high if sign==1 else low
    adv = low if sign==1 else high
    mfe = max(0, max(sign*(fav[i+1:i+1+h]-ep)))
    mae = max(0, max(-sign*(adv[i+1:i+1+h]-ep)))
    distance = abs(np.diff(pp)).sum()
    move = sign*(pp[-1]-ep)
    efficiency = move/distance if distance else 0.
    failed = sign*(pp[-1]-level)<=0
    reduced = sign==1 and (pp[2]-ep)/ep<=st.L_COND_EXIT_THRESH
    trigger = move<0 and failed and mfe<mae and efficiency<=-.25
    return dict(level=level, current=pp[-1], float_bp=move/ep*10000,
                mfe_bp=mfe/ep*10000, mae_bp=mae/ep*10000, efficiency=efficiency,
                failed=failed, reduced=reduced, trigger=trigger)

def checkpoint(trades,h,old=False):
    items=[]
    for t in trades.itertuples():
        i=clock.get_loc(t.entry)
        assert abs(c[i]-t.ep)<1e-7
        decision=t.entry+h*H
        if t.exit<=decision:
            continue
        j=i+h+1
        feat=path(c,hi,lo,i,t.side,h)
        assert feat==path(c[:j],hi[:j],lo[:j],i,t.side,h)
        side=1 if t.side=='L' else -1
        row=dict(entry=t.entry, at=decision, side=t.side, h=h, ep=t.ep, **feat)
        row.update(reason=t.reason, exit=t.exit, xp=t.xp)
        row['price_delta_bp']=side*(feat['current']-t.xp)/t.ep*10000-2
        if not old:
            def funding(stop):
                values=cash[(cash.index>t.entry)&(cash.index<=stop)]
                assert values.notna().all()
                return side*t.ntl/t.ep*values.sum()
            assert abs(funding(t.exit)-t.funding)<1e-6
            paid=funding(decision)
            now=feat['float_bp']/10000*t.ntl-t.fee-t.buffer-paid
            baseline=t.exact_net-funding(t.exit)
            row.update(cycle=t.cycle, margin=t.margin, ntl=t.ntl, funded_hold=baseline,
                       funded_early=now-t.ntl*.0002, delta0=now-baseline,
                       delta2=now-baseline-t.ntl*.0002, delta5=now-baseline-t.ntl*.0005,
                       delta_bp=(now-baseline)/t.ntl*10000-2,
                       remaining=baseline-(now-t.ntl*.0002),fund_paid=paid)
        items.append(row)
    return pd.DataFrame(items)

trades=pd.read_csv(base/'v98/trades.csv',parse_dates=['entry','exit'])
audit=pd.read_csv(base/'v98/audit.csv',parse_dates=['entry','exit'])
assert len(trades)==327 and trades.entry.is_unique
assert trades[['entry','exit','side']].notna().all().all()
for field in ['entry','exit','reason','margin']:
    assert trades[field].equals(audit[field]) or (trades[field]==audit[field]).all()
assert (abs(trades.net-audit.net)<.011).all()
trades['exact_net']=audit.net
trades['xp']=audit.xp
rows=pd.concat([checkpoint(trades,h) for h in [3,4,5]],ignore_index=True)
save(rows,'checks')
def summary(a):
    mh=a.reason.eq('MaxHold')
    tp=a.reason.eq('TP')
    return dict(n=len(a), mh=mh.sum(), tp=tp.sum(), positive=(a.funded_hold>0).sum(),
                hold=a.funded_hold.sum(), early=a.funded_early.sum(),
                delta0=a.delta0.sum(), delta2=a.delta2.sum(), delta5=a.delta5.sum(),
                mh_delta=a.loc[mh,'delta2'].sum(), other_delta=a.loc[~mh,'delta2'].sum(),
                mean_bp=a.delta_bp.mean(), median_bp=a.delta_bp.median(),
                mean_left=a.remaining.mean(), median_left=a.remaining.median(),
                kept_better=(a.remaining>0).sum())
stats=[]
for h,t in rows.groupby('h'):
    loss=t[t.float_bp<0]
    for label,part in [('open',t),('loss',loss),('control',loss[~loss.trigger]),('trigger',t[t.trigger])]:
        stats.append(dict(h=h,group=label,**summary(part)))
result=pd.DataFrame(stats)
save(result,'comparison')
print(result.round(3).to_string(index=False))
main=rows[rows.trigger & rows.h.eq(4)]
assert main.entry.is_unique and len(main)>0
save(main,'triggered')
parts=[]
for key in ['cycle','side','reduced','reason']:
    for val,t in main.groupby(key):
        parts.append(dict(group=key,value=val,**summary(t)))
parts=pd.DataFrame(parts)
save(parts,'breakdown')
print(parts.round(2).to_string(index=False))

months=pd.period_range('2023-11','2026-10',freq='M')
totals=main.groupby(main.entry.dt.to_period('M')).delta_bp.agg(['sum','count']).reindex(months,fill_value=0)
assert totals['count'].sum()==len(main)
samples=np.random.default_rng(99).integers(0,36,(10000,36))
sums=totals.to_numpy()[samples].sum(axis=1)
sums=sums[sums[:,1]>0]
low,high=np.quantile(sums[:,0]/sums[:,1],[.025,.975])
years=(main.groupby('cycle').delta2.sum()>0).sum()
share=main.reason.eq('TP').sum()/trades.reason.eq('TP').sum()
gates=pd.DataFrame([
    ('至少30筆',len(main),len(main)>=30),
    ('總改善為正',main.delta2.sum(),main.delta2.sum()>0),
    ('平均改善為正',main.delta_bp.mean(),main.delta_bp.mean()>0),
    ('95%區間下界為正',low,low>0),('至少兩段改善',years,years>=2),
    ('5bp為正',main.delta5.sum(),main.delta5.sum()>0),('止盈不超過10%',share,share<=.10),
    ('排除最大改善仍正',main.delta2.sum()-main.delta2.max(),main.delta2.sum()>main.delta2.max())
],columns=['metric','value','passed'])
save(gates,'gates')
print(gates.to_string(index=False), 'CI',low,high,'通過',gates.passed.all())
save(pd.DataFrame([dict(low=low,high=high,valid=len(sums),seed=99)]),'interval')
cross=[]
for v,name in [(57,'baseline'),(77,'candidate')]:
    legacy=pd.read_csv(base/f'v{v}/{name}_trades.csv',parse_dates=['t_in','t_out'])
    legacy=legacy[(legacy.t_out>='2021-01-01') & (legacy.t_out<'2026-11-01')].copy()
    legacy['entry']=legacy.t_in+8*H
    legacy['exit']=legacy.t_out+8*H
    t=checkpoint(legacy,4,True)
    t=t[t.trigger]
    cross.append(dict(version=v,n=len(t),mean_bp=t.price_delta_bp.mean(),
                      median_bp=t.price_delta_bp.median(),mh=t.reason.eq('MH').sum(),
                      tp=t.reason.eq('TP').sum()))
save(pd.DataFrame(cross),'historical')
print(cross)
