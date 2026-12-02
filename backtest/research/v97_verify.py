"""V97 完整驗證腳本：V96 獨立逐事件執行一致性稽核（E1～E8）與 15m/5m 盤中止損＋成交延遲檢驗（E9）。
事前登記：doc/research_results/v97/v97_plan.md（commit 4f48014）。
用法：.venv\\Scripts\\python.exe backtest/research/v97_verify.py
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
import v92_run as R92
import v94_run as R94
import v96_run as R96
import v97_core as VC
import v97_exec as VX

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v97')
os.makedirs(OUT, exist_ok=True)
rng = np.random.default_rng(97)


def build_trend_sig_from_core(df):
    """完全使用獨立純函式 v97_core.compute_trend_wvol_step 逐日遞迴產生訊號（與 v94/v96 獨立互驗）。"""
    dc = R89.build_daily_close(df, offset_h=0)
    vals = dc.values
    idx = dc.index
    in_pos = False
    out = np.full(len(vals), np.nan, dtype=float)
    hist = []
    for i in range(len(vals)):
        hist.append(float(vals[i]))
        in_pos, wv = VC.compute_trend_wvol_step(hist, in_pos)
        if wv is not None:
            out[i] = wv
    return pd.Series(out, index=idx)


def build_events(df, fund, book, trend_sig, start=E.W0, end=E.W1):
    px = C.close_utc(df)
    px = px[(px.index >= start - pd.Timedelta(hours=1)) & (px.index <= end)]
    idx = px.index
    ct = pd.DatetimeIndex((df['datetime'] - pd.Timedelta(hours=7)).values)
    ohl = pd.DataFrame(dict(o=df['open'].values, h=df['high'].values, l=df['low'].values), index=ct).reindex(idx)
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
    return idx, px.values, ohl['o'].values, ohl['h'].values, ohl['l'].values, fr, ent, ext, tr_act


def drive(ev, ex_kw=None, restart_at=(), dup=False, crash_at=(), wallet_source='ledger'):
    idx, c, op_px, hi, lo, fr, ent, ext, tr_act = ev
    ex = VX.HedgeSimExchangeV97(VC.CAP, **(ex_kw or {}))
    xr = VX.DualLegExecutorV97(ex, wallet_source=wallet_source)
    issues = []
    inv = 0
    naked_trend_hours = 0
    dual_stop_hours = 0
    eq_diff_max = 0.0
    wal_series = []
    eq_series = []
    dual_long_bars = []

    for i in range(1, len(idx)):
        t = idx[i]
        ts = t.isoformat()
        exits = ext.get(t, [])
        entries = ent.get(t, [])
        twv = tr_act.get(t, None)
        final = (i == len(idx) - 1)

        if i in restart_at:
            xr = VX.DualLegExecutorV97.restore(ex, xr.dump(), strict=True, wallet_source=wallet_source)
            issues += xr.reconcile_issues

        blob = xr.dump() if i in crash_at else None

        # 交易所端：資金費與全倉強平檢查
        if fr[i] != 0.0:
            ex.funding(float(fr[i]), float(c[i]))
        ex.check_cross_liq(float(c[i]), float(hi[i]), float(lo[i]))

        # 交易所端：短線腿指定數量 SafeNet 保護止損觸發
        base_reps = {}
        for d in exits:
            if d['reason'] == 'SN' and str(d['ref']) in xr.base_open:
                o = xr.base_open[str(d['ref'])]
                base_reps[d['ref']] = ex.trigger_stop('base', o['side'], float(d['xp']), float(o['cn']))

        # 交易所端：波段多腿三層盤中硬止損觸發（獨立於短線腿，嚴格只平波段腿數量）
        trend_rep = None
        st_tr = ex.stops.get(('trend', 'L'))
        if st_tr is not None and xr.trend_open is not None:
            if float(lo[i]) <= st_tr['px']:
                xp_tr = min(float(op_px[i]), float(st_tr['px']))
                trend_rep = ex.trigger_stop('trend', 'L', xp_tr)

        xr.on_bar(
            ts, float(c[i]), float(op_px[i]), float(lo[i]), float(fr[i]),
            exits, entries, trend_wv=twv,
            base_stop_reports=base_reps, trend_stop_report=trend_rep, final=final,
        )

        if blob is not None:
            prev_log = xr.log
            xr = VX.DualLegExecutorV97.restore(ex, blob, strict=False, wallet_source=wallet_source)
            xr.log = prev_log
            xr.on_bar(
                ts, float(c[i]), float(op_px[i]), float(lo[i]), float(fr[i]),
                exits, entries, trend_wv=twv,
                base_stop_reports=base_reps, trend_stop_report=trend_rep, final=final,
            )

        if dup:
            xr.on_bar(
                ts, float(c[i]), float(op_px[i]), float(lo[i]), float(fr[i]),
                exits, entries, trend_wv=twv,
                base_stop_reports=base_reps, trend_stop_report=trend_rep, final=final,
            )

        # 不變量檢核（全 51,120 小時逐根硬驗）
        for side in ('L', 'S'):
            loc_q = sum(o['q'] for o in xr.base_open.values() if o['side'] == side)
            if side == 'L' and xr.trend_open is not None:
                loc_q = round(loc_q + xr.trend_open['q'], 6)
            rem = ex.pos[side]
            rem_q = rem['q'] if rem is not None else 0.0
            if abs(loc_q - rem_q) > 1e-6:
                inv += 1

        # 檢核所有交易所保護止損單皆為 reduceOnly=True & closePosition=False 且數量/價位一致
        for slot, st_rec in ex.stops.items():
            if not st_rec['reduceOnly'] or st_rec['closePosition']:
                inv += 1

        has_base_l = any(o['side'] == 'L' for o in xr.base_open.values())
        has_trend_l = (xr.trend_open is not None)
        if has_base_l and has_trend_l:
            dual_long_bars.append(i)
            if ('base', 'L') in ex.stops and ('trend', 'L') in ex.stops:
                dual_stop_hours += 1
            else:
                inv += 1

        if has_trend_l:
            st_now = ex.stops.get(('trend', 'L'))
            if st_now is None:
                naked_trend_hours += 1
                inv += 1
            else:
                if abs(st_now['qty'] - xr.trend_open['q']) > 1e-6 or abs(st_now['px'] - xr.trend_open['stop_px']) > 1e-9:
                    inv += 1

        if ex.violations:
            inv += len(ex.violations)

        eq_ex = ex.equity(float(c[i]))
        eq_loc = xr._local_equity(float(c[i]))
        eq_diff_max = max(eq_diff_max, abs(eq_ex - eq_loc))
        if abs(eq_ex - eq_loc) > 1e-5:
            inv += 1

        wal_series.append(xr.ledger_wallet)
        eq_series.append(eq_ex)

    s_idx = idx[1:]
    return (
        xr, ex, issues, inv, eq_diff_max,
        pd.Series(wal_series, index=s_idx),
        pd.Series(eq_series, index=s_idx),
        dual_long_bars,
        dual_stop_hours,
        naked_trend_hours,
    )


def compare_vs_bt(xr, ex, Rb):
    b = Rb['tr'].sort_values(['t_out', 't_in', 'leg', 'side']).reset_index(drop=True)
    a = pd.DataFrame(xr.closed)
    a['t_in'] = pd.to_datetime(a['t_in'])
    a['t_out'] = pd.to_datetime(a['t_out'])
    a = a.sort_values(['t_out', 't_in', 'leg', 'side']).reset_index(drop=True)
    rows = []
    if len(a) != len(b):
        rows.append(dict(idx=-1, 差異=f'筆數不同({len(b)}/{len(a)})'))
    else:
        for i in range(len(b)):
            rb, ra = b.iloc[i], a.iloc[i]
            d = []
            for k in ('leg', 'side', 'reason'):
                if str(rb[k]) != str(ra[k]):
                    d.append(f"{k}({rb[k]}/{ra[k]})")
            for k in ('t_in', 't_out'):
                if pd.Timestamp(rb[k]) != pd.Timestamp(ra[k]):
                    d.append(f"{k}({rb[k]}/{ra[k]})")
            for k in ('ep', 'xp', 'ntl', 'maxntl', 'gross', 'cost', 'fund', 'net'):
                if abs(float(rb[k]) - float(ra[k])) > 1e-4:
                    d.append(f"{k}({float(rb[k]):.4f}/{float(ra[k]):.4f})")
            if int(rb['nfill']) != int(ra['nfill']):
                d.append(f"nfill({rb['nfill']}/{ra['nfill']})")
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
    )


def run_subhour_v96(df_1h, fund, book, trend_sig, sub_df, delay_min, label,
                    delay_base=True, delay_trend=True, use_next_open=False,
                    intrabar_stop=False, start=E.W0, end=E.W1):
    """用 15m 或 5m K 線對 V96 做完整因果延遲與盤中子 K 線止損路徑重播。"""
    t_open_utc = pd.to_datetime(sub_df['datetime']) - pd.Timedelta(hours=8)
    s_idx = pd.DatetimeIndex(t_open_utc)
    sub_o = pd.Series(sub_df['open'].values, index=s_idx)
    sub_h = pd.Series(sub_df['high'].values, index=s_idx)
    sub_l = pd.Series(sub_df['low'].values, index=s_idx)
    sub_c = pd.Series(sub_df['close'].values, index=s_idx)
    bar_min = int((s_idx[1] - s_idx[0]).total_seconds() // 60)
    steps_per_hr = 60 // bar_min

    # 預先索引每小時內的子 K 線切片（加速 50 倍）
    o_map = sub_o.to_dict()
    h_map = sub_h.to_dict()
    l_map = sub_l.to_dict()
    c_map = sub_c.to_dict()

    def fill_price(t_utc, orig_px):
        if use_next_open:
            return float(o_map.get(t_utc, orig_px))
        if delay_min == 0:
            return float(orig_px)
        target_open = t_utc + pd.Timedelta(minutes=delay_min - bar_min)
        return float(c_map.get(target_open, orig_px))

    def wait_extremes(t_utc):
        if delay_min == 0 or use_next_open:
            return None, None
        hi_v, lo_v = -1e18, 1e18
        cur = t_utc
        stop_t = t_utc + pd.Timedelta(minutes=delay_min)
        found = False
        while cur < stop_t:
            if cur in h_map:
                hi_v = max(hi_v, float(h_map[cur]))
                lo_v = min(lo_v, float(l_map[cur]))
                found = True
            cur += pd.Timedelta(minutes=bar_min)
        return (hi_v, lo_v) if found else (None, None)

    def intrabar_trend_stop_fill(t_close_utc, stop_px, fallback_open):
        """檢查 [t_close_utc - 1h, t_close_utc) 內每一根 15m/5m K 線，找第一根 low <= stop_px 的真實成交價。"""
        cur = t_close_utc - pd.Timedelta(hours=1)
        for _ in range(steps_per_hr):
            lv = l_map.get(cur)
            if lv is not None and lv <= stop_px:
                ov = float(o_map[cur])
                return True, min(ov, stop_px)
            cur += pd.Timedelta(minutes=bar_min)
        return False, min(fallback_open, stop_px)

    # 1. 短線腿成交價延遲調整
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
            sg = 1.0 if side == 'L' else -1.0
            base_slip_bps.append(sg * (ep_new - ep0) / ep0 * 1e4)
            bk.at[i, 'ep'] = ep_new
            if rsn != 'SN':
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

    # 2. 逐小時重播（支援波段多腿開倉/加碼/出場延遲＋逐子K線盤中止損）
    px = C.close_utc(df_1h)
    px = px[(px.index >= start - pd.Timedelta(hours=1)) & (px.index <= end)]
    idx = px.index
    c_arr = px.values
    ct = pd.DatetimeIndex((df_1h['datetime'] - pd.Timedelta(hours=7)).values)
    ohl = pd.DataFrame(dict(o=df_1h['open'].values, h=df_1h['high'].values, l=df_1h['low'].values), index=ct).reindex(idx)
    o_arr = ohl['o'].values
    h_arr = ohl['h'].values
    l_arr = ohl['l'].values
    fr = fund.reindex(idx).fillna(0.0).values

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

    ex = VX.HedgeSimExchangeV97(VC.CAP)
    xr = VX.DualLegExecutorV97(ex, wallet_source='ledger')
    eq_list = []
    trend_slip_bps = []
    stop_diff_bps = []
    intrabar_hits = 0

    for i in range(1, len(idx)):
        t = idx[i]
        ts = t.isoformat()
        mark = float(c_arr[i])
        exits = ext.get(t, [])
        entries = ent.get(t, [])
        twv = tr_act.get(t, None)
        final = (i == len(idx) - 1)

        if fr[i] != 0.0:
            ex.funding(float(fr[i]), mark)
        ex.check_cross_liq(mark, float(h_arr[i]), float(l_arr[i]))

        base_reps = {}
        for d in exits:
            if d['reason'] == 'SN' and str(d['ref']) in xr.base_open:
                o = xr.base_open[str(d['ref'])]
                base_reps[d['ref']] = ex.trigger_stop('base', o['side'], float(d['xp']), float(o['cn']))

        # 波段多腿止損檢查：intrabar_stop 用真實 15m/5m 子 K 線逐根判斷，否則用 1h low
        trend_rep = None
        st_tr = ex.stops.get(('trend', 'L'))
        if st_tr is not None and xr.trend_open is not None:
            if intrabar_stop:
                hit, xp_sub = intrabar_trend_stop_fill(t, st_tr['px'], float(o_arr[i]))
                if hit:
                    intrabar_hits += 1
                    xp_1h = min(float(o_arr[i]), float(st_tr['px']))
                    stop_diff_bps.append((xp_sub - xp_1h) / xp_1h * 1e4)
                    trend_rep = ex.trigger_stop('trend', 'L', xp_sub)
            elif float(l_arr[i]) <= st_tr['px']:
                xp_1h = min(float(o_arr[i]), float(st_tr['px']))
                trend_rep = ex.trigger_stop('trend', 'L', xp_1h)

        # 若波段多腿套用成交延遲，將本根 mark 替換為延遲成交價（僅影響市價開倉／加碼／平倉，不改變資金費與權益盯市）
        exec_px = fill_price(t, mark) if (delay_trend and (delay_min > 0 or use_next_open)) else mark
        if delay_trend and (delay_min > 0 or use_next_open) and (twv is not None or xr.trend_open is not None):
            # 只有真的會動作時才記錄滑價，為簡潔直接用 exec_px 呼叫 on_bar，並在開/加/平時使用 exec_px
            pass

        # 記錄延遲前後實際成交價：為精準，我們讓 on_bar 的 mark 在有延遲時僅於波段動作價使用 exec_px
        # 方法：先以標準 mark 決定是否觸發加碼（決策仍在整點 T 收盤作出！），成交價才用 exec_px！
        if delay_trend and (delay_min > 0 or use_next_open):
            # 暫存執行前成交數
            n_before = len(ex.fills)
            # 先執行資金費、短線平倉、波段止損、日線訊號、加碼（決策用 mark，成交用 exec_px）
            # 直接在這裡乾淨處理以確保 100% 因果（決策看整點收盤 mark，成交看 T+delay）
            if fr[i] != 0.0:
                for o in xr.base_open.values():
                    sg = 1.0 if o['side'] == 'L' else -1.0
                    pay = sg * float(fr[i]) * o['q'] * mark
                    o['fund'] += pay
                    xr.ledger_wallet -= pay
                if xr.trend_open is not None:
                    pay = float(fr[i]) * xr.trend_open['q'] * mark
                    xr.trend_open['fund'] += pay
                    xr.ledger_wallet -= pay

            # 短線平倉
            for d in exits:
                k = str(d['ref'])
                if k not in xr.base_open:
                    continue
                o = xr.base_open[k]
                if d['reason'] == 'SN' and d['ref'] in base_reps and base_reps[d['ref']] is not None:
                    xp = float(base_reps[d['ref']]['px'])
                else:
                    ex.cancel_stop('base', o['side'])
                    reps = xr._send_market(f"BX-{ts}-{k}", o['side'], -o['q'], float(d['xp']), reduce=True, fee_ntl=o['cn'])
                    _, xp = xr._agg_fills(reps)
                sg = 1.0 if o['side'] == 'L' else -1.0
                cost = VC.HC * o['cn']
                gross = sg * o['q'] * (xp - o['avg'])
                o['cost'] += cost
                xr.ledger_wallet += gross - cost
                xr.closed.append(dict(leg='base', side=o['side'], t_in=o['t_in'], t_out=ts, net=gross - o['cost'] - o['fund']))
                del xr.base_open[k]

            stopped_this_bar = False
            if trend_rep is not None and xr.trend_open is not None:
                o = xr.trend_open
                xp = float(trend_rep['px'])
                cost = VC.HC * o['q'] * xp
                gross = o['q'] * (xp - o['avg'])
                o['cost'] += cost
                xr.ledger_wallet += gross - cost
                xr.closed.append(dict(leg='trend', side='L', t_in=o['t_in'], t_out=ts, net=gross - o['cost'] - o['fund']))
                xr.trend_open = None
                xr.stopped_lock = True
                stopped_this_bar = True

            if twv is not None:
                v = 1 if twv > 0 else 0
                if v == 0:
                    xr.stopped_lock = False
                    if xr.trend_open is not None:
                        o = xr.trend_open
                        ex.cancel_stop('trend', 'L')
                        reps = xr._send_market(f"TX-{ts}-{o['id']}", 'L', -o['q'], exec_px, reduce=True)
                        fq, xp = xr._agg_fills(reps)
                        if fq > 0:
                            trend_slip_bps.append((mark - xp) / mark * 1e4)  # 賣低=正(不利)
                            cost = VC.HC * o['q'] * xp
                            gross = o['q'] * (xp - o['avg'])
                            o['cost'] += cost
                            xr.ledger_wallet += gross - cost
                            xr.closed.append(dict(leg='trend', side='L', t_in=o['t_in'], t_out=ts, net=gross - o['cost'] - o['fund']))
                            xr.trend_open = None
                elif v > 0 and xr.trend_open is None and (not xr.stopped_lock):
                    eq = xr._local_equity(mark)
                    q = VC.trend_init_qty(eq, float(twv), exec_px)
                    ok, _, _ = VC.check_open_order(q, exec_px, eq, xr._used_margin())
                    if ok:
                        reps = xr._send_market(f"TO-{ts}", 'L', q, exec_px, reduce=False)
                        fq, ap = xr._agg_fills(reps)
                        if fq > 0:
                            trend_slip_bps.append((ap - mark) / mark * 1e4)  # 買高=正(不利)
                            xr.tid += 1
                            ntl = fq * ap
                            cost = VC.HC * ntl
                            xr.ledger_wallet -= cost
                            st0 = VC.trend_initial_stop(ap)
                            xr._send_stop(f"TS-{ts}-{xr.tid}-L0", 'trend', 'L', st0, fq, replace=False)
                            xr.trend_open = dict(id=xr.tid, t_in=ts, q=fq, q0=fq, avg=ap, ep=ap, ntl=ntl, maxntl=ntl, mg=ntl / VC.LEV, cost=cost, fund=0.0, gross=0.0, nfill=1, layer=0, peak_c=ap, stop_px=st0, stop_is_trail=False)

            if (not stopped_this_bar) and xr.trend_open is not None:
                o = xr.trend_open
                if mark > o['peak_c']:
                    o['peak_c'] = mark
                eq = xr._local_equity(mark)
                free = eq - xr._used_margin()
                # 決策依整點收盤 mark，成交依延遲價 exec_px
                tgt_layer, dq = VC.check_pyramid_add(o['layer'], o['ep'], o['q0'], mark, free)
                qty_changed = False
                if dq > 0 and tgt_layer > o['layer']:
                    # 確保以 exec_px 計可用保證金足夠
                    max_q = VC.floor_qty(max(0.0, free * VC.LEV / exec_px))
                    dq = min(dq, max_q)
                    if dq * exec_px >= VC.MIN_NTL - 1e-9:
                        reps = xr._send_market(f"TA-{ts}-{o['id']}-L{tgt_layer}", 'L', dq, exec_px, reduce=False)
                        fq, ap = xr._agg_fills(reps)
                        if fq > 0:
                            trend_slip_bps.append((ap - mark) / mark * 1e4)
                            cost = VC.HC * fq * ap
                            xr.ledger_wallet -= cost
                            o['cost'] += cost
                            new_q = round(o['q'] + fq, 6)
                            o['avg'] = (o['avg'] * o['q'] + ap * fq) / new_q
                            o['q'] = new_q
                            o['mg'] = o['q'] * o['avg'] / VC.LEV
                            o['nfill'] += 1
                            o['layer'] = tgt_layer
                            qty_changed = True
                if o['layer'] >= 1:
                    new_stop, new_is_trail = VC.compute_pyramid_stop(o['layer'], o['ep'], o['peak_c'], o['stop_px'], o['stop_is_trail'])
                    if qty_changed or abs(new_stop - o['stop_px']) > 1e-12:
                        o['stop_px'] = new_stop
                        o['stop_is_trail'] = new_is_trail
                        xr._send_stop(f"TS-{ts}-{o['id']}-L{o['layer']}-{round(new_stop, 4)}", 'trend', 'L', new_stop, o['q'], replace=True)

            # 短線開倉
            for d in entries:
                k = str(d['ref'])
                side, ep, snm = d['side'], float(d['ep']), float(d['snm'])
                q = VC.base_order_qty(xr._risk_wallet(), side, ep, snm)
                eq = xr._local_equity(mark)
                ok, _, _ = VC.check_open_order(q, ep, eq, xr._used_margin())
                if not ok:
                    continue
                reps = xr._send_market(f"BO-{ts}-{k}", side, q, ep, reduce=False)
                fq, ap = xr._agg_fills(reps)
                if fq <= 0:
                    continue
                xr.tid += 1
                ntl = fq * ap
                cost = VC.HC * ntl
                xr.ledger_wallet -= cost
                spx = VC.base_stop_price(side, ap, snm)
                xr._send_stop(f"BS-{ts}-{k}", 'base', side, spx, fq, replace=False)
                xr.base_open[k] = dict(id=xr.tid, side=side, t_in=ts, q=fq, avg=ap, ep=ap, ntl=ntl, maxntl=ntl, cn=ntl, mg=ntl / VC.LEV, cost=cost, fund=0.0, gross=0.0, nfill=1, stop_px=spx)

            if final:
                for k in list(xr.base_open.keys()):
                    o = xr.base_open[k]
                    ex.cancel_stop('base', o['side'])
                    reps = xr._send_market(f"BF-{ts}-{k}", o['side'], -o['q'], mark, reduce=True, fee_ntl=o['cn'])
                    fq, xp = xr._agg_fills(reps)
                    if fq > 0:
                        sg = 1.0 if o['side'] == 'L' else -1.0
                        cost = VC.HC * o['cn']
                        gross = sg * o['q'] * (xp - o['avg'])
                        xr.ledger_wallet += gross - cost
                        xr.closed.append(dict(leg='base', side=o['side'], t_in=o['t_in'], t_out=ts, net=gross - o['cost'] - cost - o['fund']))
                        del xr.base_open[k]
                if xr.trend_open is not None:
                    o = xr.trend_open
                    ex.cancel_stop('trend', 'L')
                    reps = xr._send_market(f"TF-{ts}-{o['id']}", 'L', -o['q'], mark, reduce=True)
                    fq, xp = xr._agg_fills(reps)
                    if fq > 0:
                        cost = VC.HC * o['q'] * xp
                        gross = o['q'] * (xp - o['avg'])
                        xr.ledger_wallet += gross - cost
                        xr.closed.append(dict(leg='trend', side='L', t_in=o['t_in'], t_out=ts, net=gross - o['cost'] - cost - o['fund']))
                        xr.trend_open = None
            xr.last_bar = ts
        else:
            xr.on_bar(
                ts, mark, float(o_arr[i]), float(l_arr[i]), float(fr[i]),
                exits, entries, trend_wv=twv,
                base_stop_reports=base_reps, trend_stop_report=trend_rep, final=final,
            )

        eq_list.append(ex.equity(mark))

    eq_s = pd.Series(eq_list, index=idx[1:])
    pk = np.maximum(eq_s.cummax(), VC.CAP)
    mdd_pct = float(((pk - eq_s) / pk).max() * 100)
    ye = eq_s.groupby(eq_s.index.year).last()
    yd = ye.diff()
    yd.iloc[0] = ye.iloc[0] - VC.CAP
    cdf = pd.DataFrame(xr.closed)
    tr_net = float(cdf[cdf['leg'] == 'trend']['net'].sum()) if len(cdf) else 0.0
    bs_net = float(cdf[cdf['leg'] == 'base']['net'].sum()) if len(cdf) else 0.0
    return dict(
        情境=label,
        總淨利=round(float(eq_s.iloc[-1] - VC.CAP), 1),
        短線腿淨=round(bs_net, 1),
        波段腿淨=round(tr_net, 1),
        MDD百分比=round(mdd_pct, 1),
        最低權益=round(float(eq_s.min()), 1),
        逐年={int(k): round(float(v), 1) for k, v in yd.items()},
        全正年=bool(all(v > 0 for v in yd.values)),
        強平=ex.liq_events,
        違規=len(ex.violations),
        等待期止損改判=wait_stop_hits,
        短線均滑點bp=round(float(np.mean(base_slip_bps)), 2) if base_slip_bps else 0.0,
        波段均滑點bp=round(float(np.mean(trend_slip_bps)), 2) if trend_slip_bps else 0.0,
        子K盤中止損觸發數=intrabar_hits,
        子K止損與1h均差bp=round(float(np.mean(stop_diff_bps)), 2) if stop_diff_bps else 0.0,
    )


if __name__ == '__main__':
    print('=== 0. 載入資料與建立 V96 基準回測 ===', flush=True)
    X = R89.setup('2026-11-01')
    df, fund, book = X['df'], X['fund'], X['q20']
    sig_v96 = R94.tsmom_hysteresis_wvol(df, Ls=VC.TREND_LS, enter_s=VC.TREND_ENTER_S, exit_s=VC.TREND_EXIT_S, target_vol=VC.TREND_TARGET_VOL)
    sig_core = build_trend_sig_from_core(df)
    sig_diff = (sig_v96 - sig_core).abs().dropna()
    print(f"獨立 v97_core vs v94/v96 訊號最大差: {float(sig_diff.max()) if len(sig_diff) else 0.0:.2e}", flush=True)

    Rb = R96.replay_v96(df, fund, base=book, base_mode=('risk', 0.03, 5.0), sleeve=R96.mk_v96_sleeve(sig_v96, R96.MAIN_CFG), cross=True)
    ev = build_events(df, fund, book, sig_core)
    n_bars = len(ev[0])
    res = {}

    # ── E3 & E4：正常逐事件執行對帳 ＋ 雙多腿合併與雙獨立 reduceOnly 止損驗證 ──
    print('\n=== E3 & E4 正常逐事件執行對帳與雙多腿獨立止損隔離 ===', flush=True)
    xr4, ex4, iss4, inv4, eqd4, wal4, eq4, dual_bars, dual_stop_hrs, naked_hrs = drive(ev)
    r4, s4 = compare_vs_bt(xr4, ex4, Rb)
    max_hr_eq_diff = float((eq4 - Rb['acc']['equity']).abs().max())
    max_hr_wal_diff = float((wal4 - Rb['acc']['wallet']).abs().max())
    res['E3'] = dict(
        **s4,
        逐小時權益最大差=round(max_hr_eq_diff, 8),
        逐小時錢包最大差=round(max_hr_wal_diff, 8),
        前3筆差異=r4[:3],
        通過=bool(
            len(r4) == 0 and abs(s4['分腿錢包差']) < 1e-6 and abs(s4['交易所期末錢包差']) < 1e-6
            and max_hr_eq_diff < 1e-5 and max_hr_wal_diff < 1e-5 and s4['委託違規'] == 0 and s4['強平事件'] == 0
        ),
    )
    res['E4'] = dict(
        雙腿同時持多小時數=len(dual_bars),
        雙多腿雙止損並存小時數=dual_stop_hrs,
        波段持倉裸奔無止損小時數=naked_hrs,
        止損初次掛單次數=ex4.stop_places,
        止損動態改單次數=ex4.stop_replaces,
        止損觸發平倉次數=ex4.stop_triggers,
        交易所不變量違反=inv4,
        交易所委託違規=len(ex4.violations),
        權益最大偏差=round(eqd4, 8),
        通過=bool(inv4 == 0 and len(ex4.violations) == 0 and naked_hrs == 0 and dual_stop_hrs == len(dual_bars) and eqd4 < 1e-5),
    )
    print('E3:', json.dumps(res['E3'], ensure_ascii=False), flush=True)
    print('E4:', json.dumps(res['E4'], ensure_ascii=False), flush=True)

    # ── E5：拆單部分成交（隨機 2～4 筆含 ±1bp 價差） ──
    print('\n=== E5 拆單部分成交 ===', flush=True)
    xr5, ex5, _, inv5, eqd5, _, eq5, _, _, naked5 = drive(ev, dict(partial_spec=dict(min_parts=2, max_parts=4, slip_bp=1.0), seed=9705))
    res['E5'] = dict(
        標準成交筆數=len(ex4.fills),
        拆單成交筆數=len(ex5.fills),
        拆單期末淨利=round(float(eq5.iloc[-1] - VC.CAP), 2),
        基準期末淨利=round(float(eq4.iloc[-1] - VC.CAP), 2),
        不變量違反=inv5,
        裸奔小時=naked5,
        委託違規=len(ex5.violations),
        權益最大偏差=round(eqd5, 8),
        通過=bool(inv5 == 0 and naked5 == 0 and len(ex5.violations) == 0 and eqd5 < 1e-5 and len(ex5.fills) > len(ex4.fills)),
    )
    print('E5:', json.dumps(res['E5'], ensure_ascii=False), flush=True)

    # ── E6：暫時拒單冪等重試（含加碼與改單）＋永久拒單 ──
    print('\n=== E6 拒單與冪等重試 ===', flush=True)
    xr6a, ex6a, _, inv6a, _, _, _, _, _, naked6a = drive(ev, dict(reject_every=7))
    r6a, s6a = compare_vs_bt(xr6a, ex6a, Rb)
    xr6b, ex6b, _, inv6b, _, _, _, _, _, _ = drive(ev, dict(reject_every=1))
    res['E6'] = dict(
        暫時拒單次數=ex6a.rejects,
        市價重試次數=sum(1 for l in xr6a.log if l[0] == 'retry'),
        止損掛改單重試次數=sum(1 for l in xr6a.log if l[0] == 'retry_stop'),
        差異筆數=len(r6a),
        錢包差=s6a['分腿錢包差'],
        成交筆次相同=bool(len(ex6a.fills) == len(ex4.fills)),
        不變量違反=inv6a,
        裸奔小時=naked6a,
        永久拒單_成交筆次=len(ex6b.fills),
        永久拒單_錢包=ex6b.wallet,
        永久拒單_不變量違反=inv6b,
        通過=bool(
            not r6a and abs(s6a['分腿錢包差']) < 1e-6 and len(ex6a.fills) == len(ex4.fills)
            and inv6a == 0 and naked6a == 0 and len(ex6b.fills) == 0
            and abs(ex6b.wallet - VC.CAP) < 1e-9 and inv6b == 0
        ),
    )
    print('E6:', json.dumps(res['E6'], ensure_ascii=False), flush=True)

    # ── E7：隨機重啟與雙止損合併倉位對帳 ──
    print('\n=== E7 隨機重啟與合併倉位雙止損對帳 ===', flush=True)
    pts_dual = rng.choice(dual_bars, size=min(18, len(dual_bars)), replace=False).tolist()
    pts_rand = rng.choice(np.arange(1, n_bars), size=12, replace=False).tolist()
    pts = set(pts_dual + pts_rand)
    xr7, ex7, iss7, inv7, _, _, _, _, _, naked7 = drive(ev, restart_at=pts)
    r7, s7 = compare_vs_bt(xr7, ex7, Rb)
    res['E7'] = dict(
        重啟總次數=len(pts),
        其中雙腿同時持多並掛雙止損=sum(1 for p in pts if p in set(dual_bars)),
        對帳問題數=len(iss7),
        差異筆數=len(r7),
        錢包差=s7['分腿錢包差'],
        不變量違反=inv7,
        裸奔小時=naked7,
        通過=bool(not iss7 and not r7 and abs(s7['分腿錢包差']) < 1e-6 and inv7 == 0 and naked7 == 0),
    )
    print('E7:', json.dumps(res['E7'], ensure_ascii=False), flush=True)

    # ── E8：重複事件與送單／加碼／改單中當機重做 ──
    print('\n=== E8 重複事件與下單中當機重做 ===', flush=True)
    xr8a, ex8a, _, inv8a, _, _, _, _, _, naked8a = drive(ev, dup=True)
    r8a, s8a = compare_vs_bt(xr8a, ex8a, Rb)
    # 選出確實發生真實市價開倉／加碼／平倉之活躍小時（含波段金字塔加碼小時）
    fill_ts_set = set(pd.to_datetime(Rb['fills']['t']))
    active_bars = [i for i in range(1, n_bars) if ev[0][i] in fill_ts_set]
    cp = set(rng.choice(active_bars, size=min(50, len(active_bars)), replace=False).tolist())
    xr8b, ex8b, _, inv8b, _, _, _, _, _, naked8b = drive(ev, crash_at=cp)
    r8b, s8b = compare_vs_bt(xr8b, ex8b, Rb)
    res['E8'] = dict(
        重複事件略過次數=sum(1 for l in xr8a.log if l[0] == 'dup_bar'),
        重複_差異筆數=len(r8a),
        重複_錢包差=s8a['分腿錢包差'],
        重複_成交筆次相同=bool(len(ex8a.fills) == len(ex4.fills)),
        當機重做次數=len(cp),
        當機_取回既有市價單=sum(1 for l in xr8b.log if l[0] == 'found_existing'),
        當機_取回既有止損單=sum(1 for l in xr8b.log if l[0] == 'found_existing_stop'),
        當機_差異筆數=len(r8b),
        當機_錢包差=s8b['分腿錢包差'],
        當機_成交筆次相同=bool(len(ex8b.fills) == len(ex4.fills)),
        不變量違反=inv8a + inv8b,
        裸奔小時=naked8a + naked8b,
        通過=bool(
            not r8a and not r8b and abs(s8a['分腿錢包差']) < 1e-6 and abs(s8b['分腿錢包差']) < 1e-6
            and len(ex8a.fills) == len(ex4.fills) and len(ex8b.fills) == len(ex4.fills)
            and inv8a + inv8b == 0 and naked8a + naked8b == 0
        ),
    )
    print('E8:', json.dumps(res['E8'], ensure_ascii=False), flush=True)

    # ── E1：指標時點因果（Q20W30 60 截點＋v97_core TSMOM+w_vol 60 截點） ──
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

    # ── E2：短線參考帳本時點因果（40 截點） ──
    print('\n=== E2 短線參考帳本時點因果 ===', flush=True)
    sim = A.build_sim()
    ind_full = V.B.eng.compute_indicators(df)
    okq_full = ~(full_vr < 20)
    ct = df['datetime'] - pd.Timedelta(hours=7)
    cuts2 = sorted(rng.choice(np.arange(len(df) - 50000, len(df) - 10), 40, replace=False).tolist())
    bad2, chk_trades, chk_open = 0, 0, 0
    for k in cuts2:
        d2 = df.iloc[:k + 1].reset_index(drop=True)
        ind2 = V.B.eng.compute_indicators(d2)
        okq2 = ~(V.vol_rank(d2) < 20)
        b2 = A.ref_book(d2, ind2, sim, okq2)
        tcut = ct.iloc[k]
        f = book[book['t_out'] <= tcut].reset_index(drop=True)
        p = b2[b2['t_out'] <= tcut].reset_index(drop=True)
        closed_same = p[['side', 't_in', 't_out', 'ep', 'xp', 'reason']].reset_index(drop=True).equals(
            f[['side', 't_in', 't_out', 'ep', 'xp', 'reason']].reset_index(drop=True)
        )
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

    # ── 實盤會計口徑與獨立子帳戶對照 ──
    print('\n=== 實盤會計口徑與獨立子帳戶分離對照 ===', flush=True)
    xr_exw, ex_exw, _, _, _, _, eq_exw, _, _, _ = drive(ev, wallet_source='exchange')
    exw_net = round(float(eq_exw.iloc[-1] - VC.CAP), 1)
    R_sub_base = R92.replay_v92(df, fund, base=book, base_mode=('risk', 0.03, 5.0), cap=1000.0, cross=False)
    sub_cfg = dict(R96.MAIN_CFG, g1=VC.TREND_G1 * 3.0)  # 500U * 0.84 = 420U，與 1500U * 0.28 = 420U 完全等名目
    R_sub_tr = R96.replay_v96(df, fund, base=None, sleeve=R96.mk_v96_sleeve(sig_v96, sub_cfg), cap=500.0, cross=True)
    eq_split = R_sub_base['acc']['equity'] + R_sub_tr['acc']['equity']
    pk_sp = np.maximum(eq_split.cummax(), 1500.0)
    ye_sp = eq_split.groupby(eq_split.index.year).last()
    yd_sp = ye_sp.diff(); yd_sp.iloc[0] = ye_sp.iloc[0] - 1500.0
    res['實盤會計與分離對照'] = dict(
        分腿帳本錢包淨利=round(float(eq4.iloc[-1] - VC.CAP), 1),
        直接用交易所合併錢包淨利=exw_net,
        錢包口徑差=round(exw_net - float(eq4.iloc[-1] - VC.CAP), 1),
        獨立子帳戶_1000短線加500波段_淨利=round(float(eq_split.iloc[-1] - 1500.0), 1),
        獨立子帳戶_逐年={int(k): round(float(v), 1) for k, v in yd_sp.items()},
        獨立子帳戶_MDD百分比=round(float(((pk_sp - eq_split) / pk_sp).max() * 100), 1),
        獨立子帳戶_最低權益=round(float(eq_split.min()), 1),
        獨立子帳戶_強平=int(R_sub_base['tr']['liq'].sum()) + int(R_sub_tr['liq_acct']),
    )
    print('實盤會計與分離對照:', json.dumps(res['實盤會計與分離對照'], ensure_ascii=False), flush=True)

    # ── E9a：全 6 年 15 分 K 盤中止損真實路徑與成交延遲檢驗 ──
    print('\n=== E9a 全 6 年 15 分 K 盤中止損路徑＋成交延遲（2021-01～2026-10） ===', flush=True)
    d15 = pd.read_csv(os.path.join(C.ROOT, 'data', 'ETHUSDT_15m_2020_2026.csv.gz'))
    e9_15m = [
        run_subhour_v96(df, fund, book, sig_core, d15, 0, '15m_D0（1h收盤基準）', delay_base=False, delay_trend=False, intrabar_stop=False),
        run_subhour_v96(df, fund, book, sig_core, d15, 0, '15m_INTRABAR（逐15分K盤中止損路徑）', delay_base=False, delay_trend=False, intrabar_stop=True),
        run_subhour_v96(df, fund, book, sig_core, d15, 0, '15m_F1（次根開盤≈T+數秒+逐15m止損）', delay_base=True, delay_trend=True, use_next_open=True, intrabar_stop=True),
        run_subhour_v96(df, fund, book, sig_core, d15, 15, '15m_D15_僅波段延後15分+逐15m止損', delay_base=False, delay_trend=True, intrabar_stop=True),
        run_subhour_v96(df, fund, book, sig_core, d15, 15, '15m_D15_雙腿同延後15分+逐15m止損', delay_base=True, delay_trend=True, intrabar_stop=True),
    ]
    for r in e9_15m:
        print(' ', json.dumps(r, ensure_ascii=False), flush=True)

    # ── E9b：近 2 年 5 分 K 盤中止損真實路徑與成交延遲檢驗 ──
    print('\n=== E9b 近 2 年 5 分 K 盤中止損路徑＋成交延遲（2024-09-09～2026-09-07） ===', flush=True)
    d5 = pd.read_csv(os.path.join(C.ROOT, 'data', 'eth_5m_monthly_20260908', 'ETHUSDT_5m_full.csv'))
    w5_0 = pd.Timestamp('2024-09-09 00:00:00')
    w5_1 = pd.Timestamp('2026-09-07 23:00:00')
    e9_5m = [
        run_subhour_v96(df, fund, book, sig_core, d5, 0, '5m_D0（1h收盤基準）', delay_base=False, delay_trend=False, intrabar_stop=False, start=w5_0, end=w5_1),
        run_subhour_v96(df, fund, book, sig_core, d5, 0, '5m_INTRABAR（逐5分K盤中止損路徑）', delay_base=False, delay_trend=False, intrabar_stop=True, start=w5_0, end=w5_1),
        run_subhour_v96(df, fund, book, sig_core, d5, 5, '5m_D5_僅波段延後5分+逐5m止損', delay_base=False, delay_trend=True, intrabar_stop=True, start=w5_0, end=w5_1),
        run_subhour_v96(df, fund, book, sig_core, d5, 5, '5m_D5_雙腿同延後5分+逐5m止損', delay_base=True, delay_trend=True, intrabar_stop=True, start=w5_0, end=w5_1),
        run_subhour_v96(df, fund, book, sig_core, d5, 10, '5m_D10_雙腿同延後10分+逐5m止損', delay_base=True, delay_trend=True, intrabar_stop=True, start=w5_0, end=w5_1),
        run_subhour_v96(df, fund, book, sig_core, d5, 15, '5m_D15_雙腿同延後15分+逐5m止損', delay_base=True, delay_trend=True, intrabar_stop=True, start=w5_0, end=w5_1),
    ]
    for r in e9_5m:
        print(' ', json.dumps(r, ensure_ascii=False), flush=True)

    # ── E9c：極端滑價壓測（雙腿全部止損再差 -50bp；所有成交每邊 +5bp） ──
    print('\n=== E9c 極端保守壓測（雙腿止損再差50bp；每次成交+5bp） ===', flush=True)
    bk_w = book.copy()
    m_sn = bk_w['reason'] == 'SN'
    bk_w.loc[m_sn, 'xp'] = np.where(bk_w.loc[m_sn, 'side'] == 'L', bk_w.loc[m_sn, 'xp'] * 0.995, bk_w.loc[m_sn, 'xp'] * 1.005)
    Rw = R96.replay_v96(df, fund, base=bk_w, base_mode=('risk', 0.03, 5.0), sleeve=R96.mk_v96_sleeve(sig_v96, R96.MAIN_CFG), cross=True, stop_slip_bp=50.0)
    bw = R89.brief('雙腿全部止損再差50bp', Rw)

    hc0 = E.HC
    E.HC = hc0 + 0.0005
    Rs = R96.replay_v96(df, fund, base=book, base_mode=('risk', 0.03, 5.0), sleeve=R96.mk_v96_sleeve(sig_v96, R96.MAIN_CFG), cross=True)
    bs = R89.brief('每次成交+5bp', Rs)
    E.HC = hc0

    res['E9'] = dict(
        data_limit_note='本機無全 6 年 1 分 K（DATA_LIMITED）；本輪採全 6 年 15 分 K 與近 2 年 5 分 K 逐根盤中止損與延遲因果重播。',
        delay_15m_6y=e9_15m,
        delay_5m_2y=e9_5m,
        stress_stop_50bp=bw,
        stress_cost_5bp=bs,
    )
    print('  雙腿全部止損再差50bp:', json.dumps(bw, ensure_ascii=False), flush=True)
    print('  每次成交+5bp:', json.dumps(bs, ensure_ascii=False), flush=True)

    e_keys = ('E1', 'E2', 'E3', 'E4', 'E5', 'E6', 'E7', 'E8')
    all_pass = all(res[k]['通過'] for k in e_keys)
    res['判定'] = 'E1～E8 執行一致性全部通過（V96 離線實盤一致已驗證）' if all_pass else ('未通過：' + '、'.join(k for k in e_keys if not res[k]['通過']))
    with open(os.path.join(OUT, 'v97_verify.json'), 'w', encoding='utf-8') as f:
        json.dump(res, f, ensure_ascii=False, indent=2, default=str)
    pd.DataFrame(e9_15m + e9_5m).to_csv(os.path.join(OUT, 'v97_delay_sensitivity.csv'), index=False, encoding='utf-8-sig')

    print('\n=== FINAL V97 VERDICT ===', flush=True)
    print(res['判定'], {k: res[k]['通過'] for k in e_keys}, flush=True)
