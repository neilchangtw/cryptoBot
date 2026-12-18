"""V100 獨立驗算。只以 15 分鐘資料還原小時極值與 ATR，分開驗算剩餘價值。"""
from pathlib import Path
import pandas as pd
import numpy as np
import sys

project=Path(__file__).resolve().parents[2]
root=Path(sys.argv[1]) if len(sys.argv)>1 else project
src=root/'data'
p=project/'doc/research_results'
results=p/'v100'
t=pd.read_csv(p/'v98/trades.csv',parse_dates=['entry','exit']).set_index('entry')
a=pd.read_csv(p/'v98/audit.csv',parse_dates=['entry']).set_index('entry')
q=pd.read_csv(src/'ETHUSDT_15m_2020_2026.csv.gz',parse_dates=['datetime']).set_index('datetime')
step=pd.Timedelta(minutes=15)
q.index+=step
op,high,low,close=[q[k].to_numpy() for k in ('open','high','low','close')]
f=pd.read_csv(src/'ETHUSDT_funding_2020_2026.csv')
h=step*4
f.index=pd.to_datetime(f.calc_time,unit='ms').dt.round('h')+8*h
m=pd.read_csv(src/'ETHUSDT_mark_1h.csv')
m.index=pd.to_datetime(m.open_time_utc)+8*h
z=pd.read_csv(results/'checks.csv',parse_dates=['entry','at']).set_index(['entry','minute'])
assert z.index.is_unique and len(z)==len(t)*3
actual=[]
excluded=0
n=0
def equal(x,y):
    assert abs(x-y)<1e-7,(x,y)
for dt,r in t.iterrows():
    d=1 if r.side=='L' else -1
    i=q.index.get_loc(dt)
    ep=close[i]
    equal(ep,r.ep)
    line=max(d*close[i-60:i:4])
    assert d*ep>line
    tr=[]
    for last in range(i-52,i+1,4):
        tr.append(max(close[last-4],max(high[last-3:last+1]))-
                  min(close[last-4],min(low[last-3:last+1])))
    scale=sum(tr)/14
    # 以觸價門檻直接檢查首小時，不使用小時記帳時點決定盤中可用性。
    limit=ep*(1.04 if r.regime=='DOWN' else 1.035)*1.0001 if d==1 else ep*.98*.9999
    hard=ep*(.965 if d==1 else 1.04)
    done=None
    for j in range(1,5):
        idx=i+j
        if done is None:
            if (low[idx]<=hard if d==1 else high[idx]>=hard):
                done='SafeNet'
            elif (high[idx]>=limit if d==1 else low[idx]<=limit):
                done='TP'
        if j==3:
            continue
        if j==4 and done is None and r.exit==dt+h:
            assert r.reason=='MFE-trail'
            done=r.reason
        check=z.loc[(dt,15*j)]
        assert check['at']==q.index[idx]
        if done is not None:
            assert check.status==done and pd.isna(check.signal)
            excluded+=1
            continue
        assert check.status=='open'
        weak=d*(close[i+1]-ep)<0
        if j>=2:
            weak=weak and d*close[i+2]<=line
        if j==4:
            weak=weak and d*close[i+4]<=line
        assert weak==check.signal
        equal(check.level,d*line)
        equal(check.atr,scale)
        moves=np.r_[0,high[i+1:idx+1]-ep,low[i+1:idx+1]-ep]*d
        equal(check.mfe_atr,moves.max()/scale)
        equal(check.mae_atr,-moves.min()/scale)
        assert check.abnormal==(-moves.min()>=scale)
        assert check.mae_larger==(-moves.min()>moves.max())
        cash=0.
        for tm,rate in f.last_funding_rate.loc[check['at']+step:r.exit].items():
            cash+=d*rate*m.o.loc[tm]*r.ntl/ep
        change=d*(op[idx+1]-a.at[dt,'xp'])*r.ntl/ep+cash
        for bps in [0,2,5]:
            equal(change-r.ntl*bps/10000,check['delta'+str(bps)])
        equal(check.early2-check.hold,check.delta2)
        equal(check.delta2/r.ntl*1e4,check.bp)
        if weak and j==2:
            actual.append((dt,change-r.ntl*.0002))
        n+=1
s=pd.read_csv(results/'triggered.csv',parse_dates=['entry'])
assert s.entry.tolist()==[v[0] for v in actual]
equal(s.delta2.sum(),sum(v[1] for v in actual))
assert n+excluded==len(z)
print('驗算通過，總檢查點',len(z),'已出場',excluded,'可決策',n,'主測筆數',len(actual),'差額',round(s.delta2.sum(),2))
