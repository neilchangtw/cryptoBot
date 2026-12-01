"""V89：日線多尺度時間序列動能（TSMOM）＋波動目標化只做多腿＋Q20W30 固定風險現行腿。
事前登記：doc/research_results/v89/v89_plan.md（commit 76e4525）。
用法：.venv\\Scripts\\python.exe backtest/research/v89_run.py
"""
import os
import sys
import json
import warnings
import numpy as np
import pandas as pd

warnings.filterwarnings('ignore')
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import v53_common as C
import v57b_lowvol as V
import v69a as A
import v69_baseline as S69
import v70_account as E
import v70_recon as RC
import v70_run as RN
import v71_part1 as P1
import v71_run as R71

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v89')
os.makedirs(OUT, exist_ok=True)

LATEST = '2026-11-13 23:00'
BASE_KW = dict(base_mode=('risk', 0.03, 5.0))
MAIN_CFG = dict(Ls=(10, 20, 40, 60), g=0.25, target_vol=0.65, band=0.20, day_offset_h=0)


def setup(end):
    df = C.load_1h(end=end)
    fund = C.load_funding()
    sim = A.build_sim()
    ind0 = V.B.eng.compute_indicators(df)
    ones = np.ones(len(df), bool)
    okq = ~(V.vol_rank(df) < 20)
    st = S69.states(df)
    st['m'] = pd.Series(A.V66.vol_mult(df, 99.0), index=st.index)
    return dict(
        df=df,
        fund=fund,
        st=st,
        base=A.ref_book(df, ind0, sim, ones),
        q20=A.ref_book(df, ind0, sim, okq),
    )


def build_daily_close(df, offset_h=0):
    """嚴格因果由 1h K 棒合成 24h 日線收盤價，index 為該 24h 日線收盤 UTC 時間（offset_h=0 時即每日 00:00 UTC）。"""
    t_open = df['datetime'] - pd.Timedelta(hours=8)
    t_close = t_open + pd.Timedelta(hours=1)
    ep_h = ((t_open - pd.Timestamp('1970-01-01')) // pd.Timedelta(hours=1)) - offset_h
    grp = ep_h // 24
    tmp = pd.DataFrame(dict(
        grp=grp.values,
        t_open=t_open.values,
        t_close=t_close.values,
        close=df['close'].values,
    ))
    g = tmp.groupby('grp', sort=True).agg(
        cnt=('close', 'count'),
        t_open=('t_open', 'first'),
        t_close=('t_close', 'last'),
        close=('close', 'last'),
    )
    valid = (g['cnt'] == 24) & ((g['t_close'] - g['t_open']) == pd.Timedelta(hours=24))
    g = g[valid].set_index('t_close')['close']
    return g


def tsmom_vol_sig(df, Ls=(10, 20, 40, 60), target_vol=0.65, day_offset_h=0):
    """計算日線多尺度 TSMOM × 20日波動目標化有效訊號（零前視）。"""
    dc = build_daily_close(df, offset_h=day_offset_h)
    parts = []
    for L in Ls:
        r = dc / dc.shift(L) - 1.0
        parts.append((r > 0.0).astype(float).where(r.notna()))
    s = pd.concat(parts, axis=1).mean(axis=1, skipna=False)
    lr = np.log(dc / dc.shift(1))
    rv20 = lr.rolling(20, min_periods=20).std(ddof=1) * np.sqrt(365.0)
    w_vol = (target_vol / rv20).clip(lower=0.25, upper=1.60)
    eff = (s * w_vol).clip(upper=1.60).where(s.notna() & rv20.notna())
    return eff


def audit_zero_lookahead(df, cfg=MAIN_CFG, n_cuts=40, seed=89):
    """H0 零前視截斷稽核：40 個隨機日切點截斷原始 1h 資料重算。"""
    full = tsmom_vol_sig(df, Ls=cfg['Ls'], target_vol=cfg['target_vol'], day_offset_h=cfg['day_offset_h'])
    t_close_1h = df['datetime'] - pd.Timedelta(hours=7)
    cand = full.index[full.index >= pd.Timestamp('2021-01-01')]
    rng = np.random.default_rng(seed)
    cuts = rng.choice(len(cand), size=min(n_cuts, len(cand)), replace=False)
    mismatches = 0
    for ci in cuts:
        tc = cand[ci]
        sub_df = df[t_close_1h <= tc].reset_index(drop=True)
        part = tsmom_vol_sig(sub_df, Ls=cfg['Ls'], target_vol=cfg['target_vol'], day_offset_h=cfg['day_offset_h'])
        if tc not in part.index:
            mismatches += 1
            continue
        a, b = full.loc[tc], part.loc[tc]
        if (pd.isna(a) != pd.isna(b)) or (not pd.isna(a) and abs(float(a) - float(b)) > 1e-10):
            mismatches += 1
    return dict(cuts=int(len(cuts)), mismatches=int(mismatches))


def mk_sleeve(sig, g=0.25, band=0.20):
    return dict(sig=sig, mode='rebal', g=g, band=band, lev=5.0, delay=1)


def yearly(e, cap=E.CAP):
    ye = e.groupby(e.index.year).last()
    y = ye.diff()
    y.iloc[0] = ye.iloc[0] - cap
    return {int(k): round(float(v), 1) for k, v in y.items()}


def brief(nm, R):
    e = R['acc']['equity']
    t = R['tr']
    pk = np.maximum(e.cummax(), E.CAP)
    mx, _ = R71.sstats(t) if len(t) else (0, 0)
    return dict(
        版本=nm,
        截止=str(e.index[-1]),
        淨利=round(float(e.iloc[-1] - E.CAP), 1),
        逐年=yearly(e),
        最低權益=round(float(e.min()), 1),
        小時內保守最低=round(float(R['acc']['equity_intrahour'].min()), 1),
        最大百分比回撤=round(float(((pk - e) / pk).max() * 100), 1),
        MDD金額=round(float((pk - e).max()), 1),
        筆數=len(t),
        勝率=round(float((t['net'] > 0).mean() * 100), 2) if len(t) else None,
        最長連敗=mx,
        強平=R['liq_acct'] if R['cross'] else int(t['liq'].sum()),
        跳過=len(R['skips']),
    )


def eval_run(name, X, base_key='q20', sleeve=None, cross=True, mode=None, fixed=False):
    kw = dict(cross=cross, fixed_basis=fixed)
    if base_key:
        kw.update(base=X[base_key], base_mode=mode or ('risk', 0.03, 5.0))
    if sleeve:
        kw.update(sleeve=sleeve)
    R = E.replay(X['df'], X['fund'], **kw)
    R['tr'] = RC.tag(R['tr'], X['st'])
    d = E.summary(name, R, X['df'])
    G = RN.gates(d)
    d['G全過'] = all(G.values())
    d['未過項'] = '、'.join(k for k, v in G.items() if not v)
    t = R['tr']
    tr_t = t[t['leg'] == 'trend']
    bs_t = t[t['leg'] == 'base']
    mx, c4 = R71.sstats(t) if len(t) else (0, 0)
    pos_sum = t[t['net'] > 0]['net'].sum() if len(t) else 0.0
    neg_sum = -t[t['net'] < 0]['net'].sum() if len(t) else 0.0
    d.update(
        多單腿段數=len(tr_t),
        多單腿勝率=round(float((tr_t['net'] > 0).mean() * 100), 2) if len(tr_t) else None,
        多單腿淨=round(float(tr_t['net'].sum()), 1) if len(tr_t) else 0.0,
        多單腿成交次數=int(tr_t['nfill'].sum() + len(tr_t)) if len(tr_t) else 0,
        現行腿淨=round(float(bs_t['net'].sum()), 1) if len(bs_t) else 0.0,
        連敗4以上段數=c4,
        PF=round(float(pos_sum / neg_sum), 2) if neg_sum > 0 else None,
    )
    return R, d


if __name__ == '__main__':
    print('=== 1. 資料載入與 H0 零前視稽核 ===', flush=True)
    X = setup('2026-11-01')
    h0_la = audit_zero_lookahead(X['df'], MAIN_CFG)
    print('H0 零前視截斷稽核:', h0_la, flush=True)

    R0, d0 = eval_run('現行原配置', X, base_key='base', sleeve=None, cross=False, mode=('fixed', 4000.0, 20.0))
    Rq, dq = eval_run('Q20W30＋固定風險(V77)', X, base_key='q20', sleeve=None, cross=True)
    BASE_NET = d0['淨利']

    sig_main = tsmom_vol_sig(X['df'], Ls=MAIN_CFG['Ls'], target_vol=MAIN_CFG['target_vol'], day_offset_h=MAIN_CFG['day_offset_h'])
    sl_main = mk_sleeve(sig_main, g=MAIN_CFG['g'], band=MAIN_CFG['band'])

    print('\n=== 2. V89 主候選與獨立多單腿 ===', flush=True)
    Rm, dm = eval_run('V89 主候選（TSMOM 10/20/40/60 + VolTgt 0.65）', X, base_key='q20', sleeve=sl_main)
    R_only, d_only = eval_run('V89 僅多單腿（複利）', X, base_key=None, sleeve=sl_main)
    R_only_fx, d_only_fx = eval_run('V89 僅多單腿（固定1500U基數）', X, base_key=None, sleeve=sl_main, fixed=True)
    mc = E.merged_check(Rm, X['df'])
    print('合併部位檢查 merged_check:', mc, flush=True)
    h0_mc = all(v['減倉超量次數'] == 0 and abs(v['合併已實現'] - v['分腿毛損益']) < 0.05 for v in mc.values())
    H0 = (h0_la['mismatches'] == 0) and h0_mc

    # 最新截止 2026-11-13
    X2 = setup('2026-11-14')
    sig_lat = tsmom_vol_sig(X2['df'], Ls=MAIN_CFG['Ls'], target_vol=MAIN_CFG['target_vol'], day_offset_h=MAIN_CFG['day_offset_h'])
    R0_lat = E.replay(X2['df'], X2['fund'], base=X2['base'], base_mode=('fixed', 4000.0, 20.0), cross=False, end=LATEST)
    Rm_lat = E.replay(X2['df'], X2['fund'], base=X2['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_sleeve(sig_lat, g=MAIN_CFG['g'], band=MAIN_CFG['band']), cross=True, end=LATEST)
    b0_lat = brief('現行原配置(最新)', R0_lat)
    bm_lat = brief('V89 主候選(最新)', Rm_lat)
    HL = bool(bm_lat['淨利'] >= b0_lat['淨利'] and bm_lat['逐年'][2026] > 0 and bm_lat['最低權益'] >= 1000 and bm_lat['最大百分比回撤'] <= 40)
    H1 = bool(dm['G全過'] and dm['淨利'] >= BASE_NET and HL)

    summary_rows = [d0, dq, dm, d_only, d_only_fx]
    for r in summary_rows:
        print(f"  {r['版本']:<45} 淨利={r['淨利']:+7.1f} | 21={r['y2021']:+6.1f} 22={r['y2022']:+6.1f} 23={r['y2023']:+6.1f} 24={r['y2024']:+6.1f} 25={r['y2025']:+6.1f} 26={r['y2026']:+6.1f} | WR={r['勝率']}% n={r['筆數']} (多腿{r['多單腿段數']}段 {r['多單腿淨']:+.1f}) MDD%={r['最大百分比回撤']}% minEq={r['最低權益']} PF={r['PF']} 未過={r['未過項']}", flush=True)
    print('最新截止(2026-11-13): 現行', b0_lat['淨利'], 'vs V89', bm_lat['淨利'], '逐年:', bm_lat['逐年'], 'HL=', HL, flush=True)

    print('\n=== 3. H2 鄰域穩健性（6 組） ===', flush=True)
    nb_specs = [
        ('鄰域 Ls=(7,14,28,56)', dict(MAIN_CFG, Ls=(7, 14, 28, 56))),
        ('鄰域 Ls=(15,30,60,90)', dict(MAIN_CFG, Ls=(15, 30, 60, 90))),
        ('鄰域 g=0.20', dict(MAIN_CFG, g=0.20)),
        ('鄰域 g=0.30', dict(MAIN_CFG, g=0.30)),
        ('鄰域 target_vol=0.50', dict(MAIN_CFG, target_vol=0.50)),
        ('鄰域 target_vol=0.80', dict(MAIN_CFG, target_vol=0.80)),
    ]
    nb_rows = []
    for nm, cfg in nb_specs:
        sg = tsmom_vol_sig(X['df'], Ls=cfg['Ls'], target_vol=cfg['target_vol'], day_offset_h=cfg['day_offset_h'])
        _, d = eval_run(nm, X, base_key='q20', sleeve=mk_sleeve(sg, g=cfg['g'], band=cfg['band']))
        nb_rows.append(d)
        summary_rows.append(d)
        print(f"  {nm:<22} 淨利={d['淨利']:+7.1f} | 21={d['y2021']:+6.1f} 22={d['y2022']:+6.1f} 23={d['y2023']:+6.1f} 24={d['y2024']:+6.1f} 25={d['y2025']:+6.1f} 26={d['y2026']:+6.1f} | MDD%={d['最大百分比回撤']}% G全過={d['G全過']} ({d['未過項']})", flush=True)
    h2_y = sum(all(x[f'y{y}'] > 0 for y in range(2021, 2027)) for x in nb_rows)
    h2_a = sum(bool(x['G全過'] and x['淨利'] >= BASE_NET) for x in nb_rows)
    H2 = (h2_y >= 5) and (h2_a >= 4)
    print(f'H2={H2} (年度全正 {h2_y}/6, H1全過 {h2_a}/6)', flush=True)

    print('\n=== 4. H4 集中度（移除多單腿最大 3 段） ===', flush=True)
    tr_df = Rm['tr'][Rm['tr']['leg'] == 'trend']
    top3 = tr_df.sort_values('net', ascending=False).head(3)
    sig_h4 = sig_main.copy()
    for r in top3.itertuples():
        # t_in 是訊號時刻 +1h，將該段所有日線訊號歸零
        t0 = r.t_in - pd.Timedelta(hours=1)
        t1 = r.t_out - pd.Timedelta(hours=1)
        sig_h4[(sig_h4.index >= t0) & (sig_h4.index <= t1)] = 0.0
    _, d4 = eval_run('H4 移除多單腿前3段', X, base_key='q20', sleeve=mk_sleeve(sig_h4, g=MAIN_CFG['g'], band=MAIN_CFG['band']))
    H4 = bool(d4['多單腿淨'] > 0 and all(d4[f'y{y}'] > 0 for y in range(2021, 2027)))
    print(f"  前3段: {top3[['t_in', 't_out', 'net']].round(1).astype(str).to_dict('records')}")
    print(f"  總段數={len(tr_df)}, 移除後 淨利={d4['淨利']:+.1f}, 多單腿淨={d4['多單腿淨']:+.1f}, 逐年={[d4[f'y{y}'] for y in range(2021, 2027)]}, H4={H4}", flush=True)

    print('\n=== 5. H5 固定 1500U 基數：多頭年（2021/2023/2024）增量 ===', flush=True)
    _, fq = eval_run('固定基數 V77', X, base_key='q20', sleeve=None, fixed=True)
    _, fm = eval_run('固定基數 V89', X, base_key='q20', sleeve=sl_main, fixed=True)
    bull_inc = {y: round(fm[f'y{y}'] - fq[f'y{y}'], 1) for y in (2021, 2023, 2024)}
    bull_sum = round(sum(bull_inc.values()), 1)
    H5 = bool(all(v >= 0 for v in bull_inc.values()) and bull_sum > 300.0 and d_only_fx['淨利'] > 0)
    print(f"  固定基數 V77={fq['淨利']:+.1f} vs V89={fm['淨利']:+.1f} | 多頭年增量(21/23/24)={bull_inc} (合計 {bull_sum:+.1f}) | 單腿固定={d_only_fx['淨利']:+.1f} | H5={H5}", flush=True)

    print('\n=== 6. H6 成本壓力（每邊 +5bp，來回 +10bp） ===', flush=True)
    hc_old = E.HC
    E.HC = hc_old + 0.0005
    s0 = brief('成本壓力：現行原配置', E.replay(X['df'], X['fund'], base=X['base'], base_mode=('fixed', 4000.0, 20.0), cross=False))
    sm = brief('成本壓力：V89 主候選', E.replay(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=sl_main, cross=True))
    E.HC = hc_old
    H6 = bool(all(sm['逐年'][y] > 0 for y in range(2021, 2027)) and sm['淨利'] >= s0['淨利'])
    print(f"  成本壓力 現行={s0['淨利']:+.1f} vs V89={sm['淨利']:+.1f} 逐年={sm['逐年']} H6={H6}", flush=True)

    print('\n=== 7. H7 日線切點偏移穩健性（UTC 08:00 / UTC 16:00） ===', flush=True)
    ph_rows = []
    for off in (8, 16):
        sg_o = tsmom_vol_sig(X['df'], Ls=MAIN_CFG['Ls'], target_vol=MAIN_CFG['target_vol'], day_offset_h=off)
        sl_o = mk_sleeve(sg_o, g=MAIN_CFG['g'], band=MAIN_CFG['band'])
        _, dp = eval_run(f'日切 UTC+{off:02d} 組合', X, base_key='q20', sleeve=sl_o)
        _, dp_only = eval_run(f'日切 UTC+{off:02d} 單腿固定', X, base_key=None, sleeve=sl_o, fixed=True)
        ph_rows.append(dict(offset_h=off, combo_net=dp['淨利'], combo_y_all_pos=all(dp[f'y{y}'] > 0 for y in range(2021, 2027)),
                            combo_years=[dp[f'y{y}'] for y in range(2021, 2027)], only_fx_net=dp_only['淨利'], only_n=dp_only['筆數']))
        print(f"  UTC+{off:02d}: 組合={dp['淨利']:+.1f} 逐年={[dp[f'y{y}'] for y in range(2021, 2027)]} | 單腿固定={dp_only['淨利']:+.1f} ({dp_only['筆數']}段)", flush=True)
    H7 = bool(all(x['only_fx_net'] > 0 for x in ph_rows) and all(x['combo_y_all_pos'] for x in ph_rows))
    print(f'H7={H7}', flush=True)

    print('\n=== 8. H3 啟動日敏感度（34 個月初啟動日） ===', flush=True)
    sd = []
    for st in pd.date_range('2021-01-01', '2023-10-01', freq='MS'):
        en = st + pd.DateOffset(months=36) - pd.Timedelta(hours=1)
        Ra = E.replay(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=sl_main, cross=True, start=st, end=en)
        Rc = E.replay(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), cross=True, start=st, end=en)
        a = P1.quick(Ra)
        c_res = P1.quick(Rc)
        sd.append(dict(啟動日=str(st.date()), **{f'a_{k}': v for k, v in a.items()}, **{f'對照_{k}': v for k, v in c_res.items()}))
    T_sd = pd.DataFrame(sd)
    h3 = {}
    for pfx in ('a', '對照'):
        h3[pfx] = dict(
            第1年為正=round(float((T_sd[f'{pfx}_第1年'] > 0).mean() * 100), 1),
            三段全正=round(float(((T_sd[f'{pfx}_第1年'] > 0) & (T_sd[f'{pfx}_第2年'] > 0) & (T_sd[f'{pfx}_第3年'] > 0)).mean() * 100), 1),
            淨利中位=float(T_sd[f'{pfx}_淨利'].median()),
            淨利最低=float(T_sd[f'{pfx}_淨利'].min()),
            最低權益最小=float(T_sd[f'{pfx}_最低權益'].min()),
            最大回撤最大=float(T_sd[f'{pfx}_最大百分比回撤'].max()),
        )
    H3 = bool(h3['a']['第1年為正'] >= 80 and h3['a']['三段全正'] >= 70 and h3['a']['第1年為正'] > h3['對照']['第1年為正'] and h3['a']['三段全正'] > h3['對照']['三段全正'])
    print('H3=', H3, json.dumps(h3, ensure_ascii=False), flush=True)

    # 儲存結果（不寫入 6MB 逐小時 CSV 到 repo）
    Rm['tr'].to_csv(os.path.join(OUT, 'v89_main_trades.csv'), index=False)
    R_only_fx['tr'].to_csv(os.path.join(OUT, 'v89_trend_only_fixed_trades.csv'), index=False)
    pd.DataFrame(summary_rows).to_csv(os.path.join(OUT, 'v89_summary.csv'), index=False)
    T_sd.to_csv(os.path.join(OUT, 'v89_start_date_sensitivity.csv'), index=False)

    gates = dict(H0=H0, H1=H1, H2=H2, H3=H3, H4=H4, H5=H5, H6=H6, H7=H7, HL=HL)
    verdict = 'PASS' if all(gates.values()) else ('REJECTED' if (not H0 or not H1) else 'HISTORICAL_PASS_ROBUSTNESS_FAIL')
    out_json = dict(
        verdict=verdict,
        gates=gates,
        h0_lookahead=h0_la,
        merged_check=mc,
        main_cfg=MAIN_CFG,
        orig_net=BASE_NET,
        v77_net=dq['淨利'],
        v89_net=dm['淨利'],
        v89_years={y: dm[f'y{y}'] for y in range(2021, 2027)},
        v89_only_fixed_net=d_only_fx['淨利'],
        v89_only_fixed_years={y: d_only_fx[f'y{y}'] for y in range(2021, 2027)},
        bull_inc_fixed=bull_inc,
        h2=dict(year_all_pos=h2_y, h1_pass=h2_a),
        h3=h3,
        h4_after=dict(net=d4['淨利'], trend_net=d4['多單腿淨'], years={y: d4[f'y{y}'] for y in range(2021, 2027)}),
        h6=dict(orig=s0, v89=sm),
        h7_offsets=ph_rows,
        latest=dict(orig=b0_lat, v89=bm_lat),
    )
    with open(os.path.join(OUT, 'v89_verdict.json'), 'w', encoding='utf-8') as f:
        json.dump(out_json, f, ensure_ascii=False, indent=2, default=str)

    print('\n=== FINAL V89 VERDICT ===', flush=True)
    print(json.dumps(dict(verdict=verdict, gates=gates), ensure_ascii=False), flush=True)
