"""V102 五組獨立事件重播。參數為含 data 的原專案。"""
from pathlib import Path
import os,sys,hashlib,zipfile,xml.etree.ElementTree as ET
from functools import lru_cache
import pandas as pd
import numpy as np

project=Path(__file__).resolve().parents[2]
root=Path(sys.argv[1]).resolve() if len(sys.argv)>1 else project
base=project/'doc/research_results'
out=base/'v102'
out.mkdir(parents=True,exist_ok=True)
sys.path.insert(0,str(project))
os.environ.update(MARGIN_PER_TRADE='300',LEVERAGE='20')
import strategy as st
from entry_overlays import market_series
from viewer_lowvol_shadow import vol_state
H=pd.Timedelta(hours=1)
FULL='2021-01-01'
MAIN='2022-11-01'
REF='2023-11-01'
END='2026-11-01'
def save(data,name):
    if not isinstance(data,pd.DataFrame):
        data=pd.DataFrame(data)
    data.to_csv(out/(name+'.csv'),index=False,float_format='%.10g',encoding='utf-8-sig',lineterminator='\n')
def bars(file,step):
    b=pd.read_csv(root/'data'/file,parse_dates=['datetime'])
    assert b.datetime.diff().dropna().eq(step).all() and b.notna().all().all()
    return b
for r in pd.read_csv(base/'v98/sources.csv').itertuples():
    if r.source.startswith('data/'):
        assert hashlib.sha256((root/r.source).read_bytes()).hexdigest()==r.sha256
b=bars('ETHUSDT_1h_2020_2026.csv',H)
m=bars('ETHUSDT_15m_2020_2026.csv.gz',H/4)
a=m.set_index('datetime').resample('h').agg(dict(open='first',high='max',low='min',close='last'))
assert a.index.equals(pd.DatetimeIndex(b.datetime)) and (a.values==b[a.columns].values).all()
times=pd.DatetimeIndex(b.datetime)+H
end=times.get_loc(pd.Timestamp(END))
hi,lo,c=[b[k].values for k in ['high','low','close']]
mh,ml=m.high.values,m.low.values
day=(b.datetime.dt.year*10000+b.datetime.dt.month*100+b.datetime.dt.day).values.tolist()
mon=[v//100 for v in day]
year=times.year.to_list()
f=pd.read_csv(root/'data/ETHUSDT_funding_2020_2026.csv')
f.index=(pd.to_datetime(f.calc_time,unit='ms')+8*H).dt.round('h')
assert (f.index[1:]-f.index[:-1]==8*H).all() and f.index[-1]>=times[end-1]
mark=pd.read_csv(root/'data/ETHUSDT_mark_1h.csv')
mark.index=pd.to_datetime(mark.open_time_utc)+8*H
assert mark.index.is_unique
mk=mark.reindex(times-H)
missing=mk.c.isna().values
mk=mk[['o','h','l','c']].copy()
mk.loc[missing,:]=b.loc[missing,['open','high','low','close']].values
mp,mhigh,mlow=mk.c.values,mk.h.values,mk.l.values
rates=f.last_funding_rate.reindex(times,fill_value=0).values
fund=rates*np.r_[mk.o.values[1:],c[-1]]
cum=np.cumsum(fund)
fund_missing=(rates!=0)&np.r_[missing[1:],True]
print('行情',len(b),len(m),'標記價缺漏',missing[:end].sum())
d=st.compute_indicators(b)
gk=[d.gk_pctile.values,d.gk_pctile_s.values]
reg=[st.classify_regime(v) for v in d.sma_slope]
session=[(d.session_ok_l & ~d.regime_block_l).values,(d.session_ok_s & ~d.regime_block_s).values]
sig=[session[0]&d.breakout_long.values&(gk[0]<st.L_GK_THRESH),
     session[1]&d.breakout_short.values&(gk[1]<st.S_GK_THRESH)]
q=np.array([e.vol_rank for e in market_series(b,ct5=False,q20w30=True)],float)
qe=np.array(vol_state(hi.tolist(),lo.tolist(),c.tolist())[1],float)
assert np.allclose(q[np.isfinite(q)],qe[np.isfinite(q)])
print('Q20 完整／縮短暖機首時點',times[np.flatnonzero(np.isfinite(q))[0]],times[np.flatnonzero(np.isfinite(qe))[0]])
triggers=sorted((int(i),k) for k in range(2) for i in np.flatnonzero(sig[k][:end]))
SN=[st.L_SAFENET_PCT,st.S_SAFENET_PCT]
CD=[st.L_EXIT_CD,st.S_EXIT_CD]
CAP=[st.L_MONTHLY_ENTRY_CAP,st.S_MONTHLY_ENTRY_CAP]
ML=[st.L_MONTHLY_LOSS_CAP,st.S_MONTHLY_LOSS_CAP]
assert ML==[-112.5,-225] and st.DAILY_LOSS_LIMIT==-300
# 先為每個潛在進場建立獨立價格路徑。後續引擎只在到達出場時點才結算。
@lru_cache(None)
def path(i,k,pre,slip=0,pen=1,risk=False):
    s=1-2*k
    ep=c[i]*(1+s*slip*.0001)
    tp=ep*(1+st.get_l_tp(reg[i]) if not k else 1-st.S_TP_PCT)
    sn=ep*(1-s*SN[k])
    liq=ep*(1-s/20)/(1-s*.005)
    ext=0
    args={}
    for j in range(i+1,min(i+30,end)):
        if risk and (mlow[j]<=liq if not k else mhigh[j]>=liq):
            return j,'壓力觸線',ep,ep*(1-s/20),tp
        if pre and (hi[j]>=tp*(1+pen/1e4) if not k else lo[j]<=tp*(1-pen/1e4)):
            for u in range(4*j,4*j+4):
                if (ml[u]<=sn if not k else mh[u]>=sn):
                    break
                if (mh[u]>=tp*(1+pen/1e4) if not k else ml[u]<=tp*(1-pen/1e4)):
                    return j,'TP',ep,tp,tp
        r=(st.check_exit_short if k else st.check_exit_long)(ep,i,j,hi[j],lo[j],c[j],bool(ext),ext,
                 entry_regime=reg[i],allow_tp=not pre,**args)
        if r['exit']:
            px=r['exit_price'] if r['reason']=='SafeNet' else c[j]
            return j,r['reason'],ep,px*(1-s*slip/1e4),tp
        if r['start_extension']:
            ext=j
        if not k:
            args=dict(running_mfe=r['running_mfe'],mh_reduced=r['mh_reduced'])
    assert i+30>=end
    return end,'未平',ep,c[end-1],tp

def replay(proposals,pre,slip=0,pen=1,maker=5,risk=False):
    prev=[-999,-999]
    entries=[0,0]
    pnl=[0.,0.]
    daily=0.
    month=date=-1
    streak=0
    until=-1
    pending=[]
    done=[]
    balance=1500.
    skipped=0
    for i,k,marg in proposals:
        while pending and pending[0][0]<=i:
            tr=pending.pop(0)
            j,u=tr[:2]
            if mon[j]!=month:
                month=mon[j];entries=[0,0];pnl=[0.,0.]
            if day[j]!=date:
                date=day[j];daily=0.
            net=tr[4]
            pnl[u]+=net;daily+=net
            streak=streak+1 if net<0 else 0
            if streak>=st.CONSEC_LOSS_PAUSE:
                until=j+st.CONSEC_LOSS_COOLDOWN
            prev[u]=j
            balance+=net-tr[5]
            done.append(tr)
        if mon[i]!=month:
            month=mon[i];entries=[0,0];pnl=[0.,0.]
        if day[i]!=date:
            date=day[i];daily=0.
        if (i<until or i-prev[k]<CD[k] or entries[k]>=CAP[k] or
            daily<=st.DAILY_LOSS_LIMIT or pnl[k]<=ML[k] or any(t[1]==k for t in pending)):
            continue
        s=1-2*k
        ep=c[i]*(1+s*slip/1e4)
        ntl=marg*20
        if risk:
            ntl=np.floor(ntl/ep*1000)*.001*ep
            free=balance
            for tr in pending:
                du=1-2*tr[1]
                free-=tr[3]*(.05+.0005+du*(cum[i]-cum[tr[2]])/tr[7])
                free+=min(0,du*(mp[i]/tr[7]-1)*tr[3])
            if free<ntl*(.05+.0005) or ntl<20:
                skipped+=1
                continue
        j,reason,ep,xp,target=path(i,k,pre,slip,pen,risk is True)
        fee=ntl*(5+(maker if pre and reason=='TP' else 5))/1e4
        raw=s*(xp-ep)/ep*ntl-fee-5
        cost=s*(cum[min(j,end-1)]-cum[i])*ntl/ep
        pending.append((j,k,i,ntl,raw,cost,reason,ep,xp,target,fee,marg))
        pending.sort()
        entries[k]+=1
    return done+[tr for tr in pending if tr[0]<end],skipped,[tr for tr in pending if tr[0]>=end]

def frame(rows):
    f=pd.DataFrame(rows,columns='j k i ntl raw funding reason ep xp target fee margin'.split())
    for key in ['j','k','i']:
        f[key]=f[key].astype(int)
    f['entry']=times[f.i]
    f['exit']=times[f.j]
    f['side']=np.where(f.k==0,'L','S')
    f['gk']=[gk[t.k][t.i] for t in f.itertuples()]
    f['net']=f.raw-f.funding
    f['hours']=f.j-f.i
    f['month']=f.exit.dt.strftime('%Y-%m')
    return f

def proposed(name,start,early=False):
    begin=times.get_loc(pd.Timestamp(start))
    rank=qe if early else q
    return [(i,k,amount[i,k] if name in 'BDE' else 300) for i,k in triggers
            if i>=begin and (name in 'AB' or rank[i]>=20)]
train=frame(replay(proposed('A','2021-03-01'),False)[0])
amount=np.full((len(c),2),300.)
cuts=[]
for y in range(2021,2027):
    prior=train[train.exit<pd.Timestamp(y,1,1)]
    if min((prior.k==k).sum() for k in [0,1])<30:
        continue
    for k in range(2):
        t=prior[prior.k==k]
        x=t.gk.round(1)
        split=np.percentile(x,[100/3,200/3])
        group=np.digitize(x,split)
        wr=np.array([(t.raw.round(2)[group==g]>0).mean() for g in range(3)])
        mult=np.empty(3)
        mult[np.argsort(wr)[::-1]]=[1.5,.9,.6]
        mask=times.year==y
        amount[mask,k]=300*mult[np.digitize(gk[k][mask],split)]
        cuts.append(dict(year=y,side='LS'[k],n=len(t),last=t.exit.max(),q1=split[0],q2=split[1],
                         low=mult[0],mid=mult[1],high=mult[2],wr1=wr[0],wr2=wr[1],wr3=wr[2]))
print(pd.DataFrame(cuts).iloc[:,:9].to_string(index=False))
save(cuts,'cuts')

def reference():
    z=zipfile.ZipFile(root/'data/exports/CryptoBot_300U_TP_Backtest.xlsx')
    def xml(x):
        return ET.fromstring(z.read('xl/'+x+'.xml'))
    ss=[''.join(n.itertext()) for n in xml('sharedStrings')]
    def sheet(i):
        return [[ss[int(e.findtext('{*}v'))] if e.get('t')=='s' else (e.findtext('{*}v') or ''.join(e.itertext())) for e in list(row)] for row in xml('worksheets/sheet'+str(i)).findall('.//{*}row')]
    rows=sheet(2)
    test=[]
    for group in 'ABCD':
        ref=pd.DataFrame([r for r in rows if r[0]==group],columns='group entry exit side regime ep xp target margin reason gross fee buffer raw gk qrank'.split())
        ref['entry']=pd.to_datetime(ref.entry)
        ref['exit']=pd.to_datetime(ref.exit)
        ref['reason']=ref.reason.replace({'TP 止盈':'TP','浮盈回吐':'MFE-trail','延長超時':'MH-ext','保本':'BE'})
        print('試算表',group,len(ref),round(ref.raw.astype(float).sum(),2),ref.margin.unique())
        name={'A':'原始市價','B':'A','C':'E','D':'D'}[group]
        actual=frame(replay(proposed(name if group!='A' else 'A',REF),group in 'BD')[0])
        joined=ref.merge(actual,how='outer',on=['entry','side'],suffixes=('_old','_new'),validate='1:1')
        bad=(joined.exit_old!=joined.exit_new)|(joined.reason_old!=joined.reason_new)
        for key in ['margin','raw','ep','xp']:
            bad|=(joined[key+'_old'].astype(float)-joined[key+'_new']).abs()>.011
        print('驗證',name,len(actual),actual.raw.sum(),bad.sum())
        if bad.any():
            print(joined.loc[bad,['entry','side','margin_old','margin_new','reason_old','reason_new','raw_old','raw_new']].head(4))
        test.append(dict(name=name,ref=len(ref),replay=len(actual),mismatch=bad.sum(),raw=actual.raw.sum()))
    save(test,'reference')
    return sum(t['mismatch'] for t in test)
errors=reference()

assert not errors
names='ABCDE'
def base_run(name,start=MAIN,early=False,**kw):
    return replay(proposed(name,start,early),name!='E',**kw)
main={name:frame(base_run(name)[0]) for name in names}
def random_tests():
    rng=np.random.default_rng(102)
    sims=[]
    actual=[]
    # 相同月份、方向候選。無放回；若兩方向同一時點各一筆則按多、空排序。
    labels=times.strftime('%Y-%m').to_numpy()
    for name,t in main.items():
        pre=name!='E'
        blocks=[]
        for (month,k),part in t.groupby([t.entry.dt.strftime('%Y-%m'),'k']):
            slots=np.flatnonzero((labels==month)&session[k]&((q>=20) if name in 'CDE' else True))
            slots=slots[slots+12<end]
            assert len(slots)>=len(part)
            blocks.append((slots,int(k),part.margin.tolist()))
        actual.append(dict(name=name,n=len(t),net=t.net.sum(),ntl=t.ntl.sum(),
                           hours=(t.ntl*t.hours).sum(),bp=t.net.sum()*10000/t.ntl.sum()))
        fixed=list(zip(t.i.tolist(),t.margin.tolist()))
        for method in ['time','direction']:
            vec=[]
            for it in range(1000):
                if method=='time':
                    props=[]
                    for slots,k,margins in blocks:
                        sampled=rng.choice(slots,len(margins),replace=False).tolist()
                        props.extend((i,k,mg) for i,mg in zip(sampled,margins))
                else:
                    props=[(i,k,mg) for (i,mg),k in zip(fixed,rng.integers(0,2,len(fixed)).tolist())]
                props.sort()
                # 固定名目對照允許重疊，另行重播全部風控。
                direct=0.;dh=0
                for i,k,mg in props:
                    j,rs,ep,xp,_=path(i,k,pre,0,1,False)
                    assert j<end
                    direct+=mg*20*((1-2*k)*(xp-ep-(cum[j]-cum[i]))/ep-.001)-5
                    dh+=mg*20*(j-i)
                sim,_,op=replay(props,pre)
                assert not op
                net=sum(r[4]-r[5] for r in sim)
                vol=sum(r[3] for r in sim)
                hour=sum(r[3]*(r[0]-r[2]) for r in sim)
                vec.append([direct,dh,net,vol,hour,len(sim),net*10000/vol])
            v=np.asarray(vec)
            obs=actual[-1]
            for j,key in enumerate(['paired_net','paired_hrs','net','ntl','hours','n','bp']):
                observed=obs[{'paired_net':'net','paired_hrs':'hours'}.get(key,key)]
                sims.append(dict(name=name,method=method,metric=key,observed=observed,
                    mean=v[:,j].mean(),p05=np.quantile(v[:,j],.05),p50=np.median(v[:,j]),
                    p95=np.quantile(v[:,j],.95),pct=np.mean(v[:,j]<observed)*100,
                    tail=(1+np.sum(v[:,j]>=observed))/1001))
            print('隨機重播',name,method,sims[-1])
    save(sims,'random')
if len(sys.argv)>2 and sys.argv[2]=='random':
    random_tests()
    sys.exit()

def drawdown(v,ix):
    vals=np.r_[0.,np.asarray(v).cumsum()]
    peaks=np.maximum.accumulate(vals)
    dd=peaks-vals
    bottom=int(dd.argmax())
    top=int(vals[:bottom+1].argmax())
    recover=np.flatnonzero(vals[bottom:]>=peaks[bottom])
    stop=bottom+recover[0] if len(recover) else len(vals)-1
    return dd.max(),ix[top],ix[bottom],ix[stop] if len(recover) else None

def stats(t,start,stop=END):
    n=len(t)
    values=t.net.to_numpy(float)
    ix=[pd.Timestamp(start)]+t.exit.tolist()
    mdd,peak,trough,recovered=drawdown(values,ix)
    worst=0;streak=0;longest=0;run=0
    for v in values:
        run=run+v if v<0 else 0
        streak=streak+1 if v<0 else 0
        worst=min(worst,run);longest=max(longest,streak)
    mh=t.reason.eq('MaxHold')
    tp=t.reason.eq('TP')
    z=t.net.sum()
    monthly=t.groupby('month').net.sum()
    bad=t.month.between('2026-08','2026-10')
    return dict(n=n,win=(values>0).sum(),wr=(values>0).mean() if n else np.nan,
        net=z,raw=t.raw.sum(),fee=t.fee.sum(),funding=t.funding.sum(),
        bp=10000*z/t.ntl.sum() if n else np.nan,
        pf=values[values>0].sum()/(-values[values<0].sum()) if any(values<0) else np.nan,
        mh=mh.sum(),mh_rate=mh.mean(),mh_loss=t.loc[mh,'net'].sum(),tp=tp.sum(),
        tp_net=t.loc[tp,'net'].sum(),mdd=mdd,peak=peak,trough=trough,recover=recovered,
        recover_days=(recovered-peak).total_seconds()/86400 if recovered is not None else np.nan,
        streak=longest,worst_streak=worst,aug_oct=t.loc[bad,'net'].sum(),
        ex_aug_oct=t.loc[~bad,'net'].sum(),ex_best_month=z-monthly.max() if n else 0,
        ex_best_trade=z-t.net.max() if n else 0,ntl=t.ntl.sum(),ntl_hours=(t.ntl*t.hours).sum())

def risk_metrics(rows,op,start,stop,skips=0,details=None):
    first=times.get_loc(pd.Timestamp(start))
    last=times.get_loc(pd.Timestamp(stop))
    realized=np.zeros(last-first)
    floating=np.zeros_like(realized)
    ntouch=absent=fee_absent=closed=0
    for j,k,i,ntl,raw,fc,reason,ep,xp,target,fee,mg in rows+op:
        if i>=last:
            continue
        u=min(last,j)
        s=1-2*k
        lp=ep*(1-s*.05)/(1-s*.005)
        z=s*ntl/ep
        floating[i-first:u-first]+=z*(mp[i:u]-ep-(cum[i:u]-cum[i]))-ntl*.0005
        if j<last:
            realized[j-first]+=raw-fc
            closed+=1
        endbar=min(last-1,j)
        span=slice(i+1,endbar+1)
        hits=np.flatnonzero(mlow[span]<=lp if k==0 else mhigh[span]>=lp)
        gap=missing[span].sum()
        absent+=int(gap>0)
        fee_absent+=fund_missing[span].sum()
        if len(hits):
            ntouch+=1
        if details is not None and (gap or len(hits)):
            details.append(dict(entry=times[i],exit=times[j] if j<last else None,
                side='LS'[k],reason=reason,margin=mg,level=lp,missing_hours=gap,
                first_hit=times[i+1+hits[0]] if len(hits) else None))
    eq=np.r_[1500,1500+realized.cumsum()+floating]
    peak=np.maximum.accumulate(eq)
    draw=1-eq/peak
    trough=int(draw.argmax())
    root=int(eq[:trough+1].argmax())
    rec=np.flatnonzero(eq[trough:]>=peak[trough])
    return dict(closed=closed,skips=skips,touches=ntouch,gaps=absent,missing_funding=fee_absent,
        ending=eq[-1],closed_net=realized.sum(),minimum=eq.min(),mdd_pct=draw.max()*100,
        max_dd_u=(peak-eq).max(),trough=times[first+max(0,trough-1)],
        recovery_days=(trough+rec[0]-root)/24 if len(rec) else np.nan)
def accounting(name,start,early=False,detail=False):
    a,sk,op=base_run(name,start,early,risk=True)
    info=[]
    summary=risk_metrics(a,op,start,END,sk,info)
    if detail:
        for row in info:
            touchlog.append(dict(name=name,**row))
        assert sum(t[6]=='壓力觸線' for t in a)==summary['touches']
    return summary

def monthly_series(t,start):
    ix=pd.date_range(start,END,freq='MS',inclusive='left')
    labels=ix.strftime('%Y-%m')
    m=t.assign(mh=t.reason.eq('MaxHold'),tp=t.reason.eq('TP'),
        mh_net=t.net.where(t.reason.eq('MaxHold'),0.),win=t.net>0)
    by=m.groupby('month').agg(n=('net','size'),net=('net','sum'),win=('win','sum'),
        mh=('mh','sum'),mh_net=('mh_net','sum'),tp=('tp','sum')).reindex(labels,fill_value=0)
    by['wr']=by.win/by.n.replace(0,np.nan)
    by['rolling12']=by.net.rolling(12).sum()
    by.index.name='month'
    return by.reset_index()
annual=[];monthly=[];summ=[];accounts=[];touchlog=[];impacts=[];ledger=[]
for window,start,early in [('common',MAIN,False),('long',FULL,False),('short_warmup',FULL,True),('ref',REF,False)]:
    for name in names:
        a,sk,op=base_run(name,start,early)
        t=frame(a)
        info=[]
        stress=risk_metrics(a,op,start,END,sk,info)
        assert not op
        met=stats(t,start)
        periods=monthly_series(t,start)
        assert abs(t.net.sum()-periods.net.sum())<1e-7
        summ.append(dict(window=window,name=name,**met,worst12=periods.rolling12.min(),
              neg_months=(periods.net<0).sum(),idle=(periods.n==0).sum(),
              uncapped_touches=stress['touches'],uncapped_gaps=stress['gaps'],
              fund_missing=stress['missing_funding']))
        monthly.append(periods.assign(window=window,name=name))
        for yr in range(int(start[:4]),2027):
            seg=t[t.exit.dt.year==yr]
            annual.append(dict(window=window,name=name,year=yr,**stats(seg,max(start,str(yr)+'-01-01'))))
        acc=accounting(name,start,early,window=='common')
        accounts.append(dict(window=window,name=name,**acc))
        if window=='common':
            ledger.append(t[['entry','exit','side','margin','ep','xp','reason','fee','funding','net','target']].assign(name=name))
            for x in info:
                impacts.append(dict(name=name,**x))
save(summ,'summary');save(accounts,'account');save(annual,'annual')
save(pd.concat(monthly),'monthly');save(pd.concat(ledger),'trades')
save(touchlog,'stress_hits');save(impacts,'raw_hits')
print(pd.DataFrame(summ)[['window','name','n','wr','net','mh','mh_loss','mdd','streak','aug_oct','worst12','uncapped_touches']].round(2).to_string(index=False))
print(pd.DataFrame(accounts).head(5).to_string(index=False))
# 補充核對，保留逐倉額度、取整及觸線紀錄，僅移除觸線優先損失假設。
ordinary=[]
for name in names:
    rows,sk,op=base_run(name,MAIN,risk='ordinary')
    ordinary.append(dict(name=name,**risk_metrics(rows,op,MAIN,END,sk)))
save(ordinary,'ordinary')

# 每個月初重新啟動獨立帳戶，計入期末仍在場部位的標記損益。
restarts=[]
for start in pd.date_range(MAIN,END,inclusive='left',freq='MS'):
    stop=start+pd.DateOffset(months=12)
    if stop>pd.Timestamp(END) and start.year!=2026:
        continue
    for horizon,cut in [('12m',stop),('2026',pd.Timestamp(END))]:
        if (horizon=='2026' and start.year!=2026) or cut>pd.Timestamp(END):
            continue
        for name in names:
            until=times.get_loc(cut)
            props=[x for x in proposed(name,start) if x[0]<until]
            ledger,_,_=replay(props,name!='E')
            a,sk,op=replay(props,name!='E',risk=True)
            r=risk_metrics(a,op,start,cut,sk)
            restarts.append(dict(start=start,stop=cut,name=name,horizon=horizon,
                     signal_net=sum(t[4]-t[5] for t in ledger if t[0]<until),**r))
save(restarts,'starts')
starts=pd.DataFrame(restarts)
print('12個月啟動',starts[starts.horizon=='12m'].groupby('name').agg(
      n=('ending','size'),positive=('ending',lambda x:(x>1500).sum()),min_eq=('minimum','min'),
      worst=('ending','min'),worstdd=('mdd_pct','max')).round(2))
tests=[]
for name in names:
    for desc,kw in [('base',{}),('slip2',dict(slip=2)),('slip5',dict(slip=5)),('maker2',dict(maker=2)),
                   ('pen0',dict(pen=0)),('pen3',dict(pen=3)),('pen5',dict(pen=5))]:
        if name=='E' and desc.startswith('pen'):
            continue
        f=frame(base_run(name,**kw)[0])
        tests.append(dict(name=name,test=desc,**stats(f,MAIN)))
save(tests,'sensitivity')
print(pd.DataFrame(tests).pivot(index='test',columns='name',values='net').round(2))
# 相同進場按 E 規則持有至首次出場，和兩條獨立帳本的差額分開。
pair=[]
for t in main['D'].itertuples():
    j,reason,ep,xp,target=path(t.i,t.k,False)
    s=1-2*t.k
    value=s*(xp-ep-cum[j]+cum[t.i])*t.ntl/ep-t.fee-5
    pair.append(dict(entry=t.entry,side=t.side,limit_reason=t.reason,market_reason=reason,
              limit_exit=t.exit,market_exit=times[j],limit_net=t.net,market_net=value,
              target=target,market_price=xp,delta_D=t.net-value,
              follow_bp=s*(xp-target)/ep*10000))
p=pd.DataFrame(pair)
save(p,'tp_pairs')
split=[]
for side in ['all','L','S']:
    r=p if side=='all' else p[p.side==side]
    u=r[r.market_reason=='TP']
    split.append(dict(side=side,matched=len(r),market_tp=len(u),
        extended=(u.follow_bp>1e-8).sum(),gave_back=(u.follow_bp< -1e-8).sum(),
        exact=(abs(u.follow_bp)<=1e-8).sum(),net_loss=(u.market_net<0).sum(),
        price_loss=((u.market_price > 0)&np.where(u.side=='L',
               u.market_price<main['D'].set_index('entry').ep.reindex(u.entry).values,
               u.market_price>main['D'].set_index('entry').ep.reindex(u.entry).values)).sum(),
        extension_gain=-u.loc[u.follow_bp>1e-8,'delta_D'].sum(),
        giveback_cost=u.loc[u.follow_bp< -1e-8,'delta_D'].sum(),delta_D=r.delta_D.sum()))
save(split,'tp_summary')
print(pd.DataFrame(split).round(2).to_string(index=False))
match=main['D'].merge(main['E'],on=['entry','side'],suffixes=('_D','_E'),how='outer',indicator=True,validate='1:1')
match['gap']=match.net_D.fillna(0)-match.net_E.fillna(0)
save(match[['entry','side','_merge','net_D','net_E','gap','reason_D','reason_E']],'tp_matched')
print(match.groupby('_merge',observed=True).gap.agg(['count','sum']))
assert np.isclose(match.gap.sum(),main['D'].net.sum()-main['E'].net.sum())
if (out/'random.csv').is_file():
    rv=pd.read_csv(out/'random.csv')
    a,dv=summ[0],summ[3]
    acct=accounts[3]
    assert a['name']=='A' and dv['name']=='D' and acct['name']=='D'
    gates=[('淨額提升',dv['net']-a['net'],dv['net']>a['net']),
           ('回撤未擴大',a['mdd']-dv['mdd'],dv['mdd']<=a['mdd']),
           ('最長連敗未增加',a['streak']-dv['streak'],dv['streak']<=a['streak']),
           ('MaxHold 少虧',dv['mh_loss']-a['mh_loss'],dv['mh_loss']>a['mh_loss']),
           ('排除八至十月仍優',dv['ex_aug_oct']-a['ex_aug_oct'],dv['ex_aug_oct']>a['ex_aug_oct']),
           ('排除最佳月仍正',dv['ex_best_month'],dv['ex_best_month']>0),
           ('排除最大贏單仍正',dv['ex_best_trade'],dv['ex_best_trade']>0)]
    for z in rv[(rv.name=='D')&(rv.metric=='bp')].itertuples():
        assert abs(z.observed-dv['bp'])<1e-5
        gates.append(('優於隨機'+('時點' if z.method=='time' else '方向')+'第95百分位',z.observed-z.p95,z.observed>z.p95))
    gates.extend([('最低權益至少1000U',acct['minimum'],acct['minimum']>=1000),
                  ('回撤不超過40%',acct['mdd_pct'],acct['mdd_pct']<=40),
                  ('零觸線且資料完整',acct['touches'],acct['touches']==0 and acct['gaps']==0)])
    assert len(gates)==12
    save(pd.DataFrame(gates,columns=['rule','value','pass']),'gates')
    print('D 對 A 及資金門檻',sum(t[2] for t in gates),'/12')
