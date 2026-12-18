"""以 15 分鐘價格及原生小時成交量獨立重建 V101，核驗逐月模型與警示。"""
from pathlib import Path
import sys
import numpy as np
import pandas as pd
from scipy.optimize import root as solve
from scipy.special import expit
from scipy.stats import rankdata

project=Path(__file__).resolve().parents[2]
src=(Path(sys.argv[1]).resolve() if len(sys.argv)>1 else project)/'data'
base=project/'doc/research_results'
out=base/'v101'
cols=['distance','body','wick','compression','logvol','accel']
t=pd.read_csv(out/'predictions.csv',parse_dates=['entry']).set_index('entry')
monthly=pd.read_csv(out/'models.csv',parse_dates=['month','start','latest_result'])
q=pd.read_csv(src/'ETHUSDT_15m_2020_2026.csv.gz',parse_dates=['datetime'])
b=pd.read_csv(src/'ETHUSDT_1h_2020_2026.csv',parse_dates=['datetime'])
hour=pd.Timedelta(hours=1)
clock=pd.DatetimeIndex(b.datetime+hour)
assert (q.datetime.iloc[::4].values==b.datetime.values).all()
mat=lambda k:q[k].values.reshape(-1,4)
o,hi,lo,c=mat('open')[:,0],mat('high').max(1),mat('low').min(1),mat('close')[:,-1]
v=b.volume.values
vs=mat('volume').sum(1)
discrepancy=abs(vs-v)>1e-5
print('兩頻率成交量差異',clock[discrepancy].tolist(),'原生零量',int((v==0).sum()))
tr=np.maximum(hi,np.roll(c,1))-np.minimum(lo,np.roll(c,1))
gk=.5*np.log(hi/lo)**2-(2*np.log(2)-1)*np.log(c/o)**2
def ratio(s,n):
    return np.convolve(gk,np.ones(s)/s)[:len(gk)]/np.convolve(gk,np.ones(n)/n)[:len(gk)]
g={1:ratio(5,20),-1:ratio(10,30)}
def make(i,sign):
    # 所有陣列只能取 i 或以前；另由下方重建未來標籤。
    line=max(sign*c[i-15:i])
    atr=tr[i-13:i+1].mean()
    ran=hi[i]-lo[i]
    hwick=(hi[i]-max(o[i],c[i])) if sign==1 else (min(o[i],c[i])-lo[i])
    z=mat_close[i]
    val=[(sign*c[i]-line)/atr,abs(c[i]-o[i])/ran if ran else 0,
         hwick/ran if ran else 0,tr[i-5:i].mean()/tr[i-20:i].mean(),
         np.log(v[i]/np.median(v[i-24:i])),sign*(z[-1]+z[-3]-2*z[-2])/atr]
    return np.array(val),atr
mat_close=mat('close')
X,Y,ix=[],[],[]
affected=[]
support=[]
for i in range(clock.get_loc(monthly.start.min()),clock.get_loc(pd.Timestamp('2026-11-01'))):
    if c[i]>max(c[i-15:i]):
        d=1
    elif c[i]<min(c[i-15:i]):
        d=-1
    else:
        continue
    key=g[d][i-100:i]
    if np.sum(key[:-1]<key[-1])/99*100>=(25 if d==1 else 35):
        continue
    feat,atr=make(i,d)
    adverse=c[i]-lo[i+1] if d==1 else hi[i+1]-c[i]
    X.append(feat)
    Y.append(int(adverse>=atr))
    ix.append(i)
    if discrepancy[i-24:i+1].any():
        support.append(i)
        if abs(np.log(vs[i]/np.median(vs[i-24:i]))-feat[4])>1e-10:
            affected.append(i)
X=np.array(X)
Y=np.array(Y)
times=clock[ix]
print('量差涵蓋事件數',len(support),'量比實際有差',len(affected),clock[affected].tolist())
assert np.isfinite(X).all() and times.is_unique
pos=times.get_indexer(t.index)
assert min(pos)>=0
np.testing.assert_allclose(X[pos],t[cols].values,atol=1e-10,rtol=1e-10)
assert (Y[pos]==t.y.values).all()
errors=[]
total=0
for r in monthly.itertuples():
    train=(times>=r.month-pd.Timedelta(days=730)) & (times+hour<r.month)
    assert train.sum()==r.n and times[train].max()+hour==r.latest_result
    u=X[train]
    y=Y[train]
    assert y.sum()==r.cases
    test=(t.index.to_period('M')==r.month.to_period('M'))
    assert test.sum()==r.tested
    def transform(sample):
        a=np.clip((sample-u.mean(0))/u.std(0),-5,5)
        return np.c_[np.ones(len(sample)),a]
    z=transform(u)
    def gradient(coef):
        return z.T@(expit(z@coef)-y)+np.r_[0,10*coef[1:]]
    fit=solve(gradient,np.zeros(7),tol=1e-10)
    assert np.abs(gradient(fit.x)).max()<1e-6
    cutoff=np.percentile(expit(z@fit.x),80)
    assert abs(cutoff-r.threshold)<1e-8
    prediction=expit(transform(X[pos[test]])@fit.x)
    errors.extend(abs(prediction-t.score.values[test]))
    assert (t.alert.values[test]==(prediction>=cutoff)).all()
    total+=test.sum()
assert total==327 and len(monthly)==36 and max(errors)<1e-8
a=pd.read_csv(base/'v98/audit.csv',parse_dates=['entry']).set_index('entry')
np.testing.assert_allclose(t.net,a.net-a.funding,atol=1e-8)
# 用排名和核實 AUC，以重抽後的逐筆樣本核對月群重抽。
def rank_auc(scores,y):
    n=y.sum()
    return (rankdata(scores)[y==1].sum()-n*(n+1)/2)/(n*(len(y)-n))
def evaluate(r):
    return rank_auc(r.score.values,r.y.values),r.loc[r.alert,'y'].mean()-r.loc[~r.alert,'y'].mean()
ci=pd.read_csv(out/'interval.csv').set_index('metric').loc[['auc','rate_difference']]
np.testing.assert_allclose(evaluate(t),ci.estimate.values,atol=1e-10)
src_month=t.index.to_period('M')
sets=[np.flatnonzero(src_month==v.to_period('M')) for v in monthly.month]
draws=np.random.default_rng(101).integers(0,36,(10000,36))
a=t.alert.values
y=t.y.values
p=t.score.values
def stat(idx):
    flag=a[idx]
    label=y[idx]
    return rank_auc(p[idx],label),label[flag].mean()-label[~flag].mean()
dist=[stat(np.concatenate([sets[i] for i in batch])) for batch in draws]
np.testing.assert_allclose(np.quantile(dist,[.025,.975],axis=0),ci[['low','high']].values.T,atol=1e-9)
print('核驗通過',total,'模型月數',len(monthly),'最大分數差',max(errors))
