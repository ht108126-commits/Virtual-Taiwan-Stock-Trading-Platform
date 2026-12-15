import datetime
import math
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

TPE_TZ = datetime.timezone(datetime.timedelta(hours=8))

VALID_SIDES = ("BUY", "SELL")
VALID_ORDER_TYPES = ("LIMIT", "MARKET")
VALID_TIF = ("ROD", "IOC", "FOK")
MAX_ORDER_SHARES = 499_000


def now_taipei() -> datetime.datetime:
    """回傳目前台北時間 (UTC+8)。"""
    return datetime.datetime.now(TPE_TZ)


TW_FIXED_HOLIDAYS = {(1, 1), (2, 28), (4, 4), (4, 5), (5, 1), (10, 10)}
_WEEKDAY_NAMES = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")


def is_tw_business_day(d: datetime.date) -> bool:
    """判斷是否為台灣證券交易營業日（排除週六、週日與固定國定假日）。"""
    return d.weekday() < 5 and (d.month, d.day) not in TW_FIXED_HOLIDAYS


def add_tw_business_days(start_date: datetime.date, business_days: int) -> datetime.date:
    """從指定日期起往後推算指定數量的台股營業日。"""
    cur = start_date
    added = 0
    while added < business_days:
        cur += datetime.timedelta(days=1)
        if is_tw_business_day(cur):
            added += 1
    return cur


def compute_t2_settlement_info(trade_dt_or_str: Any) -> Dict[str, str]:
    """根據成交日期 (T日) 計算 T+1 與 T+2 交割日及法定交割扣款時間 (T+2 09:00:00)。"""
    if isinstance(trade_dt_or_str, datetime.datetime):
        t_date = trade_dt_or_str.date()
    elif isinstance(trade_dt_or_str, datetime.date):
        t_date = trade_dt_or_str
    else:
        raw = str(trade_dt_or_str or "").strip()[:10]
        try:
            t_date = datetime.date.fromisoformat(raw)
        except ValueError:
            t_date = now_taipei().date()

    t1_date = add_tw_business_days(t_date, 1)
    t2_date = add_tw_business_days(t_date, 2)
    t2_str = t2_date.isoformat()
    return {
        "trade_date": t_date.isoformat(),
        "t1_date": t1_date.isoformat(),
        "settlement_date": t2_str,
        "settlement_due_iso": f"{t2_str} 09:00:00",
        "settlement_weekday": _WEEKDAY_NAMES[t2_date.weekday()],
    }


def is_etf_symbol(symbol: str) -> bool:
    """判斷是否為台股 ETF（00 開頭代號適用 ETF 升降單位與 0.1% 證交稅）。"""
    clean = str(symbol or "").strip().upper().split(".")[0]
    return clean.startswith("00")


def get_tick_size(price: float, symbol: str = "") -> Decimal:
    """
    取得台股該價位對應之最小升降單位 (Tick Size)：
    - ETF (00 開頭)：<50 元為 0.01；>=50 元為 0.05
    - 一般股：<10 元 0.01；10~50 元 0.05；50~100 元 0.1；100~500 元 0.5；500~1000 元 1；>=1000 元 5
    """
    p = float(price)
    if is_etf_symbol(symbol):
        return Decimal("0.01") if p < 50.0 else Decimal("0.05")

    if p < 10.0:
        return Decimal("0.01")
    if p < 50.0:
        return Decimal("0.05")
    if p < 100.0:
        return Decimal("0.1")
    if p < 500.0:
        return Decimal("0.5")
    if p < 1000.0:
        return Decimal("1")
    return Decimal("5")


def step_tick_price(price: float, steps: int, symbol: str = "") -> float:
    """依台股升降單位規則加減檔位，正確處理跨級距邊界（如 100.0 往下一檔為 99.9）。"""
    cur = Decimal(str(round(float(price), 2)))
    direction = 1 if steps >= 0 else -1
    for _ in range(abs(steps)):
        probe = float(cur) if direction > 0 else max(0.01, float(cur) - 0.0001)
        tick = get_tick_size(probe, symbol)
        nxt = cur + (tick * direction)
        if nxt <= Decimal("0"):
            break
        cur = nxt
    return float(cur)


def validate_tick_size(price: float, symbol: str = "") -> Tuple[bool, str]:
    """檢核價格是否符合台股升降單位 (Tick Size)。"""
    try:
        p = float(price)
    except (TypeError, ValueError):
        return False, "委託價格格式不正確"

    if not math.isfinite(p) or p <= 0:
        return False, "委託價格必須大於 0"

    dec_p = Decimal(str(round(p, 4)))
    tick = get_tick_size(float(dec_p), symbol)
    if dec_p % tick != 0:
        return (
            False,
            f"委託價格 NT${p:,.2f} 不符合台股升降單位（該價位每檔需為 {tick} 元的整數倍）",
        )
    return True, ""


def determine_market_session(
    orderbook: Optional[Dict[str, Any]],
    odd_lot: bool,
    now_dt: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """
    依據台北時間與證交所即時行情日期／撮合狀態旗標，判定真實市場交易時段：
    - 整股盤中逐筆：09:00:00 ~ 13:24:59 (ip == "0")
    - 收盤集合競價：13:25:00 ~ 13:29:59
    - 盤中零股：09:00 ~ 09:09:59 收單；09:10:00 ~ 13:30:00 集合競價
    - 盤後／週末／國定假日（證交所 quote_date != 今日）：休市預約委託
    """
    if now_dt is None:
        dt = now_taipei()
    elif now_dt.tzinfo is None:
        dt = now_dt.replace(tzinfo=TPE_TZ)
    else:
        dt = now_dt.astimezone(TPE_TZ)

    today_str = dt.strftime("%Y-%m-%d")
    ob = orderbook or {}
    quote_date = str(ob.get("quote_date") or "")
    status_flag = str(ob.get("status_flag", "0"))
    sec = dt.hour * 3600 + dt.minute * 60 + dt.second

    if dt.weekday() >= 5:
        return {
            "session": "CLOSED",
            "label": "週末休市（預約委託）",
            "can_match_now": False,
            "is_reservation": True,
        }

    # 08:30 之後若證交所報價日期仍非今日（例如國定假日／颱風假），判定為休市日
    if sec >= 8 * 3600 + 30 * 60 and quote_date and quote_date != today_str:
        return {
            "session": "CLOSED",
            "label": "台股休市日（預約委託）",
            "can_match_now": False,
            "is_reservation": True,
        }

    # 08:30:00 ~ 08:59:59 開盤前試撮收單
    if 8 * 3600 + 30 * 60 <= sec < 9 * 3600:
        return {
            "session": "PRE_OPEN",
            "label": "開盤前集合競價收單（09:00 開盤）",
            "can_match_now": False,
            "is_reservation": False,
        }

    if odd_lot:
        if 9 * 3600 <= sec < 9 * 3600 + 10 * 60:
            return {
                "session": "ODD_PRE_OPEN",
                "label": "盤中零股收單期（09:10 起撮合）",
                "can_match_now": False,
                "is_reservation": False,
            }
        if 9 * 3600 + 10 * 60 <= sec <= 13 * 3600 + 30 * 60:
            if status_flag in ("1", "2"):
                return {
                    "session": "HALTED",
                    "label": "瞬間價格穩定措施・暫緩撮合",
                    "can_match_now": False,
                    "is_reservation": False,
                }
            return {
                "session": "ODD_MATCHING",
                "label": "盤中零股集合競價",
                "can_match_now": True,
                "is_reservation": False,
            }
        return {
            "session": "CLOSED",
            "label": "盤後休市（預約委託）",
            "can_match_now": False,
            "is_reservation": True,
        }

    # 整股交易時段
    if 9 * 3600 <= sec < 13 * 3600 + 25 * 60:
        if status_flag in ("1", "2"):
            return {
                "session": "HALTED",
                "label": "瞬間價格穩定措施・暫緩撮合",
                "can_match_now": False,
                "is_reservation": False,
            }
        if status_flag in ("4", "5"):
            return {
                "session": "TRIAL",
                "label": "集合競價試撮中",
                "can_match_now": False,
                "is_reservation": False,
            }
        return {
            "session": "CONTINUOUS",
            "label": "盤中逐筆撮合",
            "can_match_now": True,
            "is_reservation": False,
        }

    if 13 * 3600 + 25 * 60 <= sec < 13 * 3600 + 30 * 60:
        return {
            "session": "CLOSING_AUCTION",
            "label": "收盤前集合競價（13:30 撮合）",
            "can_match_now": False,
            "is_reservation": False,
        }

    return {
        "session": "CLOSED",
        "label": "盤後休市（預約委託）",
        "can_match_now": False,
        "is_reservation": True,
    }


def validate_order_params(
    symbol: str,
    side: str,
    order_type: str,
    time_in_force: str,
    quantity: int,
    limit_price: Optional[float],
    orderbook: Dict[str, Any],
    session_info: Dict[str, Any],
) -> Tuple[bool, str]:
    """依真實台股制度檢核委託參數、股數規則、Tick Size 與漲跌停範圍。"""
    side_u = str(side or "").upper()
    ot_u = str(order_type or "").upper()
    tif_u = str(time_in_force or "").upper()

    if side_u not in VALID_SIDES:
        return False, "無效的買賣別（僅支援 BUY / SELL）"
    if ot_u not in VALID_ORDER_TYPES:
        return False, "無效的委託價格類型（僅支援 LIMIT 限價 / MARKET 市價）"
    if tif_u not in VALID_TIF:
        return False, "無效的委託條件（僅支援 ROD / IOC / FOK）"

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return False, "委託股數必須為大於 0 的整數"
    if quantity > MAX_ORDER_SHARES:
        return False, f"單筆委託上限為 499 張 ({MAX_ORDER_SHARES:,} 股)"

    if quantity >= 1000 and quantity % 1000 != 0:
        return (
            False,
            "台股整股委託須為 1,000 股（1 張）之整數倍；零股（1~999 股）請分開下單",
        )

    odd_lot = quantity < 1000
    if odd_lot and (ot_u != "LIMIT" or tif_u != "ROD"):
        return False, "台股盤中零股交易僅接受「ROD 限價單」，不支援市價單或 IOC / FOK"

    if not session_info.get("can_match_now"):
        if ot_u == "MARKET" or tif_u in ("IOC", "FOK"):
            return (
                False,
                f"目前為「{session_info.get('label', '非連續撮合時段')}」，依台股規則不接受市價單或 IOC / FOK，僅接受 ROD 限價單",
            )

    if ot_u == "LIMIT":
        if limit_price is None:
            return False, "限價委託必須指定委託價格"
        ok_tick, tick_msg = validate_tick_size(limit_price, symbol)
        if not ok_tick:
            return False, tick_msg

        if not session_info.get("is_reservation"):
            limit_up = orderbook.get("limit_up")
            limit_down = orderbook.get("limit_down")
            if limit_up is not None and limit_down is not None:
                p_val = float(limit_price)
                if p_val > float(limit_up) or p_val < float(limit_down):
                    return (
                        False,
                        f"委託價格 NT${p_val:,.2f} 超出當日漲跌停範圍（NT${float(limit_down):,.2f} ~ NT${float(limit_up):,.2f}）",
                    )

    return True, ""


def _resolve_market_resting_price(
    side: str,
    fills: List[Dict[str, Any]],
    orderbook: Dict[str, Any],
) -> Optional[float]:
    """計算市價 ROD 單未完全成交時轉為掛單的法定基準限價。"""
    if side == "BUY":
        if orderbook.get("limit_up") is not None:
            return float(orderbook["limit_up"])
    else:
        if orderbook.get("limit_down") is not None:
            return float(orderbook["limit_down"])

    if fills:
        return float(fills[-1]["price"])
    if orderbook.get("last_trade_price") is not None:
        return float(orderbook["last_trade_price"])
    return None


def match_order(
    side: str,
    order_type: str,
    time_in_force: str,
    quantity: int,
    limit_price: Optional[float],
    orderbook: Dict[str, Any],
    session_info: Dict[str, Any],
    closing_settlement: bool = False,
) -> Dict[str, Any]:
    """
    對接真實證交所最佳五檔簿進行穿價滑價撮合：
    - BUY 吃 asks（價格由低至高）
    - SELL 吃 bids（價格由高至低）
    - 絕不捏造第六檔或假量
    """
    side_u = side.upper()
    ot_u = order_type.upper()
    tif_u = time_in_force.upper()
    lim_p = round(float(limit_price), 2) if (ot_u == "LIMIT" and limit_price is not None) else None

    if closing_settlement and ot_u == "LIMIT" and lim_p is not None:
        close_p = orderbook.get("last_trade_price")
        if close_p is not None:
            cp = float(close_p)
            can_fill_close = (side_u == "BUY" and lim_p > cp) or (
                side_u == "SELL" and lim_p < cp
            )
            if can_fill_close:
                return {
                    "action": "FILLED",
                    "fills": [{"price": cp, "quantity": quantity}],
                    "filled_qty": quantity,
                    "remaining_qty": 0,
                    "resting_limit_price": lim_p,
                    "reason": f"收盤集合競價以真實收盤價 NT${cp:,.2f} 成交",
                }

    if not session_info.get("can_match_now"):
        return {
            "action": "PENDING",
            "fills": [],
            "filled_qty": 0,
            "remaining_qty": quantity,
            "resting_limit_price": lim_p,
            "reason": f"目前為「{session_info.get('label', '非連續撮合時段')}」，委託單已送入掛單池等待開盤/競價撮合",
        }

    book_side = orderbook.get("asks", []) if side_u == "BUY" else orderbook.get("bids", [])
    fills: List[Dict[str, Any]] = []
    remaining = quantity

    for level in book_side:
        if remaining <= 0:
            break
        lvl_price = float(level["price"])
        lvl_shares = int(level["shares"])
        if lvl_shares <= 0:
            continue

        if ot_u == "LIMIT" and lim_p is not None:
            if side_u == "BUY" and lvl_price > lim_p:
                break
            if side_u == "SELL" and lvl_price < lim_p:
                break

        take = min(remaining, lvl_shares)
        fills.append({"price": lvl_price, "quantity": take})
        remaining -= take

    # 若五檔快照未吃單（例如零股或 5 秒間真實最新成交價已嚴格穿透我方限價且對手未鎖死）
    if not fills and ot_u == "LIMIT" and lim_p is not None and book_side:
        last_p = orderbook.get("last_trade_price")
        last_v = orderbook.get("last_trade_vol") or 0
        if last_p is not None and last_v > 0:
            lp = float(last_p)
            if (side_u == "BUY" and lp < lim_p) or (side_u == "SELL" and lp > lim_p):
                fills.append({"price": lp, "quantity": quantity})
                remaining = 0

    filled_qty = quantity - remaining

    if tif_u == "FOK":
        if remaining > 0:
            avail = sum(int(lvl["shares"]) for lvl in book_side if (
                ot_u == "MARKET"
                or lim_p is None
                or (side_u == "BUY" and float(lvl["price"]) <= lim_p)
                or (side_u == "SELL" and float(lvl["price"]) >= lim_p)
            ))
            return {
                "action": "CANCELLED",
                "fills": [],
                "filled_qty": 0,
                "remaining_qty": 0,
                "resting_limit_price": lim_p,
                "reason": f"FOK 條件未滿足：五檔可成交量僅 {avail:,} 股，不足委託 {quantity:,} 股，已整筆取消",
            }
        return {
            "action": "FILLED",
            "fills": fills,
            "filled_qty": filled_qty,
            "remaining_qty": 0,
            "resting_limit_price": lim_p,
            "reason": "FOK 全部成交",
        }

    if tif_u == "IOC":
        if filled_qty == 0:
            reason = (
                "目前市場鎖死或最佳五檔無符合價格之對手掛單，IOC 委託已立即取消"
            )
            return {
                "action": "CANCELLED",
                "fills": [],
                "filled_qty": 0,
                "remaining_qty": 0,
                "resting_limit_price": lim_p,
                "reason": reason,
            }
        if remaining > 0:
            return {
                "action": "PARTIAL_CANCELLED",
                "fills": fills,
                "filled_qty": filled_qty,
                "remaining_qty": remaining,
                "resting_limit_price": lim_p,
                "reason": f"IOC 部份成交 {filled_qty:,} 股，五檔深度不足剩餘 {remaining:,} 股已自動取消",
            }
        return {
            "action": "FILLED",
            "fills": fills,
            "filled_qty": filled_qty,
            "remaining_qty": 0,
            "resting_limit_price": lim_p,
            "reason": "IOC 全部成交",
        }

    # ROD
    if filled_qty == quantity:
        return {
            "action": "FILLED",
            "fills": fills,
            "filled_qty": filled_qty,
            "remaining_qty": 0,
            "resting_limit_price": lim_p,
            "reason": "ROD 全部成交",
        }

    resting_p = lim_p
    if ot_u == "MARKET":
        resting_p = _resolve_market_resting_price(side_u, fills, orderbook)
        if resting_p is None:
            if filled_qty == 0:
                return {
                    "action": "CANCELLED",
                    "fills": [],
                    "filled_qty": 0,
                    "remaining_qty": 0,
                    "resting_limit_price": None,
                    "reason": "市價單無法取得對手五檔或漲跌停基準價，委託已取消",
                }
            return {
                "action": "PARTIAL_CANCELLED",
                "fills": fills,
                "filled_qty": filled_qty,
                "remaining_qty": remaining,
                "resting_limit_price": None,
                "reason": f"市價 ROD 成交 {filled_qty:,} 股，剩餘部分無有效基準價已取消",
            }

    action = "PARTIAL_PENDING" if filled_qty > 0 else "PENDING"
    lock_note = ""
    if not book_side:
        lock_note = "（目前對手五檔無掛單／可能漲跌停鎖死，轉入排隊掛單）"
    reason = (
        f"ROD 部份成交 {filled_qty:,} 股，剩餘 {remaining:,} 股以 NT${resting_p:,.2f} 掛單排隊中{lock_note}"
        if filled_qty > 0
        else f"委託未立即穿價，已以 NT${resting_p:,.2f} 進入當日 ROD 掛單池{lock_note}"
    )
    return {
        "action": action,
        "fills": fills,
        "filled_qty": filled_qty,
        "remaining_qty": remaining,
        "resting_limit_price": resting_p,
        "reason": reason,
    }
