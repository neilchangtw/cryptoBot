from pathlib import Path
import pandas as pd
import sys
import numpy as np
src=Path(sys.argv[1])/'data'
p=Path(__file__).resolve().parents[2]/'doc/research_results'
t=pd.read_csv(p/'v98/trades.csv',parse_dates=['entry','exit']).set_index('entry')
k=pd.read_csv(src/'ETHUSDT_1h_2020_2026.csv',parse_dates=['datetime']).set_index('datetime')
t['xp']=pd.read_csv(p/'v98/audit.csv',parse_dates=['entry']).set_index('entry').xp
h=pd.Timedelta('1h')
k.index+=h
f=pd.read_csv(src/'ETHUSDT_funding_2020_2026.csv')
f.index=pd.to_datetime(f.calc_time,unit='ms').dt.round('h')+8*h
m=pd.read_csv(src/'ETHUSDT_mark_1h.csv')
m.index=pd.to_datetime(m.open_time_utc)+8*h
z=pd.read_csv(p/'v99/checks.csv',parse_dates=['entry','at']).set_index(['entry','h'])
seen=0
for dt,r in t.iterrows():
 d=1 if r.side=='L' else -1
 for end in [3,4,5]:
    a=dt+end*h
    if a>=r.exit:
        assert (dt,end) not in z.index
        continue
    q=z.loc[(dt,end)]
    prices=k.loc[dt:a]
    loss=d*(prices.close.iloc[-1]-r.ep)
    eff=loss/prices.close.diff().abs().sum()
    seq=(prices[['high','low']].iloc[1:]-r.ep)*d
    weak=seq.max().max() < -seq.min().min()
    line=(d*k.close.loc[dt-15*h:dt-h]).max()
    flag=eff<=-.25 and weak and d*prices.close.iloc[-1]<=line and loss<0
    assert q.trigger==flag and q['at']==a
    cost=0.
    for tm,rate in f.last_funding_rate.loc[a+h:r.exit].items():
        cost+=d*rate*m.o.loc[tm]*r.ntl/r.ep
    expected=(d*(q.current-r.xp)/r.ep-.0002)*r.ntl+cost
    assert abs(expected-q.delta2)<1e-8 and abs(q.delta2+q.remaining)<1e-8
    seen+=1
assert seen==len(z)
print('驗算筆數',seen)
