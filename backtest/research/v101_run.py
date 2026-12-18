"""V101：僅依進場已知的六項特徵，每月重新估計首小時市場逆行風險。"""
from pathlib import Path
import sys
import hashlib
import numpy as np
import pandas as pd

project=Path(__file__).resolve().parents[2]
root=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else project
sys.path.insert(0,str(project))
import strategy as st
base=project/'doc/research_results'
out=base/'v101'
out.mkdir(exist_ok=True,parents=True)
H=pd.Timedelta(hours=1)
Q=H/4
features=['distance','body','wick','compression','logvol','accel']
months=pd.date_range('2023-11-01','2026-10-01',freq='MS')
def emit(df,name):
    df.to_csv(out/(name+'.csv'),index=False,encoding='utf-8-sig',
              float_format='%.14g',lineterminator='\n')

for s in pd.read_csv(base/'v98/sources.csv').itertuples():
    if s.source.startswith('data/ETHUSDT_'):
        assert hashlib.sha256((root/s.source).read_bytes()).hexdigest()==s.sha256
def bars(name,step):
    z=pd.read_csv(root/'data'/name,parse_dates=['datetime'])
    assert z.datetime.diff().dropna().eq(step).all() and z.notna().all().all()
    return z
b=bars('ETHUSDT_1h_2020_2026.csv',H)
m=bars('ETHUSDT_15m_2020_2026.csv.gz',Q).set_index('datetime')
ag=m.resample('h').agg(dict(open='first',high='max',low='min',close='last'))
assert ag.index.equals(pd.DatetimeIndex(b.datetime)) and (ag.values==b[ag.columns].values).all()
assert st.BRK_LOOK==15 and st.L_GK_THRESH==25 and st.S_GK_THRESH==35
ind=st.compute_indicators(b)
b.index=pd.DatetimeIndex(b.datetime+H)
eligible=((ind.breakout_long & (ind.gk_pctile<25))|
          (ind.breakout_short & (ind.gk_pctile_s<35))).values
assert len(m)==4*len(b)
# 僅使用訊號小時最後三根 15 分鐘收盤，與該時點之前的歷史。
def build(hist,sub):
    p=hist.close.shift()
    tr=np.maximum(hist.high,p)-np.minimum(hist.low,p)
    atr=tr.rolling(14).mean()
    top=p.rolling(15).max()
    bottom=p.rolling(15).min()
    d=np.select([hist.close>top,hist.close<bottom],[1.,-1.],default=np.nan)
    edge=np.where(d==1,top,bottom)
    span=hist.high-hist.low
    wick=np.where(d==1,hist.high-np.maximum(hist.open,hist.close),
                         np.minimum(hist.open,hist.close)-hist.low)
    small=sub.close.values.reshape((-1,4))
    result=pd.DataFrame(index=hist.index)
    result['sign']=d
    result['ep']=hist.close
    result['atr']=atr
    result['distance']=d*(hist.close-edge)/atr
    result['body']=(hist.close-hist.open).abs()/span.replace(0,np.nan)
    result['wick']=wick/span.replace(0,np.nan)
    result.loc[span==0,['body','wick']]=0.
    result['compression']=tr.shift().rolling(5).mean()/tr.shift().rolling(20).mean()
    result['logvol']=np.log(hist.volume.replace(0,np.nan)/hist.volume.shift().rolling(24).median().replace(0,np.nan))
    result['accel']=d*((small[:,3]-small[:,2])-(small[:,2]-small[:,1]))/atr
    return result
events=build(b,m)
for end in ['2023-11-01','2024-05-13','2025-11-01','2026-03-29','2026-10-31']:
    n=b.index.searchsorted(pd.Timestamp(end),side='right')
    check=build(b.iloc[:n],m.iloc[:4*n])
    np.testing.assert_allclose(check.values,events.iloc[:n].values,atol=0,rtol=0,equal_nan=True)
# 標籤另算。用於訓練的每個結果必須已在月初前確定。
events['mae']=np.where(events.sign==1,b.close-b.low.shift(-1),b.high.shift(-1)-b.close).clip(min=0)
events['y']=(events.mae>=events.atr).astype(int)
events['available']=events.index+H
events['eligible']=eligible
universe=events[events.eligible & events.mae.notna()].copy()
assert np.isfinite(universe[features].values).all()
trades=pd.read_csv(base/'v98/trades.csv',parse_dates=['entry','exit']).set_index('entry')
audit=pd.read_csv(base/'v98/audit.csv',parse_dates=['entry','exit']).set_index('entry')
assert len(trades)==327 and trades.index.is_unique and trades.index.equals(audit.index)
assert (trades.exit==audit.exit).all() and (trades.reason==audit.reason).all()
assert (trades.net-audit.net).abs().max()<.011
x=events.loc[trades.index].copy()
assert (x.ep==trades.ep).all() and (x.sign==np.where(trades.side=='L',1,-1)).all()
assert np.isfinite(x[features].values).all()
print('行情與交易',len(b),len(m),len(trades),'符合訓練條件',x.eligible.sum())
def design(v,mu,sd):
    return np.column_stack([np.ones(len(v)),np.clip((v-mu)/sd,-5,5)])
def predict(z,w):
    return 1/(1+np.exp(-z@w))
def fit(z,y):
    w=np.zeros(z.shape[1])
    pen=np.diag([0.]+[10.]*6)
    for _ in range(80):
        p=predict(z,w)
        grad=z.T@(p-y)+pen@w
        hess=(z.T*(p*(1-p)))@z+pen
        if np.max(np.abs(grad))<1e-8:
            return w
        w-=np.linalg.solve(hess,grad)
    raise RuntimeError('模型未收斂')
models=[]
for month in months:
    start=month-pd.Timedelta(days=730)
    a=universe[(universe.index>=start)&(universe.available<month)]
    idx=x.index[(x.index>=month)&(x.index<month+pd.offsets.MonthBegin())]
    assert a.available.max()<month and a.index.intersection(idx).empty
    if len(a)<200 or a.y.value_counts().reindex([0,1],fill_value=0).min()<20:
        raise ValueError('未滿預登記訓練門檻，不得通過')
    raw=a[features].values
    mu=raw.mean(axis=0)
    sd=raw.std(axis=0)
    assert (sd>0).all()
    z=design(raw,mu,sd)
    w=fit(z,a.y.values)
    cutoff=np.quantile(predict(z,w),.80)
    score=predict(design(x.loc[idx,features].values,mu,sd),w)
    x.loc[idx,'score']=score
    x.loc[idx,'threshold']=cutoff
    x.loc[idx,'p0']=a.y.mean()
    item=dict(month=month,start=start,latest_result=a.available.max(),n=len(a),
              cases=a.y.sum(),p0=a.y.mean(),threshold=cutoff,intercept=w[0],tested=len(idx))
    for name,values in [('mu',mu),('sd',sd),('beta',w[1:])]:
        item.update({name+'_'+f:v for f,v in zip(features,values)})
    models.append(item)
emit(pd.DataFrame(models),'models')
assert x.score.notna().all()
x['alert']=x.score>=x.threshold
x['side']=trades.side
x['regime']=trades.regime
x['cycle']=trades.cycle
x['reason']=trades.reason
x['margin']=trades.margin
x['net']=audit.net-audit.funding
x['bp']=x.net/trades.ntl*10000
x['mh']=x.reason.eq('MaxHold')
x['tp']=x.reason.eq('TP')
x['win']=x.net>0
old=pd.read_csv(base/'v100/checks.csv',parse_dates=['entry'])
old=old[old.minute.eq(60)].set_index('entry').loc[x.index]
x['survived']=old.status.eq('open')
assert x.survived.sum()==300
assert (x.loc[x.survived,'y'].values==old.loc[x.survived,'abnormal'].astype(int).values).all()
assert x.loc[x.survived,'y'].sum()==32
emit(x.reset_index(),'predictions')
print(pd.crosstab([x.survived,x.alert],x.y))

def auc(y,score):
    pos=score[y==1]
    neg=score[y==0]
    if not len(pos) or not len(neg):
        return np.nan
    return ((pos[:,None]>neg).mean()+0.5*(pos[:,None]==neg).mean())
def summary(g):
    return dict(n=len(g),alerts=g.alert.sum(),events=g.y.sum(),rate=g.y.mean(),
                caught=(g.alert*g.y).sum(),auc=auc(g.y.values,g.score.values),
                brier=((g.score-g.y)**2).mean(),baseline=((g.p0-g.y)**2).mean(),
                mh=g.mh.sum(),mh_rate=g.mh.mean(),tp=g.tp.sum(),wins=g.win.sum(),
                win_rate=g.win.mean(),net=g.net.sum(),mean_bp=g.bp.mean(),mean_u=g.net.mean())
def bylabel(name,a):
    return [dict(group=name,category=label,**summary(g)) for label,g in
            [('all',a),('alert',a[a.alert]),('normal',a[~a.alert])]]
report=bylabel('all',x)
passed_periods=0
for key in ['cycle','side','regime','survived','reason']:
    for label,g in x.groupby(key):
        rows=bylabel(f'{key}_{label}',g)
        report.extend(rows)
        if key=='cycle' and rows[0]['auc']>.5 and rows[1]['rate']>rows[2]['rate']:
            passed_periods+=1
report=pd.DataFrame(report)
emit(report,'groups')
print(report.iloc[:18][['group','category','n','events','rate','auc','mh','tp','wins','net','mean_bp']].round(4).to_string(index=False))
solo=pd.DataFrame([dict(feature=k,raw_auc=auc(x.y.values,x[k].values)) for k in features])
emit(solo,'features')
print(solo.to_string(index=False))
# 重抽整個進場月。每對月份的正負樣本比較預先彙總，平手計半。
codes=months.get_indexer(x.index.to_period('M').to_timestamp())
assert min(codes)>=0
month_mask=np.eye(len(months),dtype=float)[codes]
pos=x.y.values==1
neg=~pos
diff=x.score.values[pos,None]-x.score.values[neg]
pair=month_mask[pos].T@((diff>0)+.5*(diff==0))@month_mask[neg]
def counts(mask):
    return month_mask[mask].sum(axis=0)
def evaluate(weights):
    numer=((weights@pair)*weights).sum(axis=1)
    denom=(weights@counts(pos))*(weights@counts(neg))
    a=x.alert.values
    with np.errstate(divide='ignore',invalid='ignore'):
        delta=(weights@counts(a&pos))/(weights@counts(a))-(weights@counts(~a&pos))/(weights@counts(~a))
        return numer/denom,delta
s=summary(x)
alarm=x[x.alert]
other=x[~x.alert]
A=s['auc']
D=alarm.y.mean()-other.y.mean()
assert np.allclose([A,D],np.array(evaluate(np.ones((1,36)))).ravel())
rng=np.random.default_rng(101)
idx=rng.integers(0,36,(10000,36))
w=np.array([np.bincount(j,minlength=36) for j in idx],dtype=float)
sa,sd=evaluate(w)
bounds=[]
for key,value,draws in [('auc',A,sa),('rate_difference',D,sd)]:
    valid=draws[np.isfinite(draws)]
    low,high=np.quantile(valid,[.025,.975])
    bounds.append(dict(metric=key,estimate=value,low=low,high=high,valid=len(valid),seed=101))
emit(pd.DataFrame(bounds),'interval')
ratio=alarm.y.mean()/other.y.mean()
tp_share=alarm.tp.sum()/x.tp.sum()
gates=pd.DataFrame([
 ('完整評分且警示至少30筆',len(alarm),x.score.count()==327 and len(alarm)>=30),
 ('AUC至少0.60',A,A>=.60),
 ('AUC下界大於0.50',bounds[0]['low'],bounds[0]['low']>.5),
 ('Brier小於基準，列基準減模型',s['baseline']-s['brier'],s['brier']<s['baseline']),
 ('異常率比至少1.5且差值下界為正',ratio,ratio>=1.5 and bounds[1]['low']>0),
 ('至少兩段同時符合',passed_periods,passed_periods>=2),
 ('警示總額與每筆平均bp皆負',alarm.net.sum(),alarm.net.sum()<0 and alarm.bp.mean()<0),
 ('涉及止盈至多15%',tp_share,tp_share<=.15)
],columns=['rule','value','passed'])
emit(gates,'gates')
print(pd.DataFrame(bounds).round(6).to_string(index=False))
print('Brier',s['brier'],s['baseline'])
print(gates.to_string(index=False))
print('通過',gates.passed.sum(),'/ 8；訓練事件範圍',min(r['n'] for r in models),max(r['n'] for r in models))
