"""V100，從已核對的 V98 基準逐筆重建進場首小時。參數為行情所在的專案目錄。"""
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
out = base/'v100'
out.mkdir(parents=True,exist_ok=True)
H = pd.Timedelta(hours=1)
Q = H/4
assert st.BRK_LOOK == 15
def emit(df, name):
    df.to_csv(out/(name+'.csv'), index=False, encoding='utf-8-sig',
              float_format='%.10f',lineterminator='\n')

for r in pd.read_csv(base/'v98/sources.csv').itertuples():
    if r.source.startswith('data/ETHUSDT_'):
        assert hashlib.sha256((root/r.source).read_bytes()).hexdigest()==r.sha256
def loadbars(name, step):
    b=pd.read_csv(root/'data'/name,parse_dates=['datetime']).set_index('datetime')
    assert (b.index[1:]-b.index[:-1]==step).all() and b.notna().all().all()
    return b
hour=loadbars('ETHUSDT_1h_2020_2026.csv',H)
bars=loadbars('ETHUSDT_15m_2020_2026.csv.gz',Q)
agg=bars.resample('h').agg(dict(open='first',high='max',low='min',close='last'))
assert agg.index.equals(hour.index) and (agg==hour[agg.columns]).all().all()
prev=hour.close.shift()
atr=(np.maximum(hour.high,prev)-np.minimum(hour.low,prev)).rolling(14).mean()
rates=pd.read_csv(root/'data/ETHUSDT_funding_2020_2026.csv')
rates.index=(pd.to_datetime(rates.calc_time,unit='ms')+8*H).dt.round('h')
mark=pd.read_csv(root/'data/ETHUSDT_mark_1h.csv')
mark.index=pd.to_datetime(mark.open_time_utc)+8*H
assert (rates.index[1:]-rates.index[:-1]==8*H).all()
fund=rates.last_funding_rate * mark.o.reindex(rates.index)

trades=pd.read_csv(base/'v98/trades.csv',parse_dates=['entry','exit'])
audit=pd.read_csv(base/'v98/audit.csv',parse_dates=['entry','exit'])
assert len(trades)==327 and trades.entry.is_unique
for field in ['entry','exit','reason','margin']:
    assert (trades[field]==audit[field]).all()
assert abs(trades.net-audit.net).max()<.011
trades['xp']=audit.xp
trades['net']=audit.net
assert np.allclose(trades.ntl,trades.margin*20)
assert np.allclose(trades.fee,trades.ntl*.001) and (trades.buffer==5).all()
print('核對行情',len(hour),len(bars),'交易',len(trades))

def prefix(frame, ep, sign, line, scale, tp, sn):
    # 僅傳已收盤的區間，先處理盤中硬單。
    for b in frame.itertuples():
        if (b.low<=sn if sign==1 else b.high>=sn):
            return 'SafeNet'
        if tp is not None and (b.high>=tp*1.0001 if sign==1 else b.low<=tp*.9999):
            return 'TP'
    prices=frame.close.to_numpy()
    first=sign*(prices[0]-ep)<0
    inside=sign*(prices-line)<=0
    adverse=sign*(prices[-1]-ep)<0
    fav=frame.high.max()-ep if sign>0 else ep-frame.low.min()
    bad=ep-frame.low.min() if sign>0 else frame.high.max()-ep
    return dict(first_bad=first,inside=inside[-1],ever_inside=inside.any(),
                loss=adverse,current=prices[-1],float_bp=sign*(prices[-1]-ep)/ep*1e4,
                mfe_atr=max(0,fav)/scale,mae_atr=max(0,bad)/scale,
                abnormal=bad>=scale,mae_larger=bad>fav)

def checkpoints(data,old=False):
    rows=[]
    for t in data.itertuples():
        at=t.entry
        i=hour.index.get_loc(at)
        ep=t.ep
        sign=1 if t.side=='L' else -1
        assert hour.close.iloc[i-1]==ep
        past=hour.close.iloc[i-16:i-1]
        line=past.max() if sign==1 else past.min()
        assert sign*(ep-line)>0 and t.exit>=at+H and atr.iloc[i-1]>0
        sn=ep*(1-st.L_SAFENET_PCT if sign>0 else 1+st.S_SAFENET_PCT)
        tp=None if old else ep*(1+st.get_l_tp(t.regime) if sign>0 else 1-st.S_TP_PCT)
        if not old:
            assert abs(tp-t.target)<.011
            assert abs(t.net-(sign*(t.xp-ep)*t.ntl/ep-t.fee-t.buffer))<1e-7
            def funding(stop):
                cash=fund[(fund.index>at)&(fund.index<=stop)]
                assert cash.notna().all()
                return cash.sum()*sign*t.ntl/ep
            assert abs(funding(t.exit)-t.funding)<1e-7
        main=None
        for k in ([2] if old else [1,2,4]):
            now=at+k*Q
            frame=bars.loc[at:now-Q]
            assert len(frame)==k and frame.index[-1]+Q==now
            feat=prefix(frame,ep,sign,line,atr.iloc[i-1],tp,sn)
            access=dict(entry=at,minute=k*15,at=now,side=t.side)
            if isinstance(feat,str):
                if not old:
                    assert t.exit==at+H and t.reason==feat
                rows.append(dict(**access,status=feat))
                continue
            if t.exit<=now:
                assert t.reason not in ['SafeNet','TP']
                rows.append(dict(**access,status=t.reason))
                continue
            if k==2:
                main=bool(feat['first_bad'] and feat['inside'])
            trigger=feat['first_bad'] if k==1 else main and feat['inside']
            if k==4:
                assert main is not None
            # 下根開盤僅做成交估計，不參與訊號。
            px=bars.at[now,'open']
            item=dict(**access,status='open',**feat,ep=ep,level=line,atr=atr.iloc[i-1],
                      signal=bool(trigger),next_open=px,reason=t.reason,exit=t.exit,
                      price_diff_bp=sign*(px-t.xp)/ep*1e4-2)
            if not old:
                held=t.net-funding(t.exit)
                early=sign*(px-ep)*t.ntl/ep-t.fee-t.buffer-funding(now)
                diff=early-held
                item.update(regime=t.regime,cycle=t.cycle,margin=t.margin,ntl=t.ntl,
                            hold=held,early2=early-t.ntl*.0002,delta0=diff,
                            delta2=diff-t.ntl*.0002,delta5=diff-t.ntl*.0005,
                            close2=diff-t.ntl*.0002+sign*(feat['current']-px)*t.ntl/ep,
                            bp=diff*10000/t.ntl-2,net_win=held>0)
            rows.append(item)
    return pd.DataFrame(rows)

checks=checkpoints(trades)
emit(checks,'checks')
print(checks.groupby(['minute','status']).size())
opened=checks[checks.status.eq('open')].copy()
for col in ['signal','first_bad','inside','ever_inside','loss','abnormal','mae_larger','net_win']:
    opened[col]=opened[col].astype(bool)
t15,t30,t60=[opened[opened.minute.eq(k)].copy() for k in [15,30,60]]
primary=t30[t30.signal].copy()
assert primary.loss.all() and primary.entry.is_unique
assert len(primary)>0
emit(primary,'triggered')
print('主測',len(primary))

def summary(a):
    mh=a.reason.eq('MaxHold')
    tp=a.reason.eq('TP')
    return dict(n=len(a),mh=mh.sum(),tp=tp.sum(),net_win=a.net_win.sum(),
                win_rate=a.net_win.mean(),hold_better=(a.delta2<0).sum(),
                hold_rate=(a.delta2<0).mean(),hold=a.hold.sum(),early=a.early2.sum(),
                delta0=a.delta0.sum(),delta2=a.delta2.sum(),delta5=a.delta5.sum(),
                close2=a.close2.sum(),mh_delta=a.loc[mh,'delta2'].sum(),
                tp_delta=a.loc[tp,'delta2'].sum(),avg_bp=a.bp.mean(),med_bp=a.bp.median(),
                mean_keep=-a.delta2.mean(),med_keep=-a.delta2.median(),
                mean_mfe=a.mfe_atr.mean(),mean_mae=a.mae_atr.mean())
stats=[]
def add(name,a):
    stats.append(dict(group=name,**summary(a)))
for k,t in [(15,t15),(30,t30),(60,t60)]:
    add(f'all{k}',t)
    add(f'signal{k}',t[t.signal])
    add(f'other{k}',t[~t.signal])
add('loss30_control',t30[t30.loss & ~t30.signal])
add('loss30_all',t30[t30.loss])
add('ever30',t30[t30.ever_inside])
add('reclaimed30',t30[t30.ever_inside & ~t30.inside])
for (bad,inside),group in t30.groupby(['first_bad','inside']):
    add(f'first_bad{int(bad)}_inside{int(inside)}',group)
for key in ['abnormal','mae_larger']:
    for val,t in t60.groupby(key):
        add(f'60_{key}_{int(val)}',t)
stats=pd.DataFrame(stats)
emit(stats,'comparison')
cols=['group','n','mh','tp','net_win','hold_better','hold','early','delta2','avg_bp']
print(stats[cols].round(2).to_string(index=False))
parts=[]
for key in ['cycle','side','regime','reason']:
    for val,t in primary.groupby(key):
        parts.append(dict(group=key,value=val,**summary(t)))
parts=pd.DataFrame(parts)
emit(parts,'breakdown')
print(parts[['value']+cols].round(2).to_string(index=False))
print('主測摘要',summary(primary))
# 把整點和盤中已退出者獨立列出，不將其歸入收復或未收復。
transition=checks[checks.minute.eq(60) & checks.entry.isin(primary.entry)][['entry','status','inside']].copy()
transition['at60']=np.where(transition.status!='open',transition.status,
                         np.where(transition.inside.eq(True),'failed','reclaimed'))
assert len(transition)==len(primary)
joined=primary.merge(transition[['entry','at60']],on='entry',validate='1:1')
groups=pd.DataFrame([dict(at60=k,**summary(g)) for k,g in joined.groupby('at60')])
emit(groups,'transition')
print(groups[['at60','n','tp','net_win','hold_better','delta2']].to_string(index=False))
month=pd.period_range('2023-11','2026-10',freq='M')
tbl=primary.groupby(primary.entry.dt.to_period('M')).bp.agg(['sum','count']).reindex(month,fill_value=0)
assert tbl['count'].sum()==len(primary)
rng=np.random.default_rng(100)
sims=tbl.to_numpy()[rng.integers(0,36,(10000,36))].sum(axis=1)
sims=sims[sims[:,1]>0]
lo,hi=np.quantile(sims[:,0]/sims[:,1],[.025,.975])
emit(pd.DataFrame([dict(seed=100,n=len(sims),low=lo,high=hi)]),'interval')
cycles=(primary.groupby('cycle').delta2.sum()>0).sum()
share=primary.reason.eq('TP').sum()/trades.reason.eq('TP').sum()
gates=pd.DataFrame([
    ('觸發至少30筆',len(primary),len(primary)>=30),
    ('總改善為正',primary.delta2.sum(),primary.delta2.sum()>0),
    ('平均改善為正',primary.bp.mean(),primary.bp.mean()>0),
    ('95%區間下界為正',lo,lo>0),
    ('至少兩段改善',cycles,cycles>=2),
    ('5bp改善為正',primary.delta5.sum(),primary.delta5.sum()>0),
    ('觸及原止盈不超過10%',share,share<=.10),
    ('剔除最大改善仍正',primary.delta2.sum()-primary.delta2.max(),primary.delta2.sum()>primary.delta2.max())
],columns=['rule','value','passed'])
print(gates.to_string(index=False),'CI',lo,hi)
emit(gates,'gates')
history=[]
for v,name in [(57,'baseline'),(77,'candidate')]:
    d=pd.read_csv(base/f'v{v}/{name}_trades.csv',parse_dates=['t_in','t_out'])
    d=d[(d.t_out>='2021-01-01') & (d.t_out<'2026-11-01')].copy()
    d['entry']=d.t_in+8*H
    d['exit']=d.t_out+8*H
    a=checkpoints(d,old=True)
    b=a[a.status=='open']
    r=b[b.signal.eq(True)]
    history.append(dict(version=v,n=len(d),still_open=len(b),signal=len(r),
             mean_bp=r.price_diff_bp.mean(),med_bp=r.price_diff_bp.median(),
             hold_better=(r.price_diff_bp<0).sum(),tp=r.reason.eq('TP').sum(),
             mh=r.reason.eq('MH').sum()))
history=pd.DataFrame(history)
print(history.round(2).to_string(index=False))
emit(history,'history')
print('通過',gates.passed.sum(),'/',len(gates))
