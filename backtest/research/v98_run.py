"""V98。以專案 Python 執行本檔，第一參數為原專案根目錄。"""
from pathlib import Path
import sys,zipfile,hashlib,xml.etree.ElementTree as X
import numpy as np
import pandas as pd
root=Path(sys.argv[1]).resolve()
sys.path.insert(0,str(root))
import strategy as st
from entry_overlays import market_series
out=Path(__file__).resolve().parents[2]/'doc/research_results/v98'
out.mkdir(exist_ok=True,parents=True)
hr=pd.Timedelta(hours=1)
paths=[]
def source(file):
    p=root/file
    paths.append([file,hashlib.sha256(p.read_bytes()).hexdigest()])
    return p
def write(d,name):
    d.to_csv(out/(name+'.csv'),index=False,encoding='utf-8-sig')
for fn in ['strategy.py','entry_overlays.py','viewer_lowvol_shadow.py']:
    source(fn)
d=pd.read_csv(source('data/ETHUSDT_1h_2020_2026.csv'),parse_dates=['datetime'])
m=pd.read_csv(source('data/ETHUSDT_15m_2020_2026.csv.gz'),parse_dates=['datetime'])
for df,step in [(d,hr),(m,hr/4)]:
    assert df.datetime.diff().iloc[1:].eq(step).all() and not df.isna().any().any()
    print(len(df),df.datetime.min(),df.datetime.max())
a=m.set_index('datetime').resample('h').agg(dict(open='first',high='max',low='min',close='last'))
assert a.index.equals(pd.DatetimeIndex(d.datetime))
assert (a.values==d[a.columns].values).all()
f=pd.read_csv(source('data/ETHUSDT_funding_2020_2026.csv'))
f['time']=pd.to_datetime(f.calc_time,unit='ms')+8*hr
assert (f.time-f.time.dt.round('h')).abs().max()<pd.Timedelta(seconds=5)
f['time']=f.time.dt.round('h')
print('費率',len(f),f.time.diff().value_counts())
f=f.set_index('time').last_funding_rate
mark=pd.read_csv(source('data/ETHUSDT_mark_1h.csv'))
mark.index=pd.to_datetime(mark.open_time_utc)+8*hr
assert f.index.is_unique and mark.index.is_unique
z=zipfile.ZipFile(source('data/exports/CryptoBot_300U_TP_Backtest.xlsx'))
def xml(x):
    return X.fromstring(z.read('xl/'+x+'.xml'))
s=[''.join(n.itertext()) for n in xml('sharedStrings')]
def sheet(i):
    return [[s[int(c.findtext('{*}v'))] if c.get('t')=='s' else (c.findtext('{*}v') or ''.join(c.itertext())) for c in list(r)] for r in xml('worksheets/sheet'+str(i)).findall('.//{*}row')]
x=pd.DataFrame([r for r in sheet(2) if r[0]=='D'],columns='group entry exit side regime ep xp target margin reason gross fee buffer net gk qrank'.split())
for col in ['ep','xp','target','margin','gross','fee','buffer','net','gk','qrank']:
    x[col]=x[col].astype(float)
for col in ['entry','exit']:
    x[col]=pd.to_datetime(x[col])
x['ntl']=x.margin*20
x['reason']=x.reason.replace({'TP 止盈':'TP','浮盈回吐':'MFE-trail','延長超時':'MH-ext','保本':'BE'})
cuts={(int(r[0]),r[1]):np.array(r[4:9],float) for r in sheet(3)[2:10]}
assert len(x)==327 and x.entry.is_unique
assert np.allclose(x.fee,x.ntl*.001) and (x.buffer==5).all()
print(x.reason.value_counts(),x.net.sum(),x.margin.value_counts())
d=st.compute_indicators(d)
q=np.array([r.vol_rank for r in market_series(d,ct5=False,q20w30=True)],float)
time=pd.DatetimeIndex(d.datetime+hr)
hi,lo,c=[d[k].values for k in ['high','low','close']]
mh,ml=m.high.values,m.low.values
def align(t):
    idx=time.get_indexer(t.entry)
    assert (idx>=0).all() and np.allclose(c[idx],t.ep,rtol=0,atol=1e-6)
    assert np.where(t.side=='L',d.breakout_long.values[idx],d.breakout_short.values[idx]).all()
    return idx
ix=align(x)
gks=np.where(x.side=='L',d.gk_pctile.values[ix],d.gk_pctile_s.values[ix])
print('GK/Q 最大誤差',abs(gks-x.gk).max(),abs(q[ix]-x.qrank).max())
def replay(i,t):
    ep=t.ep
    L=t.side=='L'
    tp=ep*(1+st.get_l_tp(t.regime) if L else 1-st.S_TP_PCT)
    sn=ep*(1-st.L_SAFENET_PCT if L else 1+st.S_SAFENET_PCT)
    ext=0
    args={}
    for j in range(i+1,i+36):
        touched=hi[j]>=tp*1.0001 if L else lo[j]<=tp*.9999
        if touched:
            for k in range(4*j,4*j+4):
                if (ml[k]<=sn if L else mh[k]>=sn):
                    break
                if (mh[k]>=tp*1.0001 if L else ml[k]<=tp*.9999):
                    return time[j],'TP',tp
        r=(st.check_exit_long if L else st.check_exit_short)(ep,i,j,hi[j],lo[j],c[j],bool(ext),ext,entry_regime=t.regime,allow_tp=False,**args)
        if r['exit']:
            return time[j],r['reason'],r['exit_price'] if r['reason']=='SafeNet' else c[j]
        if r['start_extension']:
            ext=j
        if L:
            args={k:r[k] for k in ['running_mfe','mh_reduced']}
    raise ValueError(i)
audit=[]
for i,t,g in zip(ix,x.itertuples(),gks):
    tm,reason,px=replay(i,t)
    b=cuts[t.entry.year,t.side]
    margin=300*b[2+np.searchsorted(b[:2],g,side='right')]
    gross=(1 if t.side=='L' else -1)*(px/t.ep-1)*t.ntl
    funds=f[(f.index>t.entry)&(f.index<=tm)]
    cost=(1 if t.side=='L' else -1)*t.ntl/t.ep*(funds*mark.o.loc[funds.index]).sum()
    audit.append([t.entry,i,g,q[i],margin,st.classify_regime(d.sma_slope.iloc[i]),tm,reason,px,gross-t.fee-5,cost])
au=pd.DataFrame(audit,columns='entry index gk qrank margin regime exit reason xp net funding'.split())
for key in ['margin','regime','exit','reason','xp','net']:
    bad=(au[key]!=x[key]) if key in ['regime','exit','reason'] else (abs(au[key]-x[key])>.011)
    print(key,bad.sum(),list(zip(x[key][bad],au[key][bad]))[:4])
write(au,'audit')



assert (au[['margin','regime','exit','reason']]==x[['margin','regime','exit','reason']]).all().all()
assert abs(au.xp-x.xp).max()<.011 and abs(au.net-x.net).max()<.011
assert abs(gks-x.gk).max()<=.05 and abs(q[ix]-x.qrank).max()<.000051 and q[ix].min()>=20
assert f.index.to_series().diff().dropna().eq(8*hr).all()
x['gk']=gks
x['qrank']=q[ix]
x['funding']=au.funding
end=time.searchsorted(pd.Timestamp('2026-11-01'),side='right')
def calc(side,h,filtered,n):
    L=side=='L'
    sign=1 if L else -1
    level=d['breakout_15bar_'+('max' if L else 'min')].to_numpy()[:n]
    ok=sign*(c[:n]-level)>0
    if filtered:
        ok&=(d.gk_pctile.values[:n]<25 if L else d.gk_pctile_s.values[:n]<35)
    ids=[]
    for i in np.flatnonzero(ok):
        if not ids or i-ids[-1]>6:
            ids.append(i)
    j=np.array(ids)
    j=j[j+h<n]
    future=j[:,None]+np.arange(1,h+1)
    r=sign*(c[j+h]/c[j]-1)*10000
    events=pd.DataFrame(dict(side=side,at=time[j],available=time[j]+hr*(h+1),bp=r,positive=r>0,
        reentry=(sign*(c[future]-level[j,None])<=0).any(axis=1),
        mfe=np.maximum(0,(sign*((hi if L else lo)[future]/c[j,None]-1)).max(axis=1))*10000,
        mae=np.minimum(0,(sign*((lo if L else hi)[future]/c[j,None]-1)).min(axis=1))*10000))
    v=np.full(n,np.nan)
    k=j+h+1
    v[k[k<n]]=pd.Series(r).rolling(20).mean().values[k<n]
    avg=pd.Series(v).ffill()
    rank=(avg.rolling(8761).rank(method='average')-1)/8760
    events['prior_rank']=rank.values[j]
    return rank.to_numpy(),events
scores={}
for variant,h,filtered in [('6h',6,False),('3h',3,False),('10h',10,False),('GK6h',6,True)]:
    scores[variant]={}
    for side in ['L','S']:
        rank,e=calc(side,h,filtered,end)
        scores[variant][side]=rank
        if variant=='6h':
            for stop in [13333,25303,38579,48933,end-11]:
                other,_=calc(side,h,filtered,stop)
                np.testing.assert_allclose(rank[:stop],other,rtol=0,atol=0,equal_nan=True)
            # 獨立按成交時間搜尋可用事件，核實全部進場的排名與延遲
            for i in ix[x.side==side]:
                p=np.arange(i-8760,i+1)
                b=e.available.searchsorted(time[p],side='right')
                assert b.min()>=20
                avg=np.lib.stride_tricks.sliding_window_view(e.bp.values,20).mean(axis=1)[b-20]
                pr=((avg[:-1]<avg[-1]).sum()+.5*(avg[:-1]==avg[-1]).sum())/8760
                assert abs(pr-rank[i])<1e-10
            write(e,'events_'+side)
            print(side,len(e),time[np.flatnonzero(np.isfinite(rank))[0]])
def tag(t,variant):
    idx=align(t)
    t=t.copy()
    t['rank98']=np.where(t.side=='L',scores[variant]['L'][idx],scores[variant]['S'][idx])
    t['band']=pd.cut(t.rank98,[-1,.2,.5,2],labels=['red','yellow','green'],right=False).astype('str')
    t['red']=t.rank98<.2
    t['quintile']=np.floor(t.rank98*5).clip(upper=4)+1
    t['mh']=t.reason.isin(['MaxHold','MH'])
    t['tp']=t.reason=='TP'
    t['bp']=t.net/t.ntl*10000
    t['win']=t.net>0
    t['mh_net']=t.net.where(t.mh,0)
    t['tp_net']=t.net.where(t.tp,0)
    return t
def stats(t,keys):
    return t.groupby(keys,observed=True).agg(n=('net','size'),mh=('mh','sum'),mh_rate=('mh','mean'),mh_net=('mh_net','sum'),tp=('tp','sum'),tp_net=('tp_net','sum'),wr=('win','mean'),net=('net','sum'),mean_u=('net','mean'),mean_bp=('bp','mean')).reset_index()
main=tag(x,'6h')
assert main.rank98.notna().all()
main['cycle']=(main.entry.dt.year-2023-(main.entry.dt.month<11).astype(int))+1
assert main.cycle.between(1,3).all()
main['year']=main.entry.dt.year
main['net_funded']=main.net-main.funding
main['bp_funded']=main.net_funded/main.ntl*10000
write(main,'trades')
for key in [['red'],['band'],['quintile'],['cycle','red'],['year','red'],['side','red'],['reason','red'],['margin','red']]:
    tab=stats(main,key)
    write(tab,'_'.join(key))
    if key[0] in ('band','cycle','red','side','quintile'):
        print(tab.round(4).to_string(index=False))
compare=[]
for v in scores:
    t=tag(x,v)
    compare.append(stats(t.dropna(subset=['rank98']),['red']).assign(variant=v))
for v,file in [(57,'baseline'),(77,'candidate')]:
    u=pd.read_csv(source(f'doc/research_results/v{v}/{file}_trades.csv'),parse_dates=['t_in','t_out'])
    u=u[(u.t_out>='2021-01-01')&(u.t_out<'2026-11-01')].copy()
    u['entry']=u.t_in+8*hr
    if v==57:
        u['ntl']=4000.
    t=tag(u,'6h')
    print(v,len(u),'暖機不評分',t.rank98.isna().sum())
    t['year']=t.entry.dt.year
    write(stats(t.dropna(subset=['rank98']),['year','red']),f'v{v}_year')
    compare.append(stats(t.dropna(subset=['rank98']),['red']).assign(variant=f'v{v}'))
cmp=pd.concat(compare)
print(cmp.round(4).to_string(index=False))
write(cmp,'sensitivity')
write(pd.DataFrame(paths,columns=['source','sha256']),'sources')

def difference(t):
    z=t.groupby('red')[['mh','bp','bp_funded','win']].mean().astype(float)
    return z.loc[True]-z.loc[False]
diff=difference(main)
by_cycle=pd.DataFrame([difference(part) for _,part in main.groupby('cycle')])
ok_years=int(((by_cycle.mh>0)&(by_cycle.bp<0)).sum())
X=pd.get_dummies(main[['red','side','regime','gk','qrank','margin']].astype({'margin':'str'}),drop_first=True,dtype=float)
X.insert(0,'intercept',1.)
coef=np.linalg.lstsq(X.to_numpy(float),main[diff.index].to_numpy(float),rcond=None)[0][X.columns.get_loc('red')]
# 36 個月份含無進場月，以月份為單位共同重抽紅與非紅
months=pd.period_range('2023-11','2026-10',freq='M')
rng=np.random.default_rng(98)
idx=rng.integers(0,36,(10000,36))
def boot(red):
    t=main[main.red==red].copy()
    t['n']=1
    totals=t.groupby(t.entry.dt.to_period('M'))[list(diff.index)+['n']].sum().reindex(months,fill_value=0).to_numpy(float)
    values=totals[idx].sum(axis=1)
    assert values[:,-1].min()>0
    return values[:,:-1]/values[:,[-1]]
low,high=np.quantile(boot(True)-boot(False),[.025,.975],axis=0)
result=pd.DataFrame(dict(metric=diff.index,delta=diff.values,low95=low,high95=high,adjusted=coef))
print(result.to_string(index=False))
write(result,'uncertainty')
funded=main.groupby('red').agg(funding=('funding','sum'),net_funded=('net_funded','sum'),bp_funded=('bp_funded','mean'),average_mh=('mh_net','sum'),n_mh=('mh','sum')).reset_index()
funded['average_mh']/=funded.n_mh
print(funded.to_string(index=False))
write(funded,'funding')
share=main.loc[main.red,'tp'].sum()/main.tp.sum()
gates=pd.DataFrame([
    ['紅燈至少 30 筆',main.red.sum(),main.red.sum()>=30],
    ['MaxHold 比例差為正',diff.mh,diff.mh>0],
    ['平均淨報酬差為負（bp）',diff.bp,diff.bp<0],
    ['兩項同時成立至少兩段',ok_years,ok_years>=2],
    ['控制後 MaxHold 比例差為正',coef[0],coef[0]>0],
    ['控制後淨報酬差為負（bp）',coef[1],coef[1]<0],
    ['紅燈 TP 占比不超過 15%',share,share<=.15]],columns=['rule','value','passed'])
print(gates)
write(gates,'gates')
print('B',gates.passed.all())
ev=pd.concat([pd.read_csv(out/('events_'+s+'.csv'),parse_dates=['at']) for s in 'LS'])
ev=ev.loc[(ev['at']>='2023-11-01') & (ev['at']<'2026-11-01')].copy()
ev['red']=ev.prior_rank<.2
tab=ev.groupby(['side','red']).agg(n=('bp','size'),success=('positive','mean'),mean_bp=('bp','mean'),false_break=('reentry','mean'),mfe_bp=('mfe','mean'),mae_bp=('mae','mean')).reset_index()
print(tab.to_string(index=False))
write(tab,'event_summary')
print('紅燈 MH 虧損占比',main.loc[main.red,'mh_net'].sum()/main.mh_net.sum())
print('全部勝率',main.win.mean())
