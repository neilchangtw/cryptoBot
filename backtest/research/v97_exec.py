"""V97 獨立逐事件雙腿執行器與真實 Binance Hedge Mode 合併倉位模擬交易所（全倉 5 倍，雙多腿獨立動態止損）。
關鍵實盤約束：
  1. 交易所端 LONG/SHORT 各僅維護單一合併倉位（平均成本法）。
  2. 交易所同時支援多張按 (leg, side) 獨立掛單與動態改單之「指定數量 reduceOnly=True」保護止損單，
     嚴格禁止 closePosition=True，確保短線 L 止損與波段 L 三層動態止損互不誤平。
  3. 所有開平、加碼與改單皆採固定 clientOrderId 先查後送（冪等去重），支援拆單部分成交、
     暫時/永久拒單、重啟雙止損對帳與送單後當機重做。
"""
import json
import numpy as np
import v97_core as VC


class HedgeSimExchangeV97:
    """真實 Binance Hedge Mode 全倉 5 倍模擬交易所（支援雙多腿各自獨立 reduceOnly 動態止損單）。"""

    def __init__(self, wallet: float, partial_spec=None, reject_every: int = 0, seed: int = 97):
        self.wallet = float(wallet)
        self.pos = {'L': None, 'S': None}
        # stops[(leg, side)] = dict(cid, leg, side, px, qty, reduceOnly=True, closePosition=False)
        self.stops = {}
        self.seen = {}
        self.seen_stops = {}
        self.fills = []
        self.n_orders = 0
        self.rejects = 0
        self.stop_places = 0
        self.stop_replaces = 0
        self.stop_triggers = 0
        self.partial_spec = partial_spec  # None 或 dict(min_parts=2, max_parts=4, slip_bp=1.0)
        self.reject_every = reject_every
        self.rng = np.random.default_rng(seed)
        self.violations = []
        self.lev = {'L': None, 'S': None}
        self.margin_type = None
        self.liq_events = 0

    def set_leverage(self, side: str, lev: float, margin_type: str = 'CROSSED'):
        self.lev[side] = lev
        self.margin_type = margin_type

    def equity(self, mark: float) -> float:
        upnl = 0.0
        for side, p in self.pos.items():
            if p is not None:
                sg = 1.0 if side == 'L' else -1.0
                upnl += sg * p['q'] * (mark - p['avg'])
        return self.wallet + upnl

    def used_margin(self) -> float:
        return sum(p['mg'] for p in self.pos.values() if p is not None)

    def check_cross_liq(self, mark: float, hi: float, lo: float) -> bool:
        if not any(self.pos.values()):
            return False
        adv = 0.0
        ntl_sum = 0.0
        for side, p in self.pos.items():
            if p is not None:
                adv += p['q'] * ((mark - lo) if side == 'L' else (hi - mark))
                ntl_sum += p['q'] * mark
        ew = self.equity(mark) - adv
        if ew <= VC.MMR * ntl_sum:
            self.liq_events += 1
            return True
        return False

    def query_order(self, cid: str):
        return self.seen.get(cid)

    def market(self, cid: str, side: str, dq: float, px: float, reduce: bool = False, fee_ntl=None):
        """dq>0 開倉/加碼，<0 減倉/平倉。同 cid 重送回傳先前結果（冪等）。"""
        if cid in self.seen:
            return self.seen[cid]
        self.n_orders += 1
        if self.reject_every and self.n_orders % self.reject_every == 0:
            self.rejects += 1
            return [dict(cid=cid, status='REJECTED', code=-1001)]

        q = abs(dq)
        if abs(q / VC.STEP - round(q / VC.STEP)) > 1e-6:
            self.violations.append((cid, '精度'))
            out = [dict(cid=cid, status='REJECTED', code=-1111)]
            self.seen[cid] = out
            return out

        if not reduce:
            if q * px < VC.MIN_NTL - 1e-9:
                self.violations.append((cid, '最小名目'))
                out = [dict(cid=cid, status='REJECTED', code=-4164)]
                self.seen[cid] = out
                return out
            if self.lev[side] != VC.LEV or self.margin_type != 'CROSSED':
                self.violations.append((cid, '槓桿或保證金模式'))
            if self.equity(px) - self.used_margin() < q * px / VC.LEV - 1e-9:
                out = [dict(cid=cid, status='REJECTED', code=-2019)]
                self.seen[cid] = out
                return out
        else:
            p = self.pos[side]
            if p is None or q > p['q'] + 1e-9:
                self.violations.append((cid, '減倉超量'))
                out = [dict(cid=cid, status='REJECTED', code=-2022)]
                self.seen[cid] = out
                return out

        # 拆單部分成交模擬（僅 E5 啟用）
        if self.partial_spec and q >= 4 * VC.STEP:
            k_parts = int(self.rng.integers(self.partial_spec['min_parts'], self.partial_spec['max_parts'] + 1))
            w = self.rng.dirichlet(np.ones(k_parts))
            parts = []
            rem_q = q
            for j in range(k_parts - 1):
                pq = VC.floor_qty(q * float(w[j]))
                if pq > 0 and rem_q - pq >= VC.STEP:
                    parts.append(pq)
                    rem_q = round(rem_q - pq, 6)
            parts.append(round(rem_q, 6))
            slip_bp = float(self.partial_spec.get('slip_bp', 0.0))
            pxs = [px * (1.0 + float(self.rng.uniform(-slip_bp, slip_bp)) / 10000.0) for _ in parts]
        else:
            parts = [q]
            pxs = [px]

        out = []
        done = 0.0
        total_fill_q = sum(pq for pq in parts if pq > 0)
        for pq, ppx in zip(parts, pxs):
            if pq <= 0:
                continue
            done = round(done + pq, 6)
            part_fee_ntl = (fee_ntl * (pq / total_fill_q)) if (fee_ntl is not None and total_fill_q > 0) else (pq * ppx)
            self._apply(side, pq if not reduce else -pq, ppx, part_fee_ntl)
            out.append(dict(
                cid=cid,
                status='FILLED' if abs(done - q) < 1e-9 else 'PARTIALLY_FILLED',
                side=side,
                qty=pq if not reduce else -pq,
                px=ppx,
                cum=done,
            ))
        self.seen[cid] = out
        return out

    def _apply(self, side: str, dq: float, px: float, fee_ntl: float):
        sg = 1.0 if side == 'L' else -1.0
        fee = VC.HC * fee_ntl
        self.wallet -= fee
        self.fills.append((side, dq, px, fee))
        if dq > 0:
            p = self.pos[side]
            if p is None:
                self.pos[side] = dict(q=round(dq, 6), avg=px, mg=dq * px / VC.LEV)
            else:
                new_q = round(p['q'] + dq, 6)
                p['avg'] = (p['avg'] * p['q'] + px * dq) / new_q
                p['q'] = new_q
                p['mg'] = p['q'] * p['avg'] / VC.LEV
        else:
            p = self.pos[side]
            self.wallet += sg * (-dq) * (px - p['avg'])
            p['q'] = round(p['q'] + dq, 6)
            if p['q'] <= 1e-9:
                self.pos[side] = None
            else:
                p['mg'] = p['q'] * p['avg'] / VC.LEV

    def place_stop(self, cid: str, leg: str, side: str, stop_px: float, qty: float, replace: bool = False):
        """掛出或更新指定數量 reduceOnly=True 保護止損單（嚴禁 closePosition=True）。"""
        if cid in self.seen_stops:
            return self.seen_stops[cid]
        self.n_orders += 1
        if self.reject_every and self.n_orders % self.reject_every == 0:
            self.rejects += 1
            return dict(cid=cid, status='REJECTED', code=-1001)

        slot = (leg, side)
        if slot in self.stops and not replace and self.stops[slot]['cid'] != cid:
            self.violations.append((cid, f'同腿同向已有保護止損:{slot}'))
        if qty <= 0 or abs(qty / VC.STEP - round(qty / VC.STEP)) > 1e-6:
            self.violations.append((cid, '保護止損數量無效'))
            res = dict(cid=cid, status='REJECTED', code=-1111)
            self.seen_stops[cid] = res
            return res

        existed = slot in self.stops
        if existed:
            self.stop_replaces += 1
        else:
            self.stop_places += 1
        rec = dict(
            cid=cid, leg=leg, side=side, px=float(stop_px), qty=round(qty, 6),
            reduceOnly=True, closePosition=False, status='NEW',
        )
        self.stops[slot] = rec
        self.seen_stops[cid] = rec
        return rec

    def cancel_stop(self, leg: str, side: str):
        self.stops.pop((leg, side), None)

    def trigger_stop(self, leg: str, side: str, fill_px: float, fee_ntl=None):
        """交易所端觸發指定 (leg, side) 之 reduceOnly 保護止損單，嚴格只平該腿數量。"""
        slot = (leg, side)
        st = self.stops.pop(slot, None)
        if st is None:
            self.violations.append((f'{leg}:{side}', '無保護止損卻觸發'))
            return None
        if not st['reduceOnly'] or st['closePosition']:
            self.violations.append((st['cid'], '止損未使用reduceOnly指定數量'))
        p = self.pos[side]
        q = st['qty']
        if p is None or q > p['q'] + 1e-9:
            self.violations.append((st['cid'], '止損減倉超量'))
            return None
        f_ntl = float(fee_ntl) if fee_ntl is not None else (q * fill_px)
        self._apply(side, -q, fill_px, f_ntl)
        self.stop_triggers += 1
        return dict(cid=st['cid'], leg=leg, side=side, qty=-q, px=fill_px, status='FILLED')

    def funding(self, rate: float, mark: float):
        for side, p in self.pos.items():
            if p is not None:
                sg = 1.0 if side == 'L' else -1.0
                self.wallet -= sg * rate * p['q'] * mark


class DualLegExecutorV97:
    """V96 獨立逐事件雙腿執行器（短線腿 V77 + 波段多腿 V96 三層硬止損金字塔＋12%追蹤止盈）。"""

    def __init__(self, ex: HedgeSimExchangeV97, wallet_source: str = 'ledger'):
        self.ex = ex
        self.wallet_source = wallet_source
        self.ex.set_leverage('L', VC.LEV, 'CROSSED')
        self.ex.set_leverage('S', VC.LEV, 'CROSSED')
        self.ledger_wallet = float(ex.wallet)
        self.base_open = {}       # str(ref) -> dict
        self.trend_open = None    # None or dict
        self.stopped_lock = False
        self.closed = []
        self.skips = []
        self.log = []
        self.reconcile_issues = []
        self.last_bar = None
        self.tid = 0

    def _send_market(self, cid: str, side: str, dq: float, px: float, reduce: bool = False, fee_ntl=None, max_try: int = 3):
        prev = self.ex.query_order(cid)
        if prev is not None:
            self.log.append(('found_existing', cid))
            return prev
        for attempt in range(max_try):
            reps = self.ex.market(cid, side, dq, px, reduce=reduce, fee_ntl=fee_ntl)
            if reps and reps[0]['status'] != 'REJECTED':
                return reps
            code = reps[0].get('code') if reps else None
            if code != -1001:
                return reps
            self.log.append(('retry', cid, attempt + 1))
        return reps

    def _send_stop(self, cid: str, leg: str, side: str, stop_px: float, qty: float, replace: bool = False, max_try: int = 3):
        if cid in self.ex.seen_stops:
            self.log.append(('found_existing_stop', cid))
            return self.ex.seen_stops[cid]
        for attempt in range(max_try):
            rep = self.ex.place_stop(cid, leg, side, stop_px, qty, replace=replace)
            if rep and rep.get('status') != 'REJECTED':
                return rep
            if rep and rep.get('code') != -1001:
                return rep
            self.log.append(('retry_stop', cid, attempt + 1))
        return rep

    @staticmethod
    def _agg_fills(reps):
        tot_q = 0.0
        tot_val = 0.0
        for r in reps:
            if r.get('status') in ('FILLED', 'PARTIALLY_FILLED'):
                q = abs(float(r['qty']))
                tot_q = round(tot_q + q, 6)
                tot_val += q * float(r['px'])
        avg = (tot_val / tot_q) if tot_q > 0 else 0.0
        return tot_q, avg

    def _used_margin(self) -> float:
        m = sum(o['mg'] for o in self.base_open.values())
        if self.trend_open is not None:
            m += self.trend_open['mg']
        return m

    def _local_equity(self, mark: float) -> float:
        upnl = 0.0
        for o in self.base_open.values():
            sg = 1.0 if o['side'] == 'L' else -1.0
            upnl += sg * o['q'] * (mark - o['avg'])
        if self.trend_open is not None:
            upnl += self.trend_open['q'] * (mark - self.trend_open['avg'])
        return self.ledger_wallet + upnl

    def _risk_wallet(self) -> float:
        return self.ex.wallet if self.wallet_source == 'exchange' else self.ledger_wallet

    def on_bar(self, ts: str, mark: float, open_px: float, lo_px: float, fr: float,
               base_exits: list, base_entries: list, trend_wv=None,
               base_stop_reports=None, trend_stop_report=None, final: bool = False):
        if ts == self.last_bar:
            self.log.append(('dup_bar', ts))
            return
        base_stop_reports = base_stop_reports or {}

        # 0. 記錄資金費（逐分腿分攤，精準對帳）
        if fr != 0.0:
            for o in self.base_open.values():
                sg = 1.0 if o['side'] == 'L' else -1.0
                pay = sg * fr * o['q'] * mark
                o['fund'] += pay
                self.ledger_wallet -= pay
            if self.trend_open is not None:
                pay = fr * self.trend_open['q'] * mark
                self.trend_open['fund'] += pay
                self.ledger_wallet -= pay

        # 1. 短線腿平倉（含盤中 SafeNet 觸發回報）
        for d in base_exits:
            k = str(d['ref'])
            if k not in self.base_open:
                continue
            o = self.base_open[k]
            if d['reason'] == 'SN' and d['ref'] in base_stop_reports and base_stop_reports[d['ref']] is not None:
                rep = base_stop_reports[d['ref']]
                fq = abs(float(rep['qty']))
                xp = float(rep['px'])
            else:
                self.ex.cancel_stop('base', o['side'])
                cid = f"BX-{ts}-{k}"
                reps = self._send_market(cid, o['side'], -o['q'], float(d['xp']), reduce=True, fee_ntl=o['cn'])
                fq, xp = self._agg_fills(reps)
                if fq <= 0:
                    continue
            sg = 1.0 if o['side'] == 'L' else -1.0
            cost = VC.HC * o['cn']
            gross = sg * o['q'] * (xp - o['avg'])
            o['cost'] += cost
            o['gross'] = gross
            self.ledger_wallet += gross - cost
            self.closed.append(dict(
                id=o['id'], leg='base', side=o['side'], t_in=o['t_in'], t_out=ts,
                ep=o['ep'], xp=xp, reason=d['reason'], ntl=o['ntl'], maxntl=o['maxntl'],
                q=o['q'], gross=gross, cost=o['cost'], fund=o['fund'],
                net=gross - o['cost'] - o['fund'], nfill=o['nfill'], layer=0,
            ))
            del self.base_open[k]

        # 2. 波段多腿盤中硬止損觸發回報（由交易所觸發，最保守先於加碼與日線檢查）
        stopped_this_bar = False
        if trend_stop_report is not None and self.trend_open is not None:
            o = self.trend_open
            xp = float(trend_stop_report['px'])
            tag = 'PYR-TRAIL' if o['stop_is_trail'] else 'PYR-STOP'
            reason = f"{tag}-L{o['layer']}"
            cost = VC.HC * o['q'] * xp
            gross = o['q'] * (xp - o['avg'])
            o['cost'] += cost
            o['gross'] = gross
            self.ledger_wallet += gross - cost
            self.closed.append(dict(
                id=o['id'], leg='trend', side='L', t_in=o['t_in'], t_out=ts,
                ep=o['ep'], xp=xp, reason=reason, ntl=o['ntl'], maxntl=o['maxntl'],
                q=o['q'], gross=gross, cost=o['cost'], fund=o['fund'],
                net=gross - o['cost'] - o['fund'], nfill=o['nfill'], layer=o['layer'],
            ))
            self.trend_open = None
            self.stopped_lock = True
            stopped_this_bar = True

        # 3. 日線 TSMOM 訊號檢查（UTC 01:00）
        if trend_wv is not None:
            v = 1 if trend_wv > 0 else 0
            if v == 0:
                self.stopped_lock = False
                if self.trend_open is not None:
                    o = self.trend_open
                    self.ex.cancel_stop('trend', 'L')
                    cid = f"TX-{ts}-{o['id']}"
                    reps = self._send_market(cid, 'L', -o['q'], mark, reduce=True)
                    fq, xp = self._agg_fills(reps)
                    if fq > 0:
                        cost = VC.HC * o['q'] * xp
                        gross = o['q'] * (xp - o['avg'])
                        o['cost'] += cost
                        o['gross'] = gross
                        self.ledger_wallet += gross - cost
                        self.closed.append(dict(
                            id=o['id'], leg='trend', side='L', t_in=o['t_in'], t_out=ts,
                            ep=o['ep'], xp=xp, reason=f"TREND-L{o['layer']}", ntl=o['ntl'],
                            maxntl=o['maxntl'], q=o['q'], gross=gross, cost=o['cost'],
                            fund=o['fund'], net=gross - o['cost'] - o['fund'],
                            nfill=o['nfill'], layer=o['layer'],
                        ))
                        self.trend_open = None
            elif v > 0:
                if self.trend_open is None and (not self.stopped_lock):
                    eq = self._local_equity(mark)
                    q = VC.trend_init_qty(eq, float(trend_wv), mark)
                    ok, msg, need = VC.check_open_order(q, mark, eq, self._used_margin())
                    if not ok:
                        if q > 0:
                            self.skips.append(dict(t=ts, leg='trend', side='L', reason=msg))
                    else:
                        cid = f"TO-{ts}"
                        reps = self._send_market(cid, 'L', q, mark, reduce=False)
                        fq, ap = self._agg_fills(reps)
                        if fq > 0:
                            self.tid += 1
                            ntl = fq * ap
                            cost = VC.HC * ntl
                            self.ledger_wallet -= cost
                            st0 = VC.trend_initial_stop(ap)
                            scid = f"TS-{ts}-{self.tid}-L0"
                            self._send_stop(scid, 'trend', 'L', st0, fq, replace=False)
                            self.trend_open = dict(
                                id=self.tid, t_in=ts, q=fq, q0=fq, avg=ap, ep=ap,
                                ntl=ntl, maxntl=ntl, mg=ntl / VC.LEV,
                                cost=cost, fund=0.0, gross=0.0, nfill=1,
                                layer=0, peak_c=ap, stop_px=st0, stop_is_trail=False,
                                stop_cid=scid, armed_next=True,
                            )
                        else:
                            self.skips.append(dict(t=ts, leg='trend', side='L', reason='拒單未成交'))

        # 4. 每小時收盤：更新創高價、檢查金字塔加碼、更新保護／追蹤止損單（下一小時生效）
        if (not stopped_this_bar) and self.trend_open is not None:
            o = self.trend_open
            if mark > o['peak_c']:
                o['peak_c'] = float(mark)

            eq = self._local_equity(mark)
            free = eq - self._used_margin()
            tgt_layer, dq = VC.check_pyramid_add(o['layer'], o['ep'], o['q0'], mark, free)
            qty_changed = False
            if dq > 0 and tgt_layer > o['layer']:
                cid = f"TA-{ts}-{o['id']}-L{tgt_layer}"
                reps = self._send_market(cid, 'L', dq, mark, reduce=False)
                fq, ap = self._agg_fills(reps)
                if fq > 0:
                    cost = VC.HC * fq * ap
                    self.ledger_wallet -= cost
                    o['cost'] += cost
                    new_q = round(o['q'] + fq, 6)
                    o['avg'] = (o['avg'] * o['q'] + ap * fq) / new_q
                    o['q'] = new_q
                    o['mg'] = o['q'] * o['avg'] / VC.LEV
                    o['maxntl'] = max(o['maxntl'], o['q'] * mark)
                    o['nfill'] += 1
                    o['layer'] = tgt_layer
                    qty_changed = True

            if o['layer'] >= 1:
                new_stop, new_is_trail = VC.compute_pyramid_stop(
                    o['layer'], o['ep'], o['peak_c'], o['stop_px'], o['stop_is_trail']
                )
                px_changed = (o['stop_px'] is None) or (abs(new_stop - o['stop_px']) > 1e-12)
                if qty_changed or px_changed:
                    o['stop_px'] = new_stop
                    o['stop_is_trail'] = new_is_trail
                    scid = f"TS-{ts}-{o['id']}-L{o['layer']}-{round(new_stop, 4)}"
                    self._send_stop(scid, 'trend', 'L', new_stop, o['q'], replace=True)
                    o['stop_cid'] = scid
                    o['armed_next'] = True

        # 5. 短線腿開倉（含指定數量 reduceOnly SafeNet 止損單）
        for d in base_entries:
            k = str(d['ref'])
            side = d['side']
            ep = float(d['ep'])
            snm = float(d['snm'])
            q = VC.base_order_qty(self._risk_wallet(), side, ep, snm)
            eq = self._local_equity(mark)
            ok, msg, need = VC.check_open_order(q, ep, eq, self._used_margin())
            if not ok:
                self.skips.append(dict(t=ts, leg='base', side=side, reason=msg))
                continue
            cid = f"BO-{ts}-{k}"
            reps = self._send_market(cid, side, q, ep, reduce=False)
            fq, ap = self._agg_fills(reps)
            if fq <= 0:
                self.skips.append(dict(t=ts, leg='base', side=side, reason='拒單未成交'))
                continue
            self.tid += 1
            ntl = fq * ap
            cost = VC.HC * ntl
            self.ledger_wallet -= cost
            spx = VC.base_stop_price(side, ap, snm)
            scid = f"BS-{ts}-{k}"
            self._send_stop(scid, 'base', side, spx, fq, replace=False)
            self.base_open[k] = dict(
                id=self.tid, side=side, t_in=ts, q=fq, avg=ap, ep=ap,
                ntl=ntl, maxntl=ntl, cn=ntl, mg=ntl / VC.LEV,
                cost=cost, fund=0.0, gross=0.0, nfill=1,
                stop_px=spx, stop_cid=scid,
            )

        # 6. 期末結算平倉
        if final:
            for k in list(self.base_open.keys()):
                o = self.base_open[k]
                self.ex.cancel_stop('base', o['side'])
                cid = f"BF-{ts}-{k}"
                reps = self._send_market(cid, o['side'], -o['q'], mark, reduce=True, fee_ntl=o['cn'])
                fq, xp = self._agg_fills(reps)
                if fq > 0:
                    sg = 1.0 if o['side'] == 'L' else -1.0
                    cost = VC.HC * o['cn']
                    gross = sg * o['q'] * (xp - o['avg'])
                    o['cost'] += cost
                    self.ledger_wallet += gross - cost
                    self.closed.append(dict(
                        id=o['id'], leg='base', side=o['side'], t_in=o['t_in'], t_out=ts,
                        ep=o['ep'], xp=xp, reason='END', ntl=o['ntl'], maxntl=o['maxntl'],
                        q=o['q'], gross=gross, cost=o['cost'], fund=o['fund'],
                        net=gross - o['cost'] - o['fund'], nfill=o['nfill'], layer=0,
                    ))
                    del self.base_open[k]
            if self.trend_open is not None:
                o = self.trend_open
                self.ex.cancel_stop('trend', 'L')
                cid = f"TF-{ts}-{o['id']}"
                reps = self._send_market(cid, 'L', -o['q'], mark, reduce=True)
                fq, xp = self._agg_fills(reps)
                if fq > 0:
                    cost = VC.HC * o['q'] * xp
                    gross = o['q'] * (xp - o['avg'])
                    o['cost'] += cost
                    self.ledger_wallet += gross - cost
                    self.closed.append(dict(
                        id=o['id'], leg='trend', side='L', t_in=o['t_in'], t_out=ts,
                        ep=o['ep'], xp=xp, reason='TREND(期末結算)', ntl=o['ntl'],
                        maxntl=o['maxntl'], q=o['q'], gross=gross, cost=o['cost'],
                        fund=o['fund'], net=gross - o['cost'] - o['fund'],
                        nfill=o['nfill'], layer=o['layer'],
                    ))
                    self.trend_open = None

        self.last_bar = ts

    def dump(self) -> str:
        return json.dumps(dict(
            ledger_wallet=self.ledger_wallet,
            base_open=self.base_open,
            trend_open=self.trend_open,
            stopped_lock=self.stopped_lock,
            closed=self.closed,
            skips=self.skips,
            last_bar=self.last_bar,
            tid=self.tid,
        ))

    @classmethod
    def restore(cls, ex: HedgeSimExchangeV97, blob: str, strict: bool = True, wallet_source: str = 'ledger'):
        st = json.loads(blob)
        xr = cls(ex, wallet_source=wallet_source)
        xr.ledger_wallet = float(st['ledger_wallet'])
        xr.base_open = st['base_open']
        xr.trend_open = st['trend_open']
        xr.stopped_lock = bool(st['stopped_lock'])
        xr.closed = st['closed']
        xr.skips = st['skips']
        xr.last_bar = st['last_bar']
        xr.tid = int(st['tid'])
        if strict:
            # 1. 對帳合併持倉量
            for side in ('L', 'S'):
                loc_q = sum(o['q'] for o in xr.base_open.values() if o['side'] == side)
                if side == 'L' and xr.trend_open is not None:
                    loc_q = round(loc_q + xr.trend_open['q'], 6)
                rem_q = ex.pos[side]['q'] if ex.pos[side] is not None else 0.0
                if abs(loc_q - rem_q) > 1e-6:
                    xr.reconcile_issues.append(f'持倉不一致:{side} loc={loc_q} rem={rem_q}')
            # 2. 對帳短線與波段各自獨立之 reduceOnly 保護止損單
            for o in xr.base_open.values():
                slot = ('base', o['side'])
                st_ex = ex.stops.get(slot)
                if st_ex is None or abs(st_ex['qty'] - o['q']) > 1e-6 or abs(st_ex['px'] - o['stop_px']) > 1e-6:
                    xr.reconcile_issues.append(f'短線止損不一致:{slot}')
            if xr.trend_open is not None:
                st_ex = ex.stops.get(('trend', 'L'))
                o = xr.trend_open
                if st_ex is None or abs(st_ex['qty'] - o['q']) > 1e-6 or abs(st_ex['px'] - o['stop_px']) > 1e-6:
                    xr.reconcile_issues.append(f'波段止損不一致:loc=({o["q"]},{o["stop_px"]}) rem={st_ex}')
        return xr
