"""
Binance Futures 下單模組 (binance_trade.py)
- 支援 Testnet / 正式環境切換
- 市價下單 + Algo Order SL/TP
- 部分平倉（TP1 10%）
"""
import os
import time
import math
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from dotenv import load_dotenv
from binance.um_futures import UMFutures
from telegram_notify import send_telegram_message

load_dotenv()

# ── API 設定 ──────────────────────────────────────────────────
api_key = os.getenv("BINANCE_API_KEY", "")
api_secret = os.getenv("BINANCE_API_SECRET", "")
is_testnet = os.getenv("BINANCE_TESTNET", "true").lower() == "true"

TESTNET_URL = "https://testnet.binancefuture.com"
PRODUCTION_URL = "https://fapi.binance.com"

# ── 倉位與風控參數 ───────────────────────────────────────────
SYMBOL = os.getenv("SYMBOL", "BTCUSDT")
MARGIN_PER_TRADE = float(os.getenv("MARGIN_PER_TRADE", 200))
LEVERAGE = int(os.getenv("LEVERAGE", 20))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", 60))

# ── 時間校正（修正本機與伺服器時間差）────────────────────────
import binance.lib.utils as _binance_utils
_original_get_timestamp = _binance_utils.get_timestamp
_time_offset = 0  # ms


def sync_time():
    """同步本機與 Binance 伺服器的時間差，patch SDK 的 get_timestamp"""
    global _time_offset
    import requests as _req
    base_url = TESTNET_URL if is_testnet else PRODUCTION_URL
    try:
        resp = _req.get(f"{base_url}/fapi/v1/time", timeout=5)
        server_time = resp.json()["serverTime"]
        local_time = int(time.time() * 1000)
        _time_offset = server_time - local_time
        if abs(_time_offset) > 500:
            print(f"Time offset: {_time_offset}ms (synced)")
    except Exception as e:
        print(f"Time sync failed: {e}")


def _patched_get_timestamp():
    return int(time.time() * 1000) + _time_offset

_binance_utils.get_timestamp = _patched_get_timestamp

# 也 patch binance.api 模組裡的本地引用
import binance.api as _binance_api
_binance_api.get_timestamp = _patched_get_timestamp


# ── 建立 Binance Session ─────────────────────────────────────
def new_session():
    base_url = TESTNET_URL if is_testnet else PRODUCTION_URL
    sync_time()
    return UMFutures(key=api_key, secret=api_secret, base_url=base_url)

client = new_session()
last_trade_time = {}
_session_created_at = time.time()
_SESSION_MAX_AGE = 1800  # 每 30 分鐘重建 session（防止連線過期）


def _ensure_session():
    """確保 session 有效，過期則重建"""
    global client, _session_created_at
    if time.time() - _session_created_at > _SESSION_MAX_AGE:
        client = new_session()
        _session_created_at = time.time()

# ── 快取商品規格 ─────────────────────────────────────────────
_symbol_info_cache = {}


def get_symbol_info(symbol=None):
    """查詢商品規格（tickSize, qtyStep, minQty），有快取"""
    symbol = symbol or SYMBOL
    if symbol in _symbol_info_cache:
        return _symbol_info_cache[symbol]

    global client
    try:
        info = client.exchange_info()
        for s in info["symbols"]:
            if s["symbol"] == symbol:
                tick_size = None
                qty_step = None
                min_qty = None
                for f in s["filters"]:
                    if f["filterType"] == "PRICE_FILTER":
                        tick_size = float(f["tickSize"])
                    elif f["filterType"] == "LOT_SIZE":
                        qty_step = float(f["stepSize"])
                        min_qty = float(f["minQty"])

                if tick_size and qty_step and min_qty:
                    _symbol_info_cache[symbol] = (tick_size, qty_step, min_qty)
                    return tick_size, qty_step, min_qty

        print(f"Symbol {symbol} not found in exchange info")
        return 0.10, 0.001, 0.001
    except Exception as e:
        print(f"get_symbol_info error: {e}")
        client = new_session()
        return 0.10, 0.001, 0.001


def get_available_balance():
    """查詢 USDT 可用餘額"""
    global client
    _ensure_session()
    try:
        account = client.account()
        for asset in account["assets"]:
            if asset["asset"] == "USDT":
                return float(asset["availableBalance"])
        return 0.0
    except Exception as e:
        print(f"get_available_balance error: {e}")
        send_telegram_message(f"查詢餘額失敗: {e}")
        client = new_session()
        return 0.0


def get_positions(symbol=None, on_error="empty"):
    """查詢當前持倉（Hedge Mode: LONG/SHORT 分開回傳）

    on_error: "empty"（預設，失敗回 []，向後相容）或 "none"（失敗回 None，
    讓呼叫端能區分「查詢失敗」與「確定沒倉」——心跳倉位同步檢查用，避免 API 抖動誤報）。
    """
    symbol = symbol or SYMBOL
    global client
    _ensure_session()
    try:
        positions = client.get_position_risk(symbol=symbol)
        result = []
        for p in positions:
            amt = float(p["positionAmt"])
            if amt != 0:
                result.append({
                    "symbol": p["symbol"],
                    "side": "long" if amt > 0 else "short",
                    "position_side": p.get("positionSide", "BOTH"),
                    "size": abs(amt),
                    "entry_price": float(p["entryPrice"]),
                    "unrealized_pnl": float(p["unRealizedProfit"]),
                    "leverage": int(p.get("leverage", LEVERAGE)),
                    "mark_price": float(p["markPrice"]),
                })
        return result
    except Exception as e:
        print(f"get_positions error: {e}")
        client = new_session()
        return None if on_error == "none" else []


def get_wallet_balance():
    """查詢 USDT 錢包餘額（含已用保證金，= 幣安顯示的帳戶餘額）"""
    global client
    _ensure_session()
    try:
        account = client.account()
        for asset in account["assets"]:
            if asset["asset"] == "USDT":
                return float(asset["walletBalance"])
        return 0.0
    except Exception as e:
        print(f"get_wallet_balance error: {e}")
        send_telegram_message(f"查詢錢包餘額失敗: {e}")
        client = new_session()
        return 0.0


def get_order_commission(symbol, order_id):
    """查詢訂單的實際手續費（從 userTrades 加總）"""
    global client
    _ensure_session()
    try:
        trades = client.sign_request("GET", "/fapi/v1/userTrades", {
            "symbol": symbol,
            "orderId": int(order_id),
        })
        total_commission = 0.0
        for t in trades:
            total_commission += float(t.get("commission", 0))
        return round(total_commission, 6)
    except Exception as e:
        print(f"get_order_commission error: {e}")
        return None


def set_leverage(symbol=None, leverage=None):
    """設定槓桿"""
    symbol = symbol or SYMBOL
    leverage = leverage or LEVERAGE
    global client
    try:
        client.change_leverage(symbol=symbol, leverage=leverage)
        print(f"Leverage set to {leverage}x for {symbol}")
    except Exception as e:
        # 已經是該槓桿就會報錯，忽略
        if "No need to change" not in str(e):
            print(f"set_leverage: {e}")


# ── 精度工具 ─────────────────────────────────────────────────
def round_to_tick(price, tick_size):
    decimals = max(0, -int(math.floor(math.log10(tick_size))))
    return round(round(price / tick_size) * tick_size, decimals)


def round_to_lot(qty, qty_step, min_qty):
    decimals = max(0, -int(math.floor(math.log10(qty_step))))
    qty = round(round(qty / qty_step) * qty_step, decimals)
    return max(qty, min_qty)


# ── 下單 ─────────────────────────────────────────────────────
# Timeout 判別關鍵字（HTTP 408 + Binance code -1007）
_TIMEOUT_MARKERS = ("-1007", "408", "Timeout waiting for response", "Send status unknown")
# Hedge Mode 不匹配判別關鍵字（Binance code -4061）
_POSITION_SIDE_MISMATCH_MARKERS = ("-4061", "position side does not match")


def _looks_like_timeout(exc: Exception) -> bool:
    msg = str(exc)
    return any(m in msg for m in _TIMEOUT_MARKERS)


def _looks_like_position_side_mismatch(exc: Exception) -> bool:
    msg = str(exc)
    return any(m in msg for m in _POSITION_SIDE_MISMATCH_MARKERS)


def _try_reset_hedge_mode() -> bool:
    """偵測 -4061 後嘗試把 dualSidePosition 切回 true。
    Returns True 表示成功切換（從 false→true），False 表示已是 true 或切換失敗。
    """
    global client
    try:
        mode = client.get_position_mode()
        if mode.get("dualSidePosition"):
            return False  # 已是 hedge，但 -4061 仍出現 — 異常情況
        client.change_position_mode(dualSidePosition="true")
        print("[HEDGE MODE RESET] dualSidePosition was false, switched to true")
        return True
    except Exception as e:
        print(f"[HEDGE MODE RESET FAILED] {e}")
        return False


def _send_market_order_with_timeout_recovery(params, position_side, expected_qty,
                                             poll_count=4, poll_initial_delay=0.5):
    """
    送 MARKET 單，含兩種錯誤的恢復邏輯：
      1. 408/-1007 timeout：透過 get_position_risk 確認是否實際成交
      2. -4061 position side mismatch：自動 reset Hedge Mode 後重試一次

    Returns:
        dict: 訂單結果（成功 / timeout 後確認成交 / -4061 reset+retry 成功）
        None: 確認未成交（已 alert）
    Raises:
        Exception: 其他錯誤（非 timeout、非 -4061）— 由呼叫端處理
    """
    global client
    symbol = params["symbol"]
    try:
        return client.new_order(**params)
    except Exception as e:
        # ── -4061 路徑：Hedge Mode 被改回 one-way ──
        if _looks_like_position_side_mismatch(e):
            print(f"[ORDER -4061] {params['side']} {expected_qty} {symbol} "
                  f"({position_side}) — Hedge Mode mismatch, attempting reset")
            was_fixed = _try_reset_hedge_mode()
            if was_fixed:
                try:
                    res = client.new_order(**params)
                    print(f"[ORDER -4061 RECOVERED] retry succeeded after Hedge Mode reset")
                    try:
                        send_telegram_message(
                            f"<b>⚠️ Hedge Mode 自動修復後下單成功</b>\n"
                            f"{params['side']} {expected_qty} {symbol} ({position_side})\n"
                            f"偵測 dualSidePosition=false，已切回 true 並重試"
                        )
                    except Exception:
                        pass
                    return res
                except Exception as retry_e:
                    print(f"[ORDER -4061 RETRY FAILED] {retry_e}")
                    try:
                        send_telegram_message(
                            f"<b>🚨 Hedge Mode 修復後重試仍失敗</b>\n"
                            f"{params['side']} {expected_qty} {symbol} ({position_side})\n"
                            f"重試錯誤：{retry_e}\n"
                            f"本根 bar 跳過進場，請手動檢查"
                        )
                    except Exception:
                        pass
                    return None
            else:
                try:
                    send_telegram_message(
                        f"<b>🚨 -4061 但 Hedge Mode reset 失敗</b>\n"
                        f"{params['side']} {expected_qty} {symbol} ({position_side})\n"
                        f"dualSidePosition 查詢/設定失敗或已為 true，請手動檢查 Binance 帳戶\n"
                        f"本根 bar 跳過進場"
                    )
                except Exception:
                    pass
                return None
        if not _looks_like_timeout(e):
            raise

    # ── Timeout 路徑：訂單實際狀態未知 ──
    print(f"[ORDER TIMEOUT -1007] {params['side']} {expected_qty} {symbol} ({position_side}) — poll position")
    for attempt in range(poll_count):
        time.sleep(poll_initial_delay + attempt * 0.5)
        try:
            positions = client.get_position_risk(symbol=symbol)
            for p in positions:
                if p.get("positionSide") != position_side:
                    continue
                amt = abs(float(p.get("positionAmt", 0)))
                # 容忍 5% 步進誤差
                if amt >= float(expected_qty) * 0.95:
                    avg_p = float(p.get("entryPrice", 0))
                    print(f"[ORDER TIMEOUT RECOVERED] {position_side} position @ {avg_p:.2f} qty={amt}")
                    try:
                        send_telegram_message(
                            f"<b>ℹ️ 下單超時但已成交</b>\n"
                            f"{params['side']} {amt} {symbol} ({position_side}) @ ${avg_p:.2f}\n"
                            f"從 position 查詢恢復"
                        )
                    except Exception:
                        pass
                    return {
                        "orderId": "TIMEOUT-RECOVERED",
                        "avgPrice": str(avg_p),
                        "executedQty": str(amt),
                        "status": "FILLED",
                    }
        except Exception as poll_e:
            print(f"  position poll {attempt + 1}/{poll_count} error: {poll_e}")

    # 確認未成交
    try:
        send_telegram_message(
            f"<b>⚠️ 下單超時且無 position</b>\n"
            f"{params['side']} {expected_qty} {symbol} ({position_side})\n"
            f"-1007 Send status unknown，{poll_count} 次 poll 均無新 position\n"
            f"視為未成交，本根 bar 跳過進場"
        )
    except Exception:
        pass
    return None


def place_order(symbol, side, qty=None, stop_loss=None, take_profit=None,
                reduce_only=False, strategy_id="v3", position_side=None):
    """
    市價下單（Hedge Mode）。
    side: "BUY" or "SELL"
    qty: 下單數量，None 則自動計算
    stop_loss: 止損價格
    take_profit: 止盈價格
    reduce_only: True = 平倉單
    position_side: "LONG" or "SHORT"（Hedge Mode 必填）
                   None 時自動推導：BUY 開倉→LONG, SELL 開倉→SHORT,
                   BUY 平倉→SHORT, SELL 平倉→LONG
    """
    global client, last_trade_time

    now = time.time()
    tick_size, qty_step, min_qty = get_symbol_info(symbol)

    # 冷卻檢查（僅開倉單）
    if not reduce_only:
        cooldown_key = (strategy_id, symbol)
        if cooldown_key in last_trade_time and now - last_trade_time[cooldown_key] < COOLDOWN_SECONDS:
            print(f"Cooldown active for {strategy_id}/{symbol}")
            return None

    # 自動計算數量（含重試）
    if qty is None:
        mark_price = 0
        for _attempt in range(3):
            try:
                mark_price = float(client.mark_price(symbol=symbol)["markPrice"])
                if mark_price > 0:
                    break
            except Exception:
                time.sleep(1)
        if mark_price <= 0:
            print("Cannot get mark price after 3 attempts")
            return None
        notional = MARGIN_PER_TRADE * LEVERAGE
        qty = notional / mark_price

    qty = round_to_lot(qty, qty_step, min_qty)

    # Hedge Mode: 自動推導 positionSide
    if position_side is None:
        if not reduce_only:
            position_side = "LONG" if side.upper() == "BUY" else "SHORT"
        else:
            position_side = "SHORT" if side.upper() == "BUY" else "LONG"

    try:
        params = {
            "symbol": symbol,
            "side": side.upper(),
            "type": "MARKET",
            "quantity": qty,
            "positionSide": position_side,
        }

        res = _send_market_order_with_timeout_recovery(
            params, position_side, expected_qty=qty,
        )
        if res is None:
            # 確認未成交（已 alert）— 視為下單失敗
            return None
        order_id = res.get("orderId", "?")
        avg_price = float(res.get("avgPrice", 0))
        exec_qty = float(res.get("executedQty", 0))

        # Testnet 的 MARKET order 可能回傳 status=NEW, avgPrice=0
        # 需要等成交後再查詢一次
        if (avg_price == 0 or exec_qty == 0) and order_id != "?":
            for _poll in range(5):
                time.sleep(0.5)
                try:
                    detail = client.query_order(symbol=symbol, orderId=order_id)
                    if detail.get("status") == "FILLED":
                        avg_price = float(detail.get("avgPrice", 0))
                        exec_qty = float(detail.get("executedQty", 0))
                        res["avgPrice"] = str(avg_price)
                        res["executedQty"] = str(exec_qty)
                        res["status"] = "FILLED"
                        break
                except Exception:
                    pass

        if reduce_only:
            print(f"[平倉] {side} {symbol} qty={qty} @ {avg_price:.2f} id={order_id}")
        else:
            print(f"[開倉] {side} {symbol} qty={qty} @ {avg_price:.2f} id={order_id}")

        if not reduce_only:
            last_trade_time[(strategy_id, symbol)] = now

        # 掛 SL/TP（僅開倉單）
        if not reduce_only:
            if stop_loss:
                _place_stop_order(symbol, side, qty, stop_loss, "STOP_MARKET", tick_size, position_side)
            if take_profit:
                _place_stop_order(symbol, side, qty, take_profit, "TAKE_PROFIT_MARKET", tick_size, position_side)

        return res

    except Exception as e:
        print(f"place_order error: {e}")
        # 通知由 executor.py 統一處理
        client = new_session()
        return None


def place_tp_limit(symbol, position_side, qty, price, client_id):
    """掛指定方向的 GTC 平倉限價。保留交易所的實際數量及安全的報價刻度。"""
    _ensure_session()
    tick, _, min_qty = get_symbol_info(symbol)
    if qty < min_qty or price <= 0 or tick <= 0:
        raise ValueError("Invalid TP price or quantity")
    tick = Decimal(str(tick))
    rounding = ROUND_CEILING if position_side == "LONG" else ROUND_FLOOR
    limit = (Decimal(str(price)) / tick).to_integral_value(rounding=rounding) * tick
    return client.new_order(symbol=symbol, side="SELL" if position_side == "LONG" else "BUY",
                            positionSide=position_side, type="LIMIT", timeInForce="GTC",
                            quantity=format(Decimal(str(qty)), "f"), price=format(limit, "f"),
                            newClientOrderId=client_id)


def get_tp_limit(symbol, client_id):
    _ensure_session()
    try:
        return client.query_order(symbol=symbol, origClientOrderId=client_id)
    except Exception as exc:
        if getattr(exc, "error_code", None) == -2013:
            return None
        raise


def cancel_tp_limit(symbol, client_id):
    _ensure_session()
    client.cancel_order(symbol=symbol, origClientOrderId=client_id)


def get_exit_fills(symbol, position_side, entry_order_id, start_ms):
    _ensure_session()
    fills = client.sign_request("GET", "/fapi/v1/userTrades",
                                {"symbol": symbol, "startTime": start_ms, "limit": 1000})
    close_side = "SELL" if position_side == "LONG" else "BUY"
    return [fill for fill in fills if fill["positionSide"] == position_side
            and fill["side"] == close_side and int(fill["orderId"]) > int(entry_order_id)]


def _place_stop_order(symbol, entry_side, qty, price, order_type, tick_size,
                      position_side=None):
    """掛止損/止盈單（Algo Order API + Hedge Mode positionSide）"""
    global client
    close_side = "SELL" if entry_side.upper() == "BUY" else "BUY"
    price = round_to_tick(price, tick_size)

    # Hedge Mode: 推導 positionSide（SL/TP 對應開倉方向）
    if position_side is None:
        position_side = "LONG" if entry_side.upper() == "BUY" else "SHORT"

    try:
        params = {
            "algoType": "CONDITIONAL",
            "symbol": symbol,
            "side": close_side,
            "positionSide": position_side,
            "type": order_type,
            "triggerPrice": str(price),
            "closePosition": "true",
        }
        res = client.sign_request("POST", "/fapi/v1/algoOrder", params)
        label = "SL" if "STOP" in order_type else "TP"
        algo_id = res.get("algoId", "?")
        print(f"  {label} algo placed: {close_side} at {price} positionSide={position_side} (algoId={algo_id})")
        return res
    except Exception as e:
        print(f"  Algo stop order error ({order_type}): {e}")
        return None


def close_position(symbol=None, side=None):
    """平倉指定方向的持倉（Hedge Mode）"""
    symbol = symbol or SYMBOL
    positions = get_positions(symbol)

    for pos in positions:
        if side and pos["side"] != side:
            continue
        close_side = "SELL" if pos["side"] == "long" else "BUY"
        ps = pos.get("position_side", "LONG" if pos["side"] == "long" else "SHORT")
        place_order(symbol, close_side, qty=pos["size"], reduce_only=True, position_side=ps)


def cancel_all_orders(symbol=None, position_side=None):
    """
    取消掛單（含 algo orders）。
    position_side: "LONG"/"SHORT" 只取消該方向，None 取消全部。
    """
    symbol = symbol or SYMBOL
    global client
    ok = True

    # 取消一般掛單
    try:
        if position_side:
            # 只取消特定 positionSide 的掛單
            open_orders = client.get_orders(symbol=symbol)
            for order in open_orders:
                if order.get("positionSide") == position_side and order.get("status") in ("NEW", "PARTIALLY_FILLED"):
                    client.cancel_order(symbol=symbol, orderId=order["orderId"])
                    print(f"  Cancelled order {order['orderId']} ({position_side})")
        else:
            client.cancel_open_orders(symbol=symbol)
            print(f"All open orders cancelled for {symbol}")
    except Exception as e:
        if "No open orders" not in str(e):
            print(f"cancel_all_orders: {e}")
            ok = False

    # 取消 algo orders
    try:
        algo_orders = client.sign_request("GET", "/fapi/v1/openAlgoOrders", {
            "symbol": symbol,
            "algoType": "CONDITIONAL",
        })
        for order in algo_orders:
            if position_side and order.get("positionSide") != position_side:
                continue
            algo_id = order["algoId"]
            client.sign_request("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id})
            print(f"  Cancelled algo order {algo_id} ({order.get('positionSide')})")
    except Exception as e:
        print(f"cancel algo orders error: {e}")
        ok = False
    return ok


def get_active_sl_sides(symbol=None):
    """回傳目前掛著有效 STOP_MARKET 停損的 positionSide 集合（如 {"LONG","SHORT"}）。

    唯讀，心跳自檢用：驗證每個持倉方向都有停損掛單保護。
    回傳 None = 查詢失敗（與「空集合 = 確定沒掛單」區分，避免誤報）。
    """
    symbol = symbol or SYMBOL
    global client
    _ensure_session()
    try:
        algo_orders = client.sign_request("GET", "/fapi/v1/openAlgoOrders", {
            "symbol": symbol,
            "algoType": "CONDITIONAL",
        })
        sides = set()
        for order in algo_orders:
            if (order.get("orderType") == "STOP_MARKET"
                    and order.get("algoStatus") == "NEW"):
                sides.add(order.get("positionSide"))
        return sides
    except Exception as e:
        print(f"get_active_sl_sides error: {e}")
        client = new_session()
        return None


def update_stop_loss(symbol, new_sl, side):
    """更新止損：取消舊的 algo STOP_MARKET，掛新的（Hedge Mode）"""
    global client
    tick_size, _, _ = get_symbol_info(symbol)
    position_side = "LONG" if side == "long" else "SHORT"

    try:
        # 取消該 positionSide 的現有 algo stop orders
        algo_orders = client.sign_request("GET", "/fapi/v1/openAlgoOrders", {
            "symbol": symbol,
            "algoType": "CONDITIONAL",
        })
        for order in algo_orders:
            if (order.get("orderType") == "STOP_MARKET"
                    and order.get("positionSide") == position_side
                    and order.get("algoStatus") == "NEW"):
                algo_id = order["algoId"]
                client.sign_request("DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id})
                print(f"  Cancelled old algo SL {algo_id}")

        # 掛新的
        entry_side = "BUY" if side == "long" else "SELL"
        _place_stop_order(symbol, entry_side, 0, new_sl, "STOP_MARKET", tick_size, position_side)
    except Exception as e:
        print(f"update_stop_loss error: {e}")
        client = new_session()


# ── 測試入口 ─────────────────────────────────────────────────
if __name__ == "__main__":
    env = "TESTNET" if is_testnet else "PRODUCTION"
    print(f"=== Binance Futures ({env}) ===")
    print(f"Symbol: {SYMBOL}")

    # 測試連線
    balance = get_available_balance()
    print(f"Balance: {balance:.2f} USDT")

    # 測試商品規格
    tick, step, minq = get_symbol_info()
    print(f"Tick: {tick}, Step: {step}, MinQty: {minq}")

    # 測試持倉查詢
    positions = get_positions()
    if positions:
        for p in positions:
            print(f"Position: {p['side']} {p['size']} @ {p['entry_price']:.2f}")
    else:
        print("No open positions")

    # 設定槓桿
    set_leverage()

    print("\nReady. To test order: place_order(SYMBOL, 'BUY')")
