"""V93 獨立逐事件雙腿執行器與真實 Binance Hedge Mode 合併倉位模擬交易所（全倉 5 倍）。
關鍵實盤約束：
  1. 交易所端 LONG/SHORT 各僅維護單一合併倉位（平均成本法）。
  2. 短線保護止損單採「指定數量 reduceOnly=True」（絕不用 closePosition=True，以免誤平多頭波段腿）。
  3. 所有下單皆採固定 clientOrderId 先查後送（冪等去重），支援部分成交、暫時/永久拒單、重啟對帳與送單後當機重做。
"""
import json
import v93_core as VC


class HedgeSimExchange:
    """真實 Binance Hedge Mode 全倉 5 倍模擬交易所（LONG/SHORT 各一合併部位＋指定數量保護止損單）。"""

    def __init__(self, wallet: float, partial=None, reject_every: int = 0, cancel_rest: bool = False):
        self.wallet = float(wallet)
        self.pos = {'L': None, 'S': None}
        # stops[side] = dict(cid, px, qty) — 指定數量 reduceOnly 保護止損單
        self.stops = {}
        self.seen = {}
        self.fills = []
        self.n_orders = 0
        self.rejects = 0
        self.partial = partial
        self.reject_every = reject_every
        self.cancel_rest = cancel_rest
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
        """全倉小時內最差權益是否觸及維持保證金線。"""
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

    def market(self, cid: str, side: str, dq: float, px: float, reduce: bool = False, fee_ntl=None):
        """dq>0 加倉/開倉，<0 減倉/平倉。同 cid 重送回傳先前結果（冪等）。"""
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

        parts = [q] if (reduce or not self.partial) else [VC.floor_qty(q * self.partial), None]
        if len(parts) == 2:
            parts[1] = round(q - parts[0], 6)
            if self.cancel_rest:
                parts = parts[:1]

        out = []
        done = 0.0
        total_fill_q = sum(pq for pq in parts if pq > 0)
        for pq in parts:
            if pq <= 0:
                continue
            done = round(done + pq, 6)
            part_fee_ntl = (fee_ntl * (pq / total_fill_q)) if (fee_ntl is not None and total_fill_q > 0) else (pq * px)
            self._apply(side, pq if not reduce else -pq, px, part_fee_ntl)
            out.append(dict(
                cid=cid,
                status='FILLED' if abs(done - q) < 1e-9 else 'PARTIALLY_FILLED',
                side=side,
                qty=pq if not reduce else -pq,
                px=px,
                cum=done,
            ))
        if out and out[-1]['status'] == 'PARTIALLY_FILLED':
            out.append(dict(cid=cid, status='CANCELED', cum=done))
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

    def place_stop(self, cid: str, side: str, stop_px: float, qty: float):
        """指定數量 reduceOnly 保護止損單（只保護短線腿，絕不碰波段多單腿）。"""
        if side in self.stops and self.stops[side]['cid'] != cid:
            self.violations.append((cid, '同向已有短線保護止損'))
        if qty <= 0 or abs(qty / VC.STEP - round(qty / VC.STEP)) > 1e-6:
            self.violations.append((cid, '保護止損數量無效'))
        self.stops[side] = dict(cid=cid, px=stop_px, qty=round(qty, 6))

    def cancel_stop(self, side: str):
        self.stops.pop(side, None)

    def trigger_stop(self, side: str, fill_px: float, fee_ntl: float):
        """指定數量止損觸發：僅平掉短線保護單之指定數量，保留同向波段多單腿。"""
        st = self.stops.pop(side)
        q = st['qty']
        cid = st['cid']
        if cid in self.seen:
            return self.seen[cid][0]
        p = self.pos[side]
        if p is None or q > p['q'] + 1e-9:
            self.violations.append((cid, '止損減倉超量'))
            return dict(cid=cid, status='REJECTED', code=-2022)
        self._apply(side, -q, fill_px, fee_ntl)
        rep = dict(cid=cid, status='FILLED', side=side, qty=-q, px=fill_px, stop=True)
        self.seen[cid] = [rep]
        return rep

    def funding(self, rate: float, mark: float):
        for side, p in self.pos.items():
            if p is not None:
                sg = 1.0 if side == 'L' else -1.0
                self.wallet -= sg * rate * p['q'] * mark

    def query(self, cid: str):
        return self.seen.get(cid)

    def snapshot(self):
        return dict(
            wallet=self.wallet,
            pos={k: (dict(v) if v else None) for k, v in self.pos.items()},
            stops={k: dict(v) for k, v in self.stops.items()},
        )


class DualLegExecutor:
    """V92 雙腿逐事件執行器（完全獨立於 v92_run.py）：
    - 本地保存各腿獨立分帳（base_open、trend_open、ledger_wallet），同時每小時與交易所合併倉位對帳。
    - 支援 wallet_source='ledger'（與回測逐筆 0 差異）與 'exchange'（直接使用交易所合併 walletBalance 作為壓測對照）。
    """

    def __init__(self, ex: HedgeSimExchange, state=None, max_retry: int = 3, wallet_source: str = 'ledger', cap: float = VC.CAP):
        self.ex = ex
        self.max_retry = max_retry
        self.wallet_source = wallet_source
        self.cap = float(cap)
        st = state or {}
        self.last_t = st.get('last_t')
        self.ledger_wallet = float(st.get('ledger_wallet', ex.wallet))
        self.base_open = st.get('base_open', {})   # str(ref) -> dict
        self.trend_open = st.get('trend_open')     # dict or None
        self.done = st.get('done', [])
        self.skips = st.get('skips', [])
        self.log = st.get('log', [])
        self.reconcile_issues = []
        for side in ('L', 'S'):
            ex.set_leverage(side, VC.LEV, 'CROSSED')

    def dump(self) -> str:
        return json.dumps(dict(
            last_t=self.last_t,
            ledger_wallet=self.ledger_wallet,
            base_open=self.base_open,
            trend_open=self.trend_open,
            done=self.done,
            skips=self.skips,
            log=self.log,
        ))

    @classmethod
    def restore(cls, ex: HedgeSimExchange, blob: str, strict: bool = True, wallet_source: str = 'ledger', cap: float = VC.CAP):
        e = cls(ex, json.loads(blob), wallet_source=wallet_source, cap=cap)
        if strict:
            snap = ex.snapshot()
            for side in ('L', 'S'):
                loc_q = sum(o['q'] for o in e.base_open.values() if o['side'] == side)
                if side == 'L' and e.trend_open is not None:
                    loc_q = round(loc_q + e.trend_open['q'], 6)
                rem = snap['pos'][side]
                rem_q = rem['q'] if rem is not None else 0.0
                if abs(loc_q - rem_q) > 1e-6:
                    e.reconcile_issues.append((side, '合併部位不符', loc_q, rem_q))
                base_side = next((o for o in e.base_open.values() if o['side'] == side), None)
                st = snap['stops'].get(side)
                if (base_side is None) != (st is None):
                    e.reconcile_issues.append((side, '保護止損存在狀態不符', base_side, st))
                elif base_side is not None and abs(base_side['q'] - st['qty']) > 1e-6:
                    e.reconcile_issues.append((side, '保護止損數量不符', base_side['q'], st['qty']))
        return e

    def _local_equity(self, mark: float) -> float:
        upnl = 0.0
        for o in self.base_open.values():
            sg = 1.0 if o['side'] == 'L' else -1.0
            upnl += sg * o['q'] * (mark - o['ep'])
        if self.trend_open is not None:
            upnl += self.trend_open['q'] * (mark - self.trend_open['avg'])
        return self.ledger_wallet + upnl

    def _local_used_margin(self) -> float:
        m = sum(o['q'] * o['ep'] / VC.LEV for o in self.base_open.values())
        if self.trend_open is not None:
            m += self.trend_open['q'] * self.trend_open['avg'] / VC.LEV
        return m

    def _send(self, cid: str, side: str, dq: float, px: float, reduce: bool = False, fee_ntl=None):
        r = self.ex.query(cid)
        if r is not None:
            self.log.append(('found_existing', cid))
            return r
        for k in range(self.max_retry):
            r = self.ex.market(cid, side, dq, px, reduce, fee_ntl)
            if r[0]['status'] != 'REJECTED' or r[0]['code'] != -1001:
                return r
            self.log.append(('retry', cid, k + 1))
        return r

    def on_bar(self, t: str, close: float, fund_rate: float, base_exits, base_entries,
               trend_fv=None, stop_reports=None, final: bool = False):
        """與 v92_run.replay_v92 嚴格一致的事件順序：
        1) 資金費分攤；2) 短線腿出場；3) 波段多單腿建倉/再平衡/平倉；4) 短線腿進場；5) 期末平倉。"""
        if self.last_t is not None and t <= self.last_t:
            self.log.append(('dup_bar', t))
            return

        # 1) 資金費分攤至各腿本地帳本
        if fund_rate:
            for o in self.base_open.values():
                sg = 1.0 if o['side'] == 'L' else -1.0
                pay = sg * fund_rate * o['q'] * close
                o['fund'] += pay
                self.ledger_wallet -= pay
            if self.trend_open is not None:
                pay = fund_rate * self.trend_open['q'] * close
                self.trend_open['fund'] += pay
                self.ledger_wallet -= pay

        # 2) 短線腿出場
        for d in base_exits:
            o = self.base_open.get(str(d['ref']))
            if o is None:
                continue
            if d['reason'] == 'SN':
                rep = [(stop_reports or {})[d['ref']]]
            else:
                # 非止損平倉：先撤掉短線指定數量保護止損單，再市價減倉
                self.ex.cancel_stop(o['side'])
                rep = self._send(f"BX-{d['ref']}", o['side'], -o['q'], d['xp'], reduce=True, fee_ntl=o['ntl'])
            self._on_base_exit(t, d, o, rep)

        # 3) 波段多單腿決策（每日 UTC 01:00）
        if trend_fv is not None:
            fv = abs(float(trend_fv))
            want_long = fv > 0
            cur_long = self.trend_open is not None
            eq_now = self._local_equity(close)
            if want_long != cur_long:
                if cur_long:
                    cid = f"TX-{t}"
                    tr_o = self.trend_open
                    rep = self._send(cid, 'L', -tr_o['q'], close, reduce=True)
                    self._on_trend_close(t, close, 'TREND', tr_o, rep)
                if want_long:
                    cid = f"TE-{t}"
                    rep = self.ex.query(cid)
                    if rep is None:
                        tgt = VC.trend_target_notional(eq_now, fv, VC.TREND_G, self.cap)
                        q = VC.floor_qty(tgt / close)
                        ok, why, _ = VC.check_open_order(q, close, eq_now, self._local_used_margin())
                        if not ok:
                            self.skips.append(dict(t=t, leg='trend', side='L', 原因=why))
                            rep = None
                        else:
                            rep = self._send(cid, 'L', q, close, reduce=False)
                    else:
                        self.log.append(('found_existing', cid))
                    if rep is not None:
                        filled = round(sum(r['qty'] for r in rep if r.get('qty')), 6)
                        if filled > 0:
                            cost = VC.HC * filled * close
                            self.ledger_wallet -= cost
                            self.trend_open = dict(
                                leg='trend', side='L', q=filled, avg=close, ep=close,
                                ntl=filled * close, maxntl=filled * close, t_in=t,
                                cost=cost, fund=0.0, real_gross=0.0,
                                nfill=sum(1 for r in rep if r.get('qty')),
                            )
                        else:
                            self.skips.append(dict(t=t, leg='trend', side='L', 原因=f"拒單 {rep[0].get('code')}"))
            elif cur_long:
                # 同向再平衡
                tr_o = self.trend_open
                tgt = VC.trend_target_notional(eq_now, fv, VC.TREND_G, self.cap)
                now_ntl = tr_o['q'] * close
                if tgt > 0 and abs(now_ntl / tgt - 1.0) > VC.TREND_BAND:
                    cid = f"TR-{t}"
                    rep = self.ex.query(cid)
                    if rep is None:
                        dq = round(VC.floor_qty(tgt / close) - tr_o['q'], 6)
                        if abs(dq) * close >= VC.MIN_NTL - 1e-9 and tr_o['q'] + dq > 1e-9:
                            rep = self._send(cid, 'L', dq, close, reduce=(dq < 0))
                        else:
                            rep = None
                    else:
                        self.log.append(('found_existing', cid))
                    if rep is not None:
                        filled_dq = round(sum(r['qty'] for r in rep if r.get('qty')), 6)
                        if abs(filled_dq) > 1e-9:
                            cost = VC.HC * abs(filled_dq) * close
                            tr_o['cost'] += cost
                            self.ledger_wallet -= cost
                            tr_o['nfill'] += 1
                            if filled_dq > 0:
                                new_q = round(tr_o['q'] + filled_dq, 6)
                                tr_o['avg'] = (tr_o['avg'] * tr_o['q'] + close * filled_dq) / new_q
                                tr_o['q'] = new_q
                            else:
                                rg = (-filled_dq) * (close - tr_o['avg'])
                                tr_o['real_gross'] += rg
                                self.ledger_wallet += rg
                                tr_o['q'] = round(tr_o['q'] + filled_dq, 6)
                            tr_o['maxntl'] = max(tr_o['maxntl'], tr_o['q'] * close)

        # 4) 短線腿進場
        for d in base_entries:
            cid = f"BE-{d['ref']}"
            rep = self.ex.query(cid)
            if rep is None:
                wal_use = self.ledger_wallet if self.wallet_source == 'ledger' else self.ex.wallet
                q = VC.base_order_qty(wal_use, d['side'], d['ep'], d.get('snm', 1.0))
                ok, why, _ = VC.check_open_order(q, d['ep'], self._local_equity(close), self._local_used_margin())
                if not ok:
                    self.skips.append(dict(t=t, leg='base', ref=d['ref'], side=d['side'], 原因=why))
                    continue
                rep = self._send(cid, d['side'], q, d['ep'], reduce=False)
            else:
                self.log.append(('found_existing', cid))
            filled = round(sum(r['qty'] for r in rep if r.get('qty')), 6)
            if filled <= 0:
                self.skips.append(dict(t=t, leg='base', ref=d['ref'], side=d['side'], 原因=f"拒單 {rep[0].get('code')}"))
                continue
            ntl = filled * d['ep']
            cost = VC.HC * ntl
            self.ledger_wallet -= cost
            # 掛出「指定數量」短線保護止損單
            self.ex.place_stop(f"BS-{d['ref']}", d['side'], VC.base_stop_price(d['side'], d['ep'], d.get('snm', 1.0)), filled)
            self.base_open[str(d['ref'])] = dict(
                leg='base', ref=d['ref'], side=d['side'], q=filled, ep=d['ep'], ntl=ntl,
                t_in=t, cost=cost, fund=0.0, nfill=sum(1 for r in rep if r.get('qty')),
            )

        # 5) 期末平倉結算
        if final:
            for k, o in list(self.base_open.items()):
                self.ex.cancel_stop(o['side'])
                rep = self._send(f"BX-{o['ref']}", o['side'], -o['q'], close, reduce=True, fee_ntl=o['ntl'])
                self._on_base_exit(t, dict(ref=o['ref'], xp=close, reason='END'), o, rep)
            if self.trend_open is not None:
                tr_o = self.trend_open
                rep = self._send(f"TX-END-{t}", 'L', -tr_o['q'], close, reduce=True)
                self._on_trend_close(t, close, 'TREND(期末結算)', tr_o, rep)

        self.last_t = t

    def _on_base_exit(self, t: str, d: dict, o: dict, rep):
        q = round(-sum(r['qty'] for r in rep if r.get('qty')), 6)
        if abs(q - o['q']) > 1e-6:
            self.log.append(('exit_qty_mismatch', o['ref'], q, o['q']))
        sg = 1.0 if o['side'] == 'L' else -1.0
        gross = sg * o['q'] * (d['xp'] - o['ep'])
        exit_cost = VC.HC * o['ntl']
        self.ledger_wallet += gross - exit_cost
        total_cost = o['cost'] + exit_cost
        self.done.append(dict(
            leg='base', ref=o['ref'], side=o['side'], t_in=o['t_in'], t_out=t,
            q=o['q'], ep=o['ep'], xp=d['xp'], reason=d['reason'],
            gross=gross, cost=total_cost, fund=o['fund'], net=gross - total_cost - o['fund'],
            nfill=o['nfill'],
        ))
        del self.base_open[str(o['ref'])]

    def _on_trend_close(self, t: str, xp: float, reason: str, tr_o: dict, rep):
        q = round(-sum(r['qty'] for r in rep if r.get('qty')), 6)
        if abs(q - tr_o['q']) > 1e-6:
            self.log.append(('trend_exit_qty_mismatch', tr_o['t_in'], q, tr_o['q']))
        close_gross = tr_o['q'] * (xp - tr_o['avg'])
        exit_cost = VC.HC * tr_o['q'] * xp
        self.ledger_wallet += close_gross - exit_cost
        total_gross = tr_o['real_gross'] + close_gross
        total_cost = tr_o['cost'] + exit_cost
        self.done.append(dict(
            leg='trend', ref=-1, side='L', t_in=tr_o['t_in'], t_out=t,
            q=tr_o['q'], ep=tr_o['ep'], xp=xp, reason=reason,
            gross=total_gross, cost=total_cost, fund=tr_o['fund'],
            net=total_gross - total_cost - tr_o['fund'], nfill=tr_o['nfill'],
        ))
        self.trend_open = None
