"""V93 完整驗證腳本：V92 獨立逐事件執行一致性稽核（E1～E8）與分鐘級成交延遲檢驗（E9）。
事前登記：doc/research_results/v93/v93_plan.md（commit 923c56e）。
用法：.venv\\Scripts\\python.exe backtest/research/v93_verify.py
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
import v70_account as E
import v70_recon as RC
import v89_run as R89
import v91_run as R91
import v92_run as R92
import v93_core as VC
import v93_exec as VX

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v93')
os.makedirs(OUT, exist_ok=True)
rng = np.random.default_rng(93)


def build_trend_sig_from_core(df):
    """完全使用獨立純函式 v93_core.compute_trend_signal_step 逐日遞迴產生訊號（與 v91_run 獨立實作互驗）。"""
    dc = R89.build_daily_close(df, offset_h=0)
    vals = dc.values
    idx = dc.index
    in_pos = False
    out = np.full(len(vals), np.nan, dtype=float)
    hist = []
    for i in range(len(vals)):
        hist.append(float(vals[i]))
        in_pos, fv = VC.compute_trend_signal_step(hist, in_pos)
        if fv is not None:
            out[i] = fv
    return pd.Series(out, index=idx)


def build_events(df, fund, book, trend_sig, start=E.W0, end=E.W1):
    px = C.close_utc(df)
    px = px[(px.index >= start - pd.Timedelta(hours=1)) & (px.index <= end)]
    idx = px.index
    ct = pd.DatetimeIndex((df['datetime'] - pd.Timedelta(hours=7)).values)
    hl = pd.DataFrame(dict(h=df['high'].values, l=df['low'].values), index=ct).reindex(idx)
    fr = fund.reindex(idx).fillna(0.0).values
    ent, ext, tr_act = {}, {}, {}
    for k, r in enumerate(book.itertuples()):
        if r.t_in < start or r.t_in not in px.index:
            continue
        ent.setdefault(r.t_in, []).append(dict(ref=k, side=r.side, ep=float(r.ep), snm=float(getattr(r, 'snm', 1.0))))
        if r.t_out <= end:
            ext.setdefault(r.t_out, []).append(dict(ref=k, side=r.side, xp=float(r.xp), reason=r.reason))
    for t, v in trend_sig.items():
        te = t + pd.Timedelta(hours=1)
        if te in px.index and te >= start and not np.isnan(v):
            tr_act[te] = float(v)
    return idx, px.values, hl['h'].values, hl['l'].values, fr, ent, ext, tr_act


def drive(ev, ex_kw=None, restart_at=(), dup=False, crash_at=(), wallet_source='ledger'):
    idx, c, hi, lo, fr, ent, ext, tr_act = ev
    ex = VX.HedgeSimExchange(VC.CAP, **(ex_kw or {}))
    xr = VX.DualLegExecutor(ex, wallet_source=wallet_source)
    issues = []
    inv = 0
    eq_diff_max = 0.0
    wal_series = []
    eq_series = []
    dual_long_bars = []

    for i in range(1, len(idx)):
        t = idx[i]
        ts = t.isoformat()
        exits = ext.get(t, [])
        entries = ent.get(t, [])
        tfv = tr_act.get(t, None)
        final = (i == len(idx) - 1)

        if i in restart_at:
            xr = VX.DualLegExecutor.restore(ex, xr.dump(), strict=True, wallet_source=wallet_source)
            issues += xr.reconcile_issues

        blob = xr.dump() if i in crash_at else None

        # 交易所端：資金費與全倉強平檢查
        if fr[i] != 0.0:
            ex.funding(float(fr[i]), float(c[i]))
        ex.check_cross_liq(float(c[i]), float(hi[i]), float(lo[i]))

        # 交易所端：指定數量保護止損觸發
        reps = {}
        for d in exits:
            if d['reason'] == 'SN' and str(d['ref']) in xr.base_open:
                o = xr.base_open[str(d['ref'])]
                reps[d['ref']] = ex.trigger_stop(o['side'], float(d['xp']), float(o['ntl']))

        xr.on_bar(ts, float(c[i]), float(fr[i]), exits, entries, trend_fv=tfv, stop_reports=reps, final=final)

        if blob is not None:
            xr = VX.DualLegExecutor.restore(ex, blob, strict=False, wallet_source=wallet_source)
            xr.on_bar(ts, float(c[i]), float(fr[i]), exits, entries, trend_fv=tfv, stop_reports=reps, final=final)

        if dup:
            xr.on_bar(ts, float(c[i]), float(fr[i]), exits, entries, trend_fv=tfv, stop_reports=reps, final=final)

        # 不變量檢核：合併持倉數量、指定數量保護單、總權益恆等
        for side in ('L', 'S'):
            loc_q = sum(o['q'] for o in xr.base_open.values() if o['side'] == side)
            if side == 'L' and xr.trend_open is not None:
                loc_q = round(loc_q + xr.trend_open['q'], 6)
            rem = ex.pos[side]
            rem_q = rem['q'] if rem is not None else 0.0
            if abs(loc_q - rem_q) > 1e-6:
                inv += 1
            base_s = next((o for o in xr.base_open.values() if o['side'] == side), None)
            st = ex.stops.get(side)
            if (base_s is None) != (st is None):
                inv += 1
            elif base_s is not None and abs(base_s['q'] - st['qty']) > 1e-6:
                inv += 1

        eq_ex = ex.equity(float(c[i]))
        eq_loc = xr._local_equity(float(c[i]))
        eq_diff_max = max(eq_diff_max, abs(eq_ex - eq_loc))
        if abs(eq_ex - eq_loc) > 1e-5:
            inv += 1

        if xr.trend_open is not None and any(o['side'] == 'L' for o in xr.base_open.values()):
            dual_long_bars.append(i)

        wal_series.append(xr.ledger_wallet)
        eq_series.append(eq_ex)

    return (
        xr, ex, issues, inv, eq_diff_max,
        pd.Series(wal_series, index=idx[1:]),
        pd.Series(eq_series, index=idx[1:]),
        dual_long_bars,
    )


def compare_vs_bt(xr, ex, Rb, tol=1e-5):
    a = pd.DataFrame(xr.done).copy()
    b = Rb['tr'].copy()
    a['t_in_dt'] = pd.to_datetime(a['t_in'])
    a['t_out_dt'] = pd.to_datetime(a['t_out'])
    a = a.sort_values(['leg', 't_in_dt', 't_out_dt', 'side']).reset_index(drop=True)
    b = b.sort_values(['leg', 't_in', 't_out', 'side']).reset_index(drop=True)

    rows = []
    if len(a) != len(b):
        rows.append(dict(leg='ALL', 差異=f'總筆數不同 bt={len(b)} ex={len(a)}'))
    else:
        for i in range(len(b)):
            rb = b.iloc[i]
            ra = a.iloc[i]
            d = []
            if rb['leg'] != ra['leg']:
                d.append('腿別')
            if rb['side'] != ra['side']:
                d.append('方向')
            if rb['t_in'] != ra['t_in_dt']:
                d.append('進場時間')
            if rb['t_out'] != ra['t_out_dt']:
                d.append('出場時間')
            if abs(float(rb['ep']) - float(ra['ep'])) > tol or abs(float(rb['xp']) - float(ra['xp'])) > tol:
                d.append('價格')
            if rb['reason'] != ra['reason']:
                d.append(f"原因({rb['reason']}/{ra['reason']})")
            if abs(float(rb['net']) - float(ra['net'])) > tol:
                d.append(f"淨損益({rb['net']:.4f}/{ra['net']:.4f})")
            if d:
                rows.append(dict(idx=i, leg=rb['leg'], t_in=str(rb['t_in']), 差異='、'.join(d)))

    wb = float(Rb['acc']['wallet'].iloc[-1])
    eb = float(Rb['acc']['equity'].iloc[-1])
    return rows, dict(
        回測筆數=len(b),
        執行器筆數=len(a),
        差異筆數=len(rows),
        回測期末錢包=round(wb, 6),
        執行器分腿錢包=round(xr.ledger_wallet, 6),
        交易所期末錢包=round(ex.wallet, 6),
        分腿錢包差=round(xr.ledger_wallet - wb, 8),
        交易所期末錢包差=round(ex.wallet - wb, 8),
        期末權益差=round(ex.equity(float(Rb['tr']['xp'].iloc[-1])) - eb, 8) if not any(ex.pos.values()) else round(ex.wallet - wb, 8),
        委託違規=len(ex.violations),
        強平事件=ex.liq_events,
        跳過=len(xr.skips),
        數量不符紀錄=sum(1 for l in xr.log if 'mismatch' in l[0]),
    )


def run_delay_test_subhour(df_1h, fund, book, trend_sig, sub_df, delay_min, label,
                           delay_base=True, delay_trend=True, use_next_open=False,
                           start=E.W0, end=E.W1):
    """用 15m 或 5m K 線對 V92 進行完整因果延遲重播：
    - 決策仍於整點 T 收盤作出；
    - 成交價改為 T+delay_min 之真實分鐘 K 線收盤價（或 F1 下一根開盤價）；
    - 短線持倉若於進場或出場等待期間盤中低/高點觸及止損價，強制改以止損出場（保守處理）。
    """
    # sub_df['datetime'] 為 UTC+8 開盤時間
    t_open_utc = pd.to_datetime(sub_df['datetime']) - pd.Timedelta(hours=8)
    s_idx = pd.DatetimeIndex(t_open_utc)
    sub_o = pd.Series(sub_df['open'].values, index=s_idx)
    sub_h = pd.Series(sub_df['high'].values, index=s_idx)
    sub_l = pd.Series(sub_df['low'].values, index=s_idx)
    sub_c = pd.Series(sub_df['close'].values, index=s_idx)
    bar_min = int((s_idx[1] - s_idx[0]).total_seconds() // 60)

    def fill_price(t_utc, orig_px):
        if use_next_open:
            return float(sub_o.get(t_utc, orig_px))
        if delay_min == 0:
            return float(orig_px)
        target_open = t_utc + pd.Timedelta(minutes=delay_min - bar_min)
        return float(sub_c.get(target_open, orig_px))

    def wait_extremes(t_utc):
        """回傳 [t_utc, t_utc + delay_min) 等待期間的最高與最低價。"""
        if delay_min == 0 or use_next_open:
            return None, None
        hi_v, lo_v = -1e18, 1e18
        cur = t_utc
        stop_t = t_utc + pd.Timedelta(minutes=delay_min)
        found = False
        while cur < stop_t:
            if cur in sub_h.index:
                hi_v = max(hi_v, float(sub_h.loc[cur]))
                lo_v = min(lo_v, float(sub_l.loc[cur]))
                found = True
            cur += pd.Timedelta(minutes=bar_min)
        return (hi_v, lo_v) if found else (None, None)

    # 調整短線參考帳本之成交價（保留原進出場時刻對齊逐小時引擎，精準替換為延遲成交價並檢查等待期止損）
    bk = book[(book['t_in'] >= start) & (book['t_out'] <= end)].copy().reset_index(drop=True)
    wait_stop_hits = 0
    base_slip_bps = []
    if delay_base and (delay_min > 0 or use_next_open):
        for i in range(len(bk)):
            side = bk.at[i, 'side']
            t_in = bk.at[i, 't_in']
            t_out = bk.at[i, 't_out']
            ep0 = float(bk.at[i, 'ep'])
            xp0 = float(bk.at[i, 'xp'])
            rsn = bk.at[i, 'reason']
            snm = float(bk.at[i, 'snm']) if 'snm' in bk.columns else 1.0
            ep_new = fill_price(t_in, ep0)
            sl_px = VC.base_stop_price(side, ep_new, snm)
            # 方向不利價差 bp（正=不利）
            sg = 1.0 if side == 'L' else -1.0
            base_slip_bps.append(sg * (ep_new - ep0) / ep0 * 1e4)
            bk.at[i, 'ep'] = ep_new
            if rsn != 'SN':
                # 檢查市價出場等待期是否先打到止損
                wh, wl = wait_extremes(t_out)
                hit_sl = False
                if wh is not None:
                    if side == 'L' and wl <= sl_px:
                        hit_sl = True
                        xp_new = min(sl_px, sl_px - 0.25 * (sl_px - wl))
                    elif side == 'S' and wh >= sl_px:
                        hit_sl = True
                        xp_new = max(sl_px, sl_px + 0.25 * (wh - sl_px))
                if hit_sl:
                    wait_stop_hits += 1
                    bk.at[i, 'xp'] = xp_new
                    bk.at[i, 'reason'] = 'SN'
                else:
                    xp_new = fill_price(t_out, xp0)
                    base_slip_bps.append(-sg * (xp_new - xp0) / xp0 * 1e4)
                    bk.at[i, 'xp'] = xp_new

    # 調整多單腿成交價：將每日 UTC 01:00 成交價透過自訂價格對映傳入重播
    px = C.close_utc(df_1h)
    px = px[(px.index >= start - pd.Timedelta(hours=1)) & (px.index <= end)]
    idx = px.index
    c_arr = px.values.copy()
    ct = pd.DatetimeIndex((df_1h['datetime'] - pd.Timedelta(hours=7)).values)
    hl = pd.DataFrame(dict(h=df_1h['high'].values, l=df_1h['low'].values), index=ct).reindex(idx)
    fr = fund.reindex(idx).fillna(0.0).values
    ip = {t: i for i, t in enumerate(idx)}

    trend_px_map = {}
    trend_slip_bps = []
    if delay_trend and (delay_min > 0 or use_next_open):
        for t, v in trend_sig.items():
            te = t + pd.Timedelta(hours=1)
            if te in ip and te >= start and not np.isnan(v):
                p0 = float(c_arr[ip[te]])
                p1 = fill_price(te, p0)
                trend_px_map[te] = p1
                trend_slip_bps.append((p1 - p0) / p0 * 1e4)

    # 驅動獨立執行器（套用延遲成交價）
    ent, ext, tr_act = {}, {}, {}
    for k, r in enumerate(bk.itertuples()):
        if r.t_in < start or r.t_in not in px.index:
            continue
        ent.setdefault(r.t_in, []).append(dict(ref=k, side=r.side, ep=float(r.ep), snm=float(getattr(r, 'snm', 1.0))))
        if r.t_out <= end:
            ext.setdefault(r.t_out, []).append(dict(ref=k, side=r.side, xp=float(r.xp), reason=r.reason))
    for t, v in trend_sig.items():
        te = t + pd.Timedelta(hours=1)
        if te in px.index and te >= start and not np.isnan(v):
            tr_act[te] = float(v)

    ex = VX.HedgeSimExchange(VC.CAP)
    xr = VX.DualLegExecutor(ex, wallet_source='ledger')
    eqs = []
    for i in range(1, len(idx)):
        t = idx[i]
        ts = t.isoformat()
        exits = ext.get(t, [])
        entries = ent.get(t, [])
        tfv = tr_act.get(t, None)
        final = (i == len(idx) - 1)
        if fr[i] != 0.0:
            ex.funding(float(fr[i]), float(c_arr[i]))
        ex.check_cross_liq(float(c_arr[i]), float(hl['h'].values[i]), float(hl['l'].values[i]))
        reps = {}
        for d in exits:
            if d['reason'] == 'SN' and str(d['ref']) in xr.base_open:
                o = xr.base_open[str(d['ref'])]
                reps[d['ref']] = ex.trigger_stop(o['side'], float(d['xp']), float(o['ntl']))
        # 若多單腿於本小時有交易，以延遲價成交；期末以 c_arr[i] 評價
        exec_px = trend_px_map.get(t, float(c_arr[i])) if (tfv is not None and not final) else float(c_arr[i])
        xr.on_bar(ts, exec_px, float(fr[i]), exits, entries, trend_fv=tfv, stop_reports=reps, final=final)
        eqs.append(ex.equity(float(c_arr[i])))

    eq_s = pd.Series(eqs, index=idx[1:])
    pk = np.maximum(eq_s.cummax(), VC.CAP)
    mdd_pct = float(((pk - eq_s) / pk).max() * 100)
    ye = eq_s.groupby(eq_s.index.year).last()
    yd = ye.diff()
    yd.iloc[0] = ye.iloc[0] - VC.CAP
    yrs = {int(k): round(float(v), 1) for k, v in yd.items()}
    done_df = pd.DataFrame(xr.done)
    tr_net = float(done_df[done_df['leg'] == 'trend']['net'].sum()) if len(done_df) else 0.0
    bs_net = float(done_df[done_df['leg'] == 'base']['net'].sum()) if len(done_df) else 0.0
    return dict(
        情境=label,
        淨利=round(float(eq_s.iloc[-1] - VC.CAP), 1),
        短線腿淨=round(bs_net, 1),
        多單腿淨=round(tr_net, 1),
        逐年=yrs,
        六年全正=all(v > 0 for v in yrs.values()),
        最低權益=round(float(eq_s.min()), 1),
        最大百分比回撤=round(mdd_pct, 1),
        筆數=len(done_df),
        勝率=round(float((done_df['net'] > 0).mean() * 100), 2) if len(done_df) else None,
        等待期轉止損數=wait_stop_hits,
        強平=ex.liq_events,
        違規=len(ex.violations),
        短線均不利價差bp=round(float(np.mean(base_slip_bps)), 2) if base_slip_bps else 0.0,
        多單腿均價差bp=round(float(np.mean(trend_slip_bps)), 2) if trend_slip_bps else 0.0,
    )


if __name__ == '__main__':
    print('=== 0. 載入資料並驗證獨立決策核心與 V92 回測基準一致 ===', flush=True)
    X = R89.setup('2026-11-01')
    df, fund, book = X['df'], X['fund'], X['q20']
    sig_v92 = R91.tsmom_hysteresis_sig(df, Ls=VC.TREND_LS, enter_s=VC.TREND_ENTER_S, exit_s=VC.TREND_EXIT_S, target_vol=VC.TREND_TARGET_VOL, day_offset_h=0)
    sig_core = build_trend_sig_from_core(df)
    sig_diff = (sig_v92.dropna() - sig_core.reindex(sig_v92.dropna().index)).abs().max()
    print(f'獨立核心 vs v91_run 訊號最大差: {sig_diff:.12f}', flush=True)
    assert sig_diff < 1e-12

    Rb = R92.replay_v92(df, fund, base=book, base_mode=('risk', 0.03, 5.0), sleeve=R92.mk_sleeve(sig_v92, g=VC.TREND_G, band=VC.TREND_BAND, sizing='sqrt'), cross=True)
    bt_net = round(float(Rb['acc']['equity'].iloc[-1] - VC.CAP), 1)
    print(f'V92 回測基準重現: 淨利={bt_net:+.1f} (目標 +6588.0), 筆數={len(Rb["tr"])}', flush=True)
    assert abs(bt_net - 6588.0) < 1.0

    res = {}
    ev = build_events(df, fund, book, sig_core)
    n_bars = len(ev[0])

    # ── E4：獨立雙腿逐事件執行器＋合併倉位 SimExchange vs V92 回測引擎 ──
    print('\n=== E4 逐筆與逐小時一致性 ===', flush=True)
    xr4, ex4, iss4, inv4, eqd4, wal4, eq4, dual_bars = drive(ev)
    diffs4, s4 = compare_vs_bt(xr4, ex4, Rb)
    wd4 = float((wal4 - Rb['acc']['wallet'].reindex(wal4.index)).abs().max())
    ed4 = float((eq4 - Rb['acc']['equity'].reindex(eq4.index)).abs().max())
    s4.update(逐小時錢包最大差=round(wd4, 8), 逐小時權益最大差=round(ed4, 8), 交易所對本地權益最大差=round(eqd4, 8), 不變量違反=inv4, 雙腿同時持多小時數=len(dual_bars))
    s4['通過'] = bool(not diffs4 and abs(s4['分腿錢包差']) < 1e-6 and abs(s4['交易所期末錢包差']) < 1e-6 and wd4 < 1e-6 and ed4 < 1e-6 and inv4 == 0 and s4['委託違規'] == 0)
    res['E4'] = s4
    print('E4:', json.dumps(s4, ensure_ascii=False), flush=True)
    pd.DataFrame(diffs4 or [dict(idx=None, leg=None, t_in=None, 差異='無差異')]).to_csv(os.path.join(OUT, 'e4_trade_diffs.csv'), index=False)
    pd.DataFrame(xr4.done).to_csv(os.path.join(OUT, 'v93_executor_trades.csv'), index=False)

    # ── E3：下單規格、精度、保證金與強平 ──
    print('\n=== E3 下單規格與帳戶安全 ===', flush=True)
    a4 = pd.DataFrame(xr4.done)
    fills_q = [abs(f[1]) for f in ex4.fills]
    fills_ntl = [abs(f[1]) * f[2] for f in ex4.fills]
    step_ok = all(abs(q / VC.STEP - round(q / VC.STEP)) < 1e-6 for q in fills_q)
    acc = Rb['acc']
    res['E3'] = dict(
        總委託數=ex4.n_orders,
        總成交筆次=len(ex4.fills),
        數量精度全符=bool(step_ok),
        最小單次成交名目=round(float(min(fills_ntl)), 2),
        最大單次成交名目=round(float(max(fills_ntl)), 1),
        最高保證金占用對權益=round(float((acc['margin'] / acc['equity']).max()), 3),
        最高總名目對權益=round(float((acc['notional'] / acc['equity']).max()), 3),
        最低可用資金=round(float(acc['free'].min()), 1),
        小時內保守最低權益=round(float(acc['equity_intrahour'].min()), 1),
        交易所違規=len(ex4.violations),
        強平事件=ex4.liq_events,
        通過=bool(step_ok and min(fills_ntl) >= VC.MIN_NTL - 1e-6 and len(ex4.violations) == 0 and acc['free'].min() > 0 and ex4.liq_events == 0),
    )
    print('E3:', json.dumps(res['E3'], ensure_ascii=False), flush=True)

    # ── E5：部分成交（分兩次成交 60+40；剩餘取消 60%）──
    print('\n=== E5 部分成交稽核 ===', flush=True)
    xr5a, ex5a, _, inv5a, eqd5a, _, _, _ = drive(ev, dict(partial=0.6))
    r5a, s5a = compare_vs_bt(xr5a, ex5a, Rb)
    xr5b, ex5b, _, inv5b, eqd5b, _, _, _ = drive(ev, dict(partial=0.6, cancel_rest=True))
    res['E5'] = dict(
        分兩次成交_差異筆數=len(r5a),
        分兩次成交_錢包差=s5a['分腿錢包差'],
        分兩次成交_違規=len(ex5a.violations),
        分兩次成交_不變量違反=inv5a,
        剩餘取消_完成交易數=len(xr5b.done),
        剩餘取消_出場數量不符=sum(1 for l in xr5b.log if 'mismatch' in l[0]),
        剩餘取消_不變量違反=inv5b,
        剩餘取消_期末部位=str(ex5b.pos),
        剩餘取消_殘留止損=len(ex5b.stops),
        剩餘取消_違規=len(ex5b.violations),
        剩餘取消_期末錢包=round(ex5b.wallet, 1),
        通過=bool(
            not r5a and abs(s5a['分腿錢包差']) < 1e-6 and inv5a == 0 and len(ex5a.violations) == 0
            and inv5b == 0 and ex5b.pos == {'L': None, 'S': None} and len(ex5b.stops) == 0
            and len(ex5b.violations) == 0 and not any('mismatch' in l[0] for l in xr5b.log)
        ),
    )
    print('E5:', json.dumps(res['E5'], ensure_ascii=False), flush=True)

    # ── E6：暫時性拒單重試 & 永久拒單 ──
    print('\n=== E6 拒單與冪等重試 ===', flush=True)
    xr6a, ex6a, _, inv6a, _, _, _, _ = drive(ev, dict(reject_every=7))
    r6a, s6a = compare_vs_bt(xr6a, ex6a, Rb)
    xr6b, ex6b, _, inv6b, _, _, _, _ = drive(ev, dict(reject_every=1))
    res['E6'] = dict(
        暫時拒單次數=ex6a.rejects,
        重試紀錄=sum(1 for l in xr6a.log if l[0] == 'retry'),
        差異筆數=len(r6a),
        錢包差=s6a['分腿錢包差'],
        成交筆次相同=bool(len(ex6a.fills) == len(ex4.fills)),
        不變量違反=inv6a,
        永久拒單_成交筆次=len(ex6b.fills),
        永久拒單_跳過數=len(xr6b.skips),
        永久拒單_錢包=ex6b.wallet,
        永久拒單_不變量違反=inv6b,
        通過=bool(
            not r6a and abs(s6a['分腿錢包差']) < 1e-6 and len(ex6a.fills) == len(ex4.fills) and inv6a == 0
            and len(ex6b.fills) == 0 and abs(ex6b.wallet - VC.CAP) < 1e-9 and inv6b == 0
        ),
    )
    print('E6:', json.dumps(res['E6'], ensure_ascii=False), flush=True)

    # ── E7：隨機重啟與對帳（含 ≥15 個雙腿同時持倉 L 合併狀態）──
    print('\n=== E7 隨機重啟與合併倉位對帳 ===', flush=True)
    pts_dual = rng.choice(dual_bars, size=min(18, len(dual_bars)), replace=False).tolist()
    pts_rand = rng.choice(np.arange(1, n_bars), size=12, replace=False).tolist()
    pts = set(pts_dual + pts_rand)
    xr7, ex7, iss7, inv7, _, _, _, _ = drive(ev, restart_at=pts)
    r7, s7 = compare_vs_bt(xr7, ex7, Rb)
    res['E7'] = dict(
        重啟總次數=len(pts),
        其中雙腿同時持多狀態=sum(1 for p in pts if p in set(dual_bars)),
        對帳問題數=len(iss7),
        差異筆數=len(r7),
        錢包差=s7['分腿錢包差'],
        不變量違反=inv7,
        通過=bool(not iss7 and not r7 and abs(s7['分腿錢包差']) < 1e-6 and inv7 == 0),
    )
    print('E7:', json.dumps(res['E7'], ensure_ascii=False), flush=True)

    # ── E8：重複事件與送單後當機重做 ──
    print('\n=== E8 重複事件與送單後當機重做 ===', flush=True)
    xr8a, ex8a, _, inv8a, _, _, _, _ = drive(ev, dup=True)
    r8a, s8a = compare_vs_bt(xr8a, ex8a, Rb)
    active_bars = [i for i in range(1, n_bars) if ev[0][i] in ev[5] or ev[0][i] in ev[6] or ev[0][i] in ev[7]]
    cp = set(rng.choice(active_bars, size=min(50, len(active_bars)), replace=False).tolist())
    xr8b, ex8b, _, inv8b, _, _, _, _ = drive(ev, crash_at=cp)
    r8b, s8b = compare_vs_bt(xr8b, ex8b, Rb)
    res['E8'] = dict(
        重複事件略過次數=sum(1 for l in xr8a.log if l[0] == 'dup_bar'),
        重複_差異筆數=len(r8a),
        重複_錢包差=s8a['分腿錢包差'],
        重複_成交筆次相同=bool(len(ex8a.fills) == len(ex4.fills)),
        當機重做次數=len(cp),
        當機_取回既有委託次數=sum(1 for l in xr8b.log if l[0] == 'found_existing'),
        當機_差異筆數=len(r8b),
        當機_錢包差=s8b['分腿錢包差'],
        當機_成交筆次相同=bool(len(ex8b.fills) == len(ex4.fills)),
        不變量違反=inv8a + inv8b,
        通過=bool(
            not r8a and not r8b and abs(s8a['分腿錢包差']) < 1e-6 and abs(s8b['分腿錢包差']) < 1e-6
            and len(ex8a.fills) == len(ex4.fills) and len(ex8b.fills) == len(ex4.fills) and inv8a + inv8b == 0
        ),
    )
    print('E8:', json.dumps(res['E8'], ensure_ascii=False), flush=True)

    # ── E1：指標時點因果（Q20W30 60 截點＋V92 TSMOM 遲滯帶 60 截點）──
    print('\n=== E1 指標時點因果截斷重算 ===', flush=True)
    full_vr = V.vol_rank(df)
    cuts_vr = sorted(rng.choice(np.arange(200 * 24, len(df)), 60, replace=False).tolist())
    bad_vr = 0
    for k in cuts_vr:
        v = V.vol_rank(df.iloc[:k + 1].reset_index(drop=True))[-1]
        f = full_vr[k]
        if not ((np.isnan(v) and np.isnan(f)) or abs(v - f) < 1e-9):
            bad_vr += 1

    t_close_1h = df['datetime'] - pd.Timedelta(hours=7)
    cand_tr = sig_core.index[sig_core.index >= pd.Timestamp('2021-01-01')]
    cuts_tr = rng.choice(len(cand_tr), size=60, replace=False)
    bad_tr = 0
    for ci in cuts_tr:
        tc = cand_tr[ci]
        sub_df = df[t_close_1h <= tc].reset_index(drop=True)
        part_sig = build_trend_sig_from_core(sub_df)
        if tc not in part_sig.index:
            bad_tr += 1
            continue
        a, b = sig_core.loc[tc], part_sig.loc[tc]
        if (pd.isna(a) != pd.isna(b)) or (not pd.isna(a) and abs(float(a) - float(b)) > 1e-10):
            bad_tr += 1
    res['E1'] = dict(Q20W30抽樣=60, Q20W30不一致=bad_vr, TSMOM抽樣=60, TSMOM不一致=bad_tr, 通過=bool(bad_vr == 0 and bad_tr == 0))
    print('E1:', json.dumps(res['E1'], ensure_ascii=False), flush=True)

    # ── E2：訊號引擎與參考帳本時點因果（40 截點）──
    print('\n=== E2 參考帳本＋多單訊號截斷重算 ===', flush=True)
    sim = A.build_sim()
    ind_full = V.B.eng.compute_indicators(df)
    okq_full = ~(full_vr < 20)
    ct = df['datetime'] - pd.Timedelta(hours=7)
    cuts2 = sorted(rng.choice(np.arange(len(df) - 50000, len(df) - 10), 40, replace=False).tolist())
    bad2 = 0
    chk_trades = 0
    chk_open = 0
    for k in cuts2:
        d2 = df.iloc[:k + 1].reset_index(drop=True)
        ind2 = V.B.eng.compute_indicators(d2)
        okq2 = ~(V.vol_rank(d2) < 20)
        b2 = A.ref_book(d2, ind2, sim, okq2)
        tcut = ct.iloc[k]
        f = book[book['t_out'] <= tcut].reset_index(drop=True)
        p = b2[b2['t_out'] <= tcut].reset_index(drop=True)
        # simulate_v14_detailed 僅輸出已平倉交易；因此 (1) 截點前全部已平倉交易須逐筆完全相同
        closed_same = p[['side', 't_in', 't_out', 'ep', 'xp', 'reason']].reset_index(drop=True).equals(
            f[['side', 't_in', 't_out', 'ep', 'xp', 'reason']].reset_index(drop=True)
        )
        # (2) 截點時仍在場的持倉（fo）：驗證截斷版在該進場 bar 的全部指標、突破、regime 與 Q20W30 gate 與全量完全相同
        fo = book[(book['t_in'] <= tcut) & (book['t_out'] > tcut)]
        ok_open = True
        for rr in fo.itertuples():
            chk_open += 1
            bi = int(rr.bar)
            if bool(okq2[bi]) != bool(okq_full[bi]):
                ok_open = False
            for col in ('pctile_L', 'pctile_S', 'slope'):
                va, vb = float(ind2[col][bi]), float(ind_full[col][bi])
                if not ((np.isnan(va) and np.isnan(vb)) or abs(va - vb) < 1e-10):
                    ok_open = False
            for col in ('brk_up', 'brk_dn', 'regime_block_l', 'regime_block_s'):
                if bool(ind2[col][bi]) != bool(ind_full[col][bi]):
                    ok_open = False
        if not (closed_same and ok_open):
            bad2 += 1
        chk_trades += len(f)
    res['E2'] = dict(抽樣截點=40, 不一致截點=bad2, 累計比對已平倉筆次=chk_trades, 截點持倉進場驗證筆次=chk_open, 通過=bool(bad2 == 0))
    print('E2:', json.dumps(res['E2'], ensure_ascii=False), flush=True)

    # ── 實盤實作細節對照：合併 walletBalance vs 分腿 ledger_wallet；以及「分離獨立子帳戶」對照 ──
    print('\n=== 實盤會計細節對照（合併 wallet vs 分腿 wallet；以及獨立子帳戶分離） ===', flush=True)
    xr_exw, ex_exw, _, inv_exw, _, _, eq_exw, _ = drive(ev, wallet_source='exchange')
    exw_net = round(float(eq_exw.iloc[-1] - VC.CAP), 1)
    # 獨立子帳戶對照：1,000U 跑 V77 短線逐倉 5x ＋ 500U 跑 V92 波段多單獨立子帳戶（合計同樣 1,500U）
    R_sub_base = R92.replay_v92(df, fund, base=book, base_mode=('risk', 0.03, 5.0), cap=1000.0, cross=False)
    R_sub_tr = R92.replay_v92(df, fund, base=None, sleeve=R92.mk_sleeve(sig_v92, g=0.90, band=VC.TREND_BAND, sizing='sqrt'), cap=500.0, cross=True)
    # 註：500U × 0.90 = 450U 起始基準名目，與 1,500U × 0.30 = 450U 完全等名目！
    eq_split = R_sub_base['acc']['equity'] + R_sub_tr['acc']['equity']
    pk_sp = np.maximum(eq_split.cummax(), 1500.0)
    ye_sp = eq_split.groupby(eq_split.index.year).last()
    yd_sp = ye_sp.diff(); yd_sp.iloc[0] = ye_sp.iloc[0] - 1500.0
    res['實盤會計與分離對照'] = dict(
        分腿帳本錢包淨利=round(float(eq4.iloc[-1] - VC.CAP), 1),
        直接用交易所合併錢包淨利=exw_net,
        錢包口徑差=round(exw_net - float(eq4.iloc[-1] - VC.CAP), 1),
        獨立子帳戶_1000短線加500多單_淨利=round(float(eq_split.iloc[-1] - 1500.0), 1),
        獨立子帳戶_逐年={int(k): round(float(v), 1) for k, v in yd_sp.items()},
        獨立子帳戶_MDD百分比=round(float(((pk_sp - eq_split) / pk_sp).max() * 100), 1),
        獨立子帳戶_最低權益=round(float(eq_split.min()), 1),
        獨立子帳戶_強平=int(R_sub_base['tr']['liq'].sum()) + int(R_sub_tr['liq_acct']),
    )
    print('實盤會計與分離對照:', json.dumps(res['實盤會計與分離對照'], ensure_ascii=False), flush=True)

    # ── E9：分鐘級成交延遲檢驗（全 6 年 15m ＋ 近 2 年 5m）與極端壓測 ──
    print('\n=== E9a 全 6 年 15 分 K 成交延遲重播（2021-01～2026-10） ===', flush=True)
    d15 = pd.read_csv(os.path.join(C.ROOT, 'data', 'ETHUSDT_15m_2020_2026.csv.gz'))
    e9_15m = [
        run_delay_test_subhour(df, fund, book, sig_core, d15, 0, '15m_D0（收盤基準）', delay_base=False, delay_trend=False),
        run_delay_test_subhour(df, fund, book, sig_core, d15, 0, '15m_F1（次根開盤≈T+數秒）', delay_base=True, delay_trend=True, use_next_open=True),
        run_delay_test_subhour(df, fund, book, sig_core, d15, 15, '15m_D15_僅多單腿延後15分', delay_base=False, delay_trend=True),
        run_delay_test_subhour(df, fund, book, sig_core, d15, 15, '15m_D15_雙腿同延後15分', delay_base=True, delay_trend=True),
    ]
    for r in e9_15m:
        print(' ', json.dumps(r, ensure_ascii=False), flush=True)

    print('\n=== E9b 近 2 年 5 分 K 成交延遲重播（2024-09-09～2026-09-07） ===', flush=True)
    d5 = pd.read_csv(os.path.join(C.ROOT, 'data', 'eth_5m_monthly_20260908', 'ETHUSDT_5m_full.csv'))
    w5_0 = pd.Timestamp('2024-09-09 00:00:00')
    w5_1 = pd.Timestamp('2026-09-07 23:00:00')
    e9_5m = [
        run_delay_test_subhour(df, fund, book, sig_core, d5, 0, '5m_D0（收盤基準）', delay_base=False, delay_trend=False, start=w5_0, end=w5_1),
        run_delay_test_subhour(df, fund, book, sig_core, d5, 5, '5m_D5_僅多單腿延後5分', delay_base=False, delay_trend=True, start=w5_0, end=w5_1),
        run_delay_test_subhour(df, fund, book, sig_core, d5, 5, '5m_D5_雙腿同延後5分', delay_base=True, delay_trend=True, start=w5_0, end=w5_1),
        run_delay_test_subhour(df, fund, book, sig_core, d5, 10, '5m_D10_雙腿同延後10分', delay_base=True, delay_trend=True, start=w5_0, end=w5_1),
        run_delay_test_subhour(df, fund, book, sig_core, d5, 15, '5m_D15_雙腿同延後15分', delay_base=True, delay_trend=True, start=w5_0, end=w5_1),
    ]
    for r in e9_5m:
        print(' ', json.dumps(r, ensure_ascii=False), flush=True)

    print('\n=== E9c 極端保守壓測（止損再差 50bp；每次成交 +5bp） ===', flush=True)
    bk_w = book.copy()
    m_sn = bk_w['reason'] == 'SN'
    bk_w.loc[m_sn, 'xp'] = np.where(bk_w.loc[m_sn, 'side'] == 'L', bk_w.loc[m_sn, 'xp'] * 0.995, bk_w.loc[m_sn, 'xp'] * 1.005)
    Rw = R92.replay_v92(df, fund, base=bk_w, base_mode=('risk', 0.03, 5.0), sleeve=R92.mk_sleeve(sig_v92, g=VC.TREND_G, band=VC.TREND_BAND, sizing='sqrt'), cross=True)
    bw = R89.brief('止損再差50bp', Rw)

    hc0 = E.HC
    E.HC = hc0 + 0.0005
    Rs = R92.replay_v92(df, fund, base=book, base_mode=('risk', 0.03, 5.0), sleeve=R92.mk_sleeve(sig_v92, g=VC.TREND_G, band=VC.TREND_BAND, sizing='sqrt'), cross=True)
    bs = R89.brief('每次成交+5bp', Rs)
    E.HC = hc0

    res['E9'] = dict(
        data_limit_note='本機無全 6 年 1 分 K，1 分 K 層級屬 DATA_LIMITED；本輪採全 6 年 15 分 K 與近 2 年 5 分 K 完整因果重播。',
        delay_15m_6y=e9_15m,
        delay_5m_2y=e9_5m,
        stress_stop_50bp=bw,
        stress_cost_5bp=bs,
    )
    print('  止損再差50bp:', json.dumps(bw, ensure_ascii=False), flush=True)
    print('  每次成交+5bp:', json.dumps(bs, ensure_ascii=False), flush=True)

    e_keys = ('E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8')
    all_pass = all(res[k]['通過'] for k in e_keys)
    res['判定'] = 'E1～E8 執行一致性全部通過（離線已驗證）' if all_pass else ('未通過：' + '、'.join(k for k in e_keys if not res[k]['通過']))
    with open(os.path.join(OUT, 'v93_verify.json'), 'w', encoding='utf-8') as f:
        json.dump(res, f, ensure_ascii=False, indent=2, default=str)
    pd.DataFrame(e9_15m + e9_5m).to_csv(os.path.join(OUT, 'v93_delay_sensitivity.csv'), index=False)

    print('\n=== FINAL V93 VERDICT ===', flush=True)
    print(res['判定'], {k: res[k]['通過'] for k in e_keys}, flush=True)
