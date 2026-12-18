"""Viewer 現行政策快照。只用公開行情與本機唯讀狀態，不匯入交易執行器。"""
import csv
import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

import viewer_policy as policy
from entry_overlays import market_series, entry_multiplier, Q20W30_HISTORY
from fetch_backtest_data import FUTURES_KLINES_URL

H = pd.Timedelta(hours=1)
START = pd.Timestamp(policy.START)
ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"


def atomic(path, text):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8",
                                         newline="", delete=False) as out:
            tmp = Path(out.name)
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def history(interval, start, stop):
    """完整 UTC+8 開盤序列 [start, stop)。補齊缺口，拒絕缺棒。"""
    step = H if interval == "1h" else H/4
    expected = pd.date_range(start, stop, freq=step, inclusive="left")
    cache = DATA / f"viewer_policy_{interval}.csv"
    cols = ["datetime","open","high","low","close","volume","taker_buy_volume"]
    frames = []
    for path in [cache, DATA/"ETHUSDT_1h_latest730d.csv"] if interval=="1h" else [cache]:
        if path.is_file():
            data = pd.read_csv(path, parse_dates=["datetime"])
            if set(cols) <= set(data):
                frames.append(data[cols])
    def merge():
        if not frames:
            return pd.DataFrame(index=expected,columns=cols[1:],dtype=float)
        return pd.concat(frames).drop_duplicates("datetime",keep="last").set_index("datetime").reindex(expected)
    df = merge()
    missing = df.index[df.isna().any(axis=1)]
    for cursor in range(0,len(missing),1000):
        todo = missing[cursor:cursor+1000]
        # 缺口可能不連續，切成不超過 1000 根的區間。
        while len(todo):
            left = todo[0]
            right = min(todo[-1]+step, left+1000*step)
            def ms(x):
                return int(x.tz_localize(policy.TZ).timestamp()*1000)
            params = dict(symbol="ETHUSDT",interval=interval,startTime=ms(left),
                          endTime=ms(right)-1,limit=1000)
            for attempt in range(3):
                try:
                    res = requests.get(FUTURES_KLINES_URL,params=params,timeout=15)
                    res.raise_for_status()
                    page = res.json()
                    break
                except (requests.RequestException,ValueError):
                    if attempt == 2:
                        raise
                    time.sleep(2**attempt)
            if not page:
                raise ValueError(f"缺 {interval} 行情 {left}")
            frames.append(pd.DataFrame([[pd.to_datetime(r[0],unit="ms")+8*H,
                        *(float(r[j]) for j in [1,2,3,4,5,9])] for r in page],columns=cols))
            todo = todo[todo>=right]
            time.sleep(.15)
    df = merge()
    if df.isna().any().any() or (df.low <= 0).any():
        raise ValueError(f"{interval} 行情不完整")
    df.index.name="datetime"
    if len(missing) or not cache.exists():
        atomic(cache, df.to_csv(lineterminator="\n"))
    return df.reset_index()


def initial_state(instance, time_index, st):
    """由切版前的實戰還原連敗與冷卻。跨版持倉無法可靠重建時不發布。"""
    import vps_viewer as viewer
    past = []
    with (instance/"data_live/trades.csv").open(encoding="utf-8-sig",newline="") as fh:
        for i, raw in enumerate(csv.DictReader(fh)):
            row = viewer._trade_row(raw,i)
            if not row:
                raise ValueError("交易時間缺漏")
            if policy.current(row):
                continue
            if not row["closed"] or row["exit_time_display"]>=policy.START:
                raise ValueError("有跨版持倉，需人工確認")
            past.append(row)
    prior, losses, cooldown = {}, 0, 0
    for r in sorted(past,key=lambda r:r["exit_time_display"]):
        j = time_index.get_indexer([pd.Timestamp(r["exit_time_display"])])[0]
        losses = losses+1 if r["pnl"] < 0 else 0
        if j >= 0:
            prior[r["side"]] = j
            if losses >= st.CONSEC_LOSS_PAUSE:
                cooldown = j + st.CONSEC_LOSS_COOLDOWN
    return prior, losses, cooldown


def simulate(bars, small, instance, st):
    ind = st.compute_indicators(bars)
    market = market_series(bars, ct5=False, q20w30=True)
    close, hi, lo = (ind[x].values for x in ('close','high','low'))
    time = pd.DatetimeIndex(ind.datetime) + H
    begin = time.get_loc(START)
    if begin+1 < Q20W30_HISTORY or any(m.vol_rank is None for m in market[begin:]):
        raise ValueError("Q20W30 未完成暖機")
    if len(small)!=4*(len(time)-begin) or not (small.datetime[::4].values == ind.datetime[begin:].values).all():
        raise ValueError("15 分鐘行情時間不一致")
    for key, op in [('open','first'),('high','max'),('low','min'),('close','last')]:
        agg = small[key].groupby(small.index//4).agg(op)
        if not (agg.values == ind[key].values[begin:]).all():
            raise ValueError("15 分鐘與小時行情不一致")
    high15, low15 = small.high.values, small.low.values
    previous, losses, cooldown = initial_state(instance, time, st)
    positions, trades = {}, []
    day = month = None
    signals = {'L': st.evaluate_long_signal, 'S': st.evaluate_short_signal}
    exits = {'L': st.check_exit_long, 'S': st.check_exit_short}
    trigger = (ind.breakout_long | ind.breakout_short).values
    for i in range(begin, len(time)):
        bar = ind.datetime.iat[i]
        if bar.month != month:
            month, counts, pnl = bar.month, dict(L=0, S=0), dict(L=0., S=0.)
        if bar.date() != day:
            day, daily = bar.date(), 0.
        for side in 'LS':
            if side not in positions:
                continue
            t = positions[side]
            entry, price, sign = t['i'], t['ep'], t['sign']
            reason = None
            t['mfe'] = max(t['mfe'], ((hi[i] if sign==1 else lo[i])/price-1)*sign*100)
            t['mae'] = min(t['mae'], ((lo[i] if sign==1 else hi[i])/price-1)*sign*100)
            for u in range((i-begin)*4, (i-begin)*4+4):
                if (low15[u] <= t['sn'] if sign == 1 else high15[u] >= t['sn']):
                    break
                if (high15[u] >= t['tp']*1.0001 if sign == 1 else low15[u] <= t['tp']*.9999):
                    reason, px = 'TP', t['tp']
                    break
            if not reason:
                res = exits[side](price, entry, i, hi[i], lo[i], close[i], bool(t['ext']),
                                  t['ext'], entry_regime=t['regime'], allow_tp=False, **t['args'])
                if not res['exit']:
                    if res['start_extension']:
                        t['ext'] = i
                    if side == 'L':
                        t['args'] = dict(running_mfe=res['running_mfe'], mh_reduced=res['mh_reduced'])
                    continue
                reason = res['reason']
                px = res['exit_price'] if reason == 'SafeNet' else close[i]
            ntl = t['margin'] * st.LEVERAGE
            fee = ntl * .001
            raw = ntl * sign * (px-price) / price - fee
            trades.append(dict(trade_id=f"D-{entry}-{side}", sub_strategy=side,
                entry_time_utc8=str(time[entry]-H), exit_time_utc8=str(time[i]-H),
                entry_price=price, exit_price=px, entry_regime=t['regime'],
                entry_margin=t['margin'], entry_margin_mult=t['margin']/st.MARGIN,
                entry_notional=ntl, net_pnl_usd=round(raw,6), gross_pnl_usd=round(raw+fee,6),
                net_pnl_pct=round(raw/t['margin']*100,4), commission_usd=fee,
                exit_type=reason, hold_bars=i-entry, hold_hours=i-entry,
                gk_pctile_at_entry=t['gk'], mfe_pct=t['mfe'], mae_pct=t['mae']))
            daily += raw
            pnl[side] += raw
            previous[side] = i
            del positions[side]
            losses = losses + 1 if raw < 0 else 0
            if losses >= st.CONSEC_LOSS_PAUSE:
                cooldown = i + st.CONSEC_LOSS_COOLDOWN
        if not trigger[i] or daily <= st.DAILY_LOSS_LIMIT or i < cooldown:
            continue
        for side in 'LS':
            sig = signals[side](ind, i, positions, previous, i, pnl[side], counts[side])
            if not sig:
                continue
            gk = sig['indicators']['gk_pctile' if side == 'L' else 'gk_pctile_s']
            size = st.gk_margin_mult(side, gk)
            mult, blocked = entry_multiplier(side, size, market[i], ct5=False, q20w30=True)
            if blocked:
                continue
            if side in positions:
                raise ValueError("同方向重疊")
            reg = st.classify_regime(ind.sma_slope.iat[i])
            sign = 1 if side == 'L' else -1
            tp = st.get_l_tp(reg) if sign == 1 else st.S_TP_PCT
            sn = st.L_SAFENET_PCT if sign == 1 else st.S_SAFENET_PCT
            positions[side] = dict(i=i, sub_strategy=side, sign=sign, margin=st.MARGIN*mult, gk=gk, mfe=0., mae=0., ep=close[i],
                                   sn=close[i]*(1-sign*sn), tp=close[i]*(1+sign*tp), regime=reg,
                                   ext=0, args={})
            counts[side] += 1
    return trades, len(positions)


def refresh():
    import strategy as st
    instance = Path(os.getenv("VIEWER_INSTANCE_DIR") or os.getenv("INSTANCE_DIR") or ROOT)
    state = json.loads((instance/"eth_state_live.json").read_text(encoding="utf-8-sig"))
    now = datetime.now(policy.TZ)
    issues = policy.runtime(state,instance,now)
    configured = dict(enabled=st.GK_MARGIN_ENABLED, base=st.MARGIN, leverage=st.LEVERAGE,
        q20w30=st.Q20W30_ENABLED, ct5=st.CT5_ENABLED, daily_loss_limit=st.DAILY_LOSS_LIMIT,
        monthly_loss_caps={"L":st.L_MONTHLY_LOSS_CAP,"S":st.S_MONTHLY_LOSS_CAP},
        tiers={k:dict(cuts=list(st.GK_MARGIN_CUTS[k]),mults=list(st.GK_MARGIN_MULT[k])) for k in "LS"})
    if issues or configured != policy.EXPECTED:
        raise ValueError("、".join(issues) or "快照策略與實盤政策不符")
    stop = pd.Timestamp(now).tz_localize(None).floor("h")
    bars = history("1h",START-Q20W30_HISTORY*H,stop)
    small = history("15m",START-H,stop)
    rows, opened = simulate(bars, small, instance, st)
    result = dict(version=policy.VERSION, policy=configured, start=policy.START, through=str(stop),
                  initial_state="live_before_switch", warmup=Q20W30_HISTORY, intrabar_ok=True,
                  basis="commission_only",tp="limit",open_count=opened,rows=rows)
    atomic(DATA/policy.SNAPSHOT, json.dumps(result,ensure_ascii=False,allow_nan=False))
    print(f"現行策略快照 {stop}，平倉 {len(rows)} 筆，未平 {opened} 筆")


if __name__ == "__main__":
    refresh()
