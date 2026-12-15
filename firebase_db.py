import os
import json
import math
import time
import uuid
import hashlib
import datetime
import pathlib
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional, Tuple

import firebase_admin
from firebase_admin import credentials, firestore, auth
from werkzeug.security import generate_password_hash, check_password_hash
import twse_matching

_db = None
_is_mock = False
_firebase_error: Optional[str] = None
_last_probe_failure_at: float = 0.0
_FIRESTORE_RETRY_COOLDOWN = 30.0
_mock_file = pathlib.Path(__file__).resolve().parent / "local_dev_store.json"
_mock_lock = threading.Lock()
_io_pool = ThreadPoolExecutor(max_workers=12)

TW_FEE_RATE = 0.001425
TW_STOCK_TAX_RATE = 0.003
TW_ETF_TAX_RATE = 0.001


def get_fee_discount() -> float:
    """取得台股手續費折扣（預設 6 折 0.6，可透過環境變數 TW_FEE_DISCOUNT 調整）。"""
    try:
        val = float(os.environ.get("TW_FEE_DISCOUNT", "0.6"))
        return val if 0.0 <= val <= 1.0 else 0.6
    except ValueError:
        return 0.6


def is_service_account_available() -> bool:
    """檢查 serviceAccountKey.json 或 Cloud Run ADC 環境是否存在"""
    base_dir = pathlib.Path(__file__).resolve().parent
    key_path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_KEY") or str(base_dir / "serviceAccountKey.json")
    return bool(os.path.exists(key_path) or os.environ.get("K_SERVICE") or os.environ.get("GOOGLE_CLOUD_PROJECT"))


def is_mock_mode() -> bool:
    """回傳目前是否運作於本地模擬資料庫模式"""
    get_db()
    return _is_mock


def get_firebase_error() -> Optional[str]:
    """回傳初始化或連線 Firebase 時發生的錯誤摘要（若有）"""
    return _firebase_error


def get_db():
    global _db, _is_mock, _firebase_error, _last_probe_failure_at
    if _db is not None:
        return _db
    if _is_mock:
        if _firebase_error is None or (time.monotonic() - _last_probe_failure_at) < _FIRESTORE_RETRY_COOLDOWN:
            return None

    if os.environ.get("USE_MOCK_DB", "False").lower() == "true":
        _is_mock = True
        _firebase_error = None
        print("[Firebase 提示] USE_MOCK_DB=True，已啟用本地資料庫模擬模式 (local_dev_store.json)。")
        return None

    base_dir = pathlib.Path(__file__).resolve().parent
    key_path = os.environ.get("FIREBASE_SERVICE_ACCOUNT_KEY") or str(base_dir / "serviceAccountKey.json")
    has_key_file = os.path.exists(key_path)
    has_adc_env = bool(os.environ.get("K_SERVICE") or os.environ.get("GOOGLE_CLOUD_PROJECT"))

    if has_key_file or has_adc_env:
        try:
            if not firebase_admin._apps:
                if has_key_file:
                    cred = credentials.Certificate(key_path)
                    firebase_admin.initialize_app(cred)
                else:
                    firebase_admin.initialize_app()
            client = firestore.client()
            # 實際探測 Firestore 權限與連線狀態（firestore.client() 本身不會發送網路請求）
            client.collection("_health").document("_ping").get(timeout=5)
            _db = client
            _is_mock = False
            _firebase_error = None
            _last_probe_failure_at = 0.0
            print("[Firebase] 成功連結至 Google Cloud Firestore 雲端資料庫。")
            return _db
        except Exception as e:
            _firebase_error = str(e)
            _last_probe_failure_at = time.monotonic()
            if os.environ.get("FIREBASE_REQUIRED", "False").lower() == "true":
                raise
            print(f"[Firebase 警告] Cloud Firestore 無法存取 ({e})，自動切換至本地模擬模式 (local_dev_store.json)。")
            _db = None
            _is_mock = True
            return None

    _is_mock = True
    _firebase_error = None
    print("[Firebase 提示] 未檢測到有效的 serviceAccountKey.json，已啟用本地資料庫模擬模式 (local_dev_store.json)。")
    return None


# ==================== 本地模擬資料庫操作 ==================== #

def _load_mock_data() -> Dict[str, Any]:
    if not _mock_file.exists():
        initial = {"users": {}, "holdings": {}, "transactions": {}, "orders": {}}
        _save_mock_data(initial)
        return initial
    try:
        with open(_mock_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("users", {})
            data.setdefault("holdings", {})
            data.setdefault("transactions", {})
            data.setdefault("orders", {})
            return data
    except Exception:
        return {"users": {}, "holdings": {}, "transactions": {}, "orders": {}}


def _save_mock_data(data: Dict[str, Any]):
    with open(_mock_file, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ==================== 認證權杖驗證 ==================== #

def verify_firebase_token(id_token: str) -> Optional[Dict[str, Any]]:
    """驗證前端 Firebase Client 傳來的 ID Token，回傳解碼後的 claims"""
    get_db()
    if not _is_mock:
        try:
            return auth.verify_id_token(id_token, check_revoked=True)
        except Exception as e:
            print(f"[Firebase Auth] Token 驗證失敗: {e}")
            return None

    # 本地測試模式：使用穩定 sha256 雜湊避免重啟後 uid 改變
    if id_token.startswith("demo_token_") or id_token == "mock_id_token":
        return {
            "uid": "demo_user_tw_stock",
            "email": "trader@virtual.tw",
        }
    digest = hashlib.sha256(id_token.encode("utf-8")).hexdigest()[:12]
    return {
        "uid": f"user_{digest}",
        "email": "user@tw-stock.dev",
    }


def register_mock_user(email: str, password: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """本地模擬模式註冊帳號（儲存於 local_dev_store.json）"""
    normalized_email = email.strip().lower()
    with _mock_lock:
        data = _load_mock_data()
        auth_users = data.setdefault("mock_auth", {})
        if normalized_email in auth_users:
            return False, "此電子郵件已存在，請直接登入", None

        uid = "local_" + hashlib.sha256(normalized_email.encode("utf-8")).hexdigest()[:12]
        auth_users[normalized_email] = {
            "uid": uid,
            "email": normalized_email,
            "password_hash": generate_password_hash(password),
        }
        users = data.setdefault("users", {})
        if uid not in users:
            users[uid] = {
                "uid": uid,
                "email": normalized_email,
                "cash_balance": 1000000.0,
                "created_at": twse_matching.now_taipei().isoformat(),
            }
        _save_mock_data(data)
        return True, "註冊成功！即將前往儀表板", {"uid": uid, "email": normalized_email}


def authenticate_mock_user(email: str, password: str) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """本地模擬模式驗證電子郵件與密碼"""
    normalized_email = email.strip().lower()
    with _mock_lock:
        data = _load_mock_data()
        record = data.get("mock_auth", {}).get(normalized_email)
        if not record or not check_password_hash(record.get("password_hash", ""), password):
            return False, "電子郵件或密碼不正確", None
        return True, "登入成功！", {"uid": record["uid"], "email": record["email"]}


# ==================== 使用者資料 CRUD ==================== #

def init_user_profile(uid: str, email: str) -> Dict[str, Any]:
    """建立或取得使用者資料，新帳號初始化 1,000,000 NTD 虛擬資產"""
    db = get_db()
    if not _is_mock:
        user_ref = db.collection("users").document(uid)
        doc = user_ref.get()
        if not doc.exists:
            initial_data = {
                "uid": uid,
                "email": email,
                "cash_balance": 1000000.0,
                "created_at": firestore.SERVER_TIMESTAMP,
            }
            user_ref.set(initial_data)
            return {"uid": uid, "email": email, "cash_balance": 1000000.0}
        return doc.to_dict()

    with _mock_lock:
        data = _load_mock_data()
        users = data.setdefault("users", {})
        if uid not in users:
            users[uid] = {
                "uid": uid,
                "email": email,
                "cash_balance": 1000000.0,
                "created_at": twse_matching.now_taipei().isoformat(),
            }
            _save_mock_data(data)
        return users[uid]


def get_user_profile(uid: str) -> Optional[Dict[str, Any]]:
    """取得使用者基本資訊與可用現金餘額"""
    db = get_db()
    if not _is_mock:
        doc = db.collection("users").document(uid).get()
        return doc.to_dict() if doc.exists else None

    with _mock_lock:
        data = _load_mock_data()
        return data.get("users", {}).get(uid)


def get_user_holdings(uid: str) -> List[Dict[str, Any]]:
    """取得使用者的所有持股狀況 (total_quantity > 0)"""
    db = get_db()
    if not _is_mock:
        holdings_ref = db.collection("users").document(uid).collection("holdings")
        docs = holdings_ref.stream()
        holdings = []
        for doc in docs:
            d = doc.to_dict()
            qty = int(d.get("total_quantity", 0))
            if qty > 0:
                holdings.append({
                    "symbol": d.get("symbol") or doc.id.replace("_", "."),
                    "total_quantity": qty,
                    "average_cost": float(d.get("average_cost", 0.0)),
                })
        return holdings

    with _mock_lock:
        data = _load_mock_data()
        user_holdings = data.get("holdings", {}).get(uid, {})
        result = []
        for sym, val in user_holdings.items():
            qty = int(val.get("total_quantity", 0))
            if qty > 0:
                result.append({
                    "symbol": val.get("symbol", sym),
                    "total_quantity": qty,
                    "average_cost": float(val.get("average_cost", 0.0)),
                })
        return result


def _format_taipei_timestamp(ts: Any) -> str:
    """將 Firestore 回傳之 UTC 時間轉換為台北時間 (UTC+8) 格式化字串。"""
    if isinstance(ts, datetime.datetime):
        dt = (
            ts.replace(tzinfo=datetime.timezone.utc)
            if ts.tzinfo is None
            else ts
        )
        return dt.astimezone(twse_matching.TPE_TZ).strftime("%Y-%m-%d %H:%M:%S")
    if hasattr(ts, "strftime"):
        return ts.strftime("%Y-%m-%d %H:%M:%S")
    return str(ts)


def get_user_transactions(uid: str, limit: int = 50) -> List[Dict[str, Any]]:
    """取得使用者的歷史交易記錄"""
    db = get_db()
    if not _is_mock:
        tx_ref = (
            db.collection("users")
            .document(uid)
            .collection("transactions")
            .order_by("timestamp", direction=firestore.Query.DESCENDING)
            .limit(limit)
        )
        transactions = []
        for doc in tx_ref.stream():
            d = doc.to_dict()
            ts = d.get("timestamp")
            time_str = _format_taipei_timestamp(ts)
            transactions.append({
                "id": doc.id,
                "symbol": d.get("symbol"),
                "type": d.get("type"),
                "quantity": d.get("quantity"),
                "price": d.get("price"),
                "total_amount": d.get("total_amount"),
                "fee": d.get("fee", 0),
                "tax": d.get("tax", 0),
                "net_amount": d.get("net_amount", d.get("total_amount")),
                "realized_pnl": d.get("realized_pnl"),
                "timestamp": time_str,
                "trade_date": d.get("trade_date") or time_str[:10],
                "settlement_date": d.get("settlement_date") or time_str[:10],
                "settlement_due_iso": d.get("settlement_due_iso") or time_str,
                "settlement_status": d.get("settlement_status", "SETTLED"),
                "settled_at_iso": d.get("settled_at_iso"),
            })
        return transactions

    with _mock_lock:
        data = _load_mock_data()
        user_txs = data.get("transactions", {}).get(uid, [])
        sorted_txs = sorted(user_txs, key=lambda x: x.get("timestamp", ""), reverse=True)
        normalized = []
        for tx in sorted_txs[:limit]:
            row = dict(tx)
            ts_str = str(row.get("timestamp") or "")
            row.setdefault("trade_date", ts_str[:10])
            row.setdefault("settlement_date", ts_str[:10])
            row.setdefault("settlement_due_iso", ts_str)
            row.setdefault("settlement_status", "SETTLED")
            row.setdefault("settled_at_iso", None)
            normalized.append(row)
        return normalized


# ==================== 下單撮合交易業務邏輯 ==================== #

def _compute_trade_outcome(
    symbol: str,
    trade_type: str,
    quantity: int,
    price: float,
    current_cash: float,
    current_qty: int,
    current_avg_cost: float,
) -> Dict[str, Any]:
    """
    計算台股買賣交易結果（含手續費、證交稅、加權平均成本與已實現損益）。
    條件不符時拋出 ValueError。
    """
    gross_amount = round(quantity * price, 2)
    min_fee = 1 if quantity < 1000 else 20
    fee = max(min_fee, math.floor(gross_amount * TW_FEE_RATE * get_fee_discount()))

    if trade_type == "BUY":
        tax = 0
        net_amount = round(gross_amount + fee, 2)
        if current_cash < net_amount:
            raise ValueError(
                f"現金餘額不足！需要 NT${net_amount:,.2f} (含手續費 NT${fee:,})，目前餘額 NT${current_cash:,.2f}"
            )
        new_cash = round(current_cash - net_amount, 2)
        new_qty = current_qty + quantity
        new_avg_cost = round(((current_qty * current_avg_cost) + net_amount) / new_qty, 2)
        realized_pnl = None
    else:  # SELL
        if current_qty < quantity:
            raise ValueError(f"持股庫存不足！欲賣出 {quantity:,} 股，目前持有 {current_qty:,} 股")
        clean_code = symbol.split(".")[0]
        tax_rate = TW_ETF_TAX_RATE if clean_code.startswith("00") else TW_STOCK_TAX_RATE
        tax = math.floor(gross_amount * tax_rate)
        net_amount = round(gross_amount - fee - tax, 2)
        new_cash = round(current_cash + net_amount, 2)
        new_qty = current_qty - quantity
        new_avg_cost = 0.0 if new_qty == 0 else current_avg_cost
        realized_pnl = round(net_amount - (current_avg_cost * quantity), 2)

    return {
        "gross_amount": gross_amount,
        "fee": fee,
        "tax": tax,
        "net_amount": net_amount,
        "new_cash": new_cash,
        "new_qty": new_qty,
        "new_avg_cost": new_avg_cost,
        "realized_pnl": realized_pnl,
    }


def execute_trade(
    uid: str, symbol: str, trade_type: str, quantity: int, price: float
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    執行股票買進或賣出交易：
    - BUY: 驗證現金足夠（含手續費）、扣減現金、計算含費加權平均成本、更新持股與交易紀錄
    - SELL: 驗證庫存足夠、計算手續費與證交稅、增加實收現金、計算已實現損益、更新持股與交易紀錄
    """
    trade_type = trade_type.upper()
    if trade_type not in ["BUY", "SELL"]:
        return False, "無效的交易類型", {}

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return False, "交易股數必須大於 0", {}

    if price <= 0:
        return False, "股票價格無效", {}

    db = get_db()
    action = "買進" if trade_type == "BUY" else "賣出"

    # 1. 真實 Firebase Firestore 交易 (ACID)
    if not _is_mock:
        user_ref = db.collection("users").document(uid)
        clean_sym = symbol.replace(".", "_")
        holding_ref = user_ref.collection("holdings").document(clean_sym)
        tx_coll_ref = user_ref.collection("transactions")

        @firestore.transactional
        def _trade_transaction(transaction):
            user_snap = user_ref.get(transaction=transaction)
            if not user_snap.exists:
                raise ValueError("查無使用者帳號")

            current_cash = float(user_snap.to_dict().get("cash_balance", 0.0))
            holding_snap = holding_ref.get(transaction=transaction)
            holding_data = holding_snap.to_dict() if holding_snap.exists else {}
            current_qty = int(holding_data.get("total_quantity", 0))
            current_avg_cost = float(holding_data.get("average_cost", 0.0))

            outcome = _compute_trade_outcome(
                symbol, trade_type, quantity, price, current_cash, current_qty, current_avg_cost
            )

            transaction.update(user_ref, {"cash_balance": outcome["new_cash"]})
            if outcome["new_qty"] == 0:
                transaction.delete(holding_ref)
                holding_res = {"symbol": symbol, "total_quantity": 0, "average_cost": 0.0}
            else:
                holding_payload = {
                    "symbol": symbol,
                    "total_quantity": outcome["new_qty"],
                    "average_cost": outcome["new_avg_cost"],
                    "updated_at": firestore.SERVER_TIMESTAMP,
                }
                transaction.set(holding_ref, holding_payload)
                holding_res = {
                    "symbol": symbol,
                    "total_quantity": outcome["new_qty"],
                    "average_cost": outcome["new_avg_cost"],
                }

            new_tx = tx_coll_ref.document()
            transaction.set(new_tx, {
                "symbol": symbol,
                "type": trade_type,
                "quantity": quantity,
                "price": price,
                "total_amount": outcome["gross_amount"],
                "fee": outcome["fee"],
                "tax": outcome["tax"],
                "net_amount": outcome["net_amount"],
                "realized_pnl": outcome["realized_pnl"],
                "timestamp": firestore.SERVER_TIMESTAMP,
            })
            return {
                "cash_balance": outcome["new_cash"],
                "holding": holding_res,
                "fee": outcome["fee"],
                "tax": outcome["tax"],
                "net_amount": outcome["net_amount"],
                "realized_pnl": outcome["realized_pnl"],
            }

        try:
            res = _trade_transaction(db.transaction())
            return True, f"成功{action} {symbol} 共 {quantity:,} 股 (成交單價 NT${price:,.2f}，手續費 NT${res['fee']:,}" + (f"，證交稅 NT${res['tax']:,}" if res["tax"] else "") + ")", res
        except Exception as e:
            return False, str(e), {}

    # 2. 本地模擬開發模式交易
    with _mock_lock:
        data = _load_mock_data()
        users = data.setdefault("users", {})
        user = users.get(uid)
        if not user:
            user = {
                "uid": uid,
                "email": "demo@tw-stock.dev",
                "cash_balance": 1000000.0,
                "created_at": twse_matching.now_taipei().isoformat(),
            }
            users[uid] = user

        current_cash = float(user.get("cash_balance", 0.0))
        user_holdings = data.setdefault("holdings", {}).setdefault(uid, {})
        current_holding = user_holdings.get(symbol, {"total_quantity": 0, "average_cost": 0.0})
        current_qty = int(current_holding.get("total_quantity", 0))
        current_avg_cost = float(current_holding.get("average_cost", 0.0))

        try:
            outcome = _compute_trade_outcome(
                symbol, trade_type, quantity, price, current_cash, current_qty, current_avg_cost
            )
        except ValueError as e:
            return False, str(e), {}

        user["cash_balance"] = outcome["new_cash"]
        if outcome["new_qty"] == 0:
            user_holdings.pop(symbol, None)
            holding_res = {"symbol": symbol, "total_quantity": 0, "average_cost": 0.0}
        else:
            user_holdings[symbol] = {
                "symbol": symbol,
                "total_quantity": outcome["new_qty"],
                "average_cost": outcome["new_avg_cost"],
            }
            holding_res = user_holdings[symbol]

        tx_list = data.setdefault("transactions", {}).setdefault(uid, [])
        now_str = twse_matching.now_taipei().strftime("%Y-%m-%d %H:%M:%S")
        tx_list.append({
            "id": str(uuid.uuid4())[:8],
            "symbol": symbol,
            "type": trade_type,
            "quantity": quantity,
            "price": price,
            "total_amount": outcome["gross_amount"],
            "fee": outcome["fee"],
            "tax": outcome["tax"],
            "net_amount": outcome["net_amount"],
            "realized_pnl": outcome["realized_pnl"],
            "timestamp": now_str,
        })

        _save_mock_data(data)

    return True, f"成功{action} {symbol} 共 {quantity:,} 股 (成交單價 NT${price:,.2f}，手續費 NT${outcome['fee']:,}" + (f"，證交稅 NT${outcome['tax']:,}" if outcome["tax"] else "") + ")", {
        "cash_balance": outcome["new_cash"],
        "holding": holding_res,
        "fee": outcome["fee"],
        "tax": outcome["tax"],
        "net_amount": outcome["net_amount"],
        "realized_pnl": outcome["realized_pnl"],
    }


# ==================== 台股真實五檔委託單與圈存交割機制 ==================== #

_ACTIVE_ORDER_STATUSES = ("PENDING", "PARTIAL_PENDING")


def _calc_fee(gross_amount: float, quantity: int) -> int:
    if quantity <= 0 or gross_amount <= 0:
        return 0
    min_fee = 1 if quantity < 1000 else 20
    return max(min_fee, math.floor(gross_amount * TW_FEE_RATE * get_fee_discount()))


def _calc_tax(symbol: str, gross_amount: float, side: str) -> int:
    if side != "SELL" or gross_amount <= 0:
        return 0
    clean_code = symbol.split(".")[0]
    tax_rate = TW_ETF_TAX_RATE if clean_code.startswith("00") else TW_STOCK_TAX_RATE
    return math.floor(gross_amount * tax_rate)


def _calc_buy_reserve(limit_price: Optional[float], quantity: int) -> float:
    if limit_price is None or quantity <= 0:
        return 0.0
    gross = round(float(limit_price) * quantity, 2)
    return round(gross + _calc_fee(gross, quantity), 2)


def _calc_fills_settlement(
    symbol: str,
    side: str,
    fills: List[Dict[str, Any]],
    current_qty: int,
    current_avg_cost: float,
) -> Dict[str, Any]:
    """依真實五檔逐檔成交明細，計算加權均價、手續費、證交稅與 T 日持倉變動（現金採 T+2 交割）。"""
    filled_qty = sum(int(f["quantity"]) for f in fills)
    gross = round(sum(float(f["price"]) * int(f["quantity"]) for f in fills), 2)
    avg_fill_price = round(gross / filled_qty, 4) if filled_qty > 0 else 0.0
    fee = _calc_fee(gross, filled_qty) if filled_qty > 0 else 0
    tax = _calc_tax(symbol, gross, side) if filled_qty > 0 else 0

    if side == "BUY":
        net_amount = round(gross + fee, 2) if filled_qty > 0 else 0.0
        if filled_qty > 0:
            new_qty = current_qty + filled_qty
            new_avg_cost = round(((current_qty * current_avg_cost) + net_amount) / new_qty, 2)
        else:
            new_qty = current_qty
            new_avg_cost = current_avg_cost
        realized_pnl = None
    else:  # SELL
        if current_qty < filled_qty:
            raise ValueError(
                f"持股庫存不足！欲賣出交割 {filled_qty:,} 股，目前持有 {current_qty:,} 股"
            )
        net_amount = round(gross - fee - tax, 2) if filled_qty > 0 else 0.0
        new_qty = current_qty - filled_qty
        new_avg_cost = 0.0 if new_qty == 0 else current_avg_cost
        realized_pnl = (
            round(net_amount - (current_avg_cost * filled_qty), 2)
            if filled_qty > 0
            else None
        )

    return {
        "filled_qty": filled_qty,
        "gross_amount": gross,
        "avg_fill_price": avg_fill_price,
        "fee": fee,
        "tax": tax,
        "net_amount": net_amount,
        "new_qty": new_qty,
        "new_avg_cost": new_avg_cost,
        "realized_pnl": realized_pnl,
    }


def _compute_buying_power(
    bank_cash: float,
    orders: List[Dict[str, Any]],
    txs: List[Dict[str, Any]],
    exclude_order_id: Optional[str] = None,
) -> Dict[str, float]:
    """計算考量 T+2 待交割應收/應付款與買單圈存後的目前可用下單購買力。"""
    other_reserved = 0.0
    for o in orders:
        if o.get("status") not in _ACTIVE_ORDER_STATUSES:
            continue
        if o.get("side") == "BUY" and o.get("id") != exclude_order_id:
            other_reserved += float(o.get("reserved_cash", 0.0))

    t2_payable = 0.0
    t2_receivable = 0.0
    for t in txs:
        if t.get("settlement_status") != "PENDING_T2":
            continue
        amt = float(t.get("net_amount", 0.0))
        if t.get("type") == "BUY":
            t2_payable += amt
        elif t.get("type") == "SELL":
            t2_receivable += amt

    t2_net = round(t2_receivable - t2_payable, 2)
    available_cash = round(bank_cash + t2_net - other_reserved, 2)
    return {
        "other_reserved": round(other_reserved, 2),
        "t2_payable": round(t2_payable, 2),
        "t2_receivable": round(t2_receivable, 2),
        "t2_net": t2_net,
        "available_cash": available_cash,
    }


def _build_t2_schedule(bank_cash: float, txs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """彙整尚未交割 (PENDING_T2) 之每日交割應收應付明細與預估交割後餘額。"""
    grouped: Dict[str, Dict[str, Any]] = {}
    for t in txs:
        if t.get("settlement_status") != "PENDING_T2":
            continue
        s_date = str(t.get("settlement_date") or "")
        if not s_date:
            continue
        bucket = grouped.setdefault(
            s_date,
            {
                "settlement_date": s_date,
                "settlement_due_iso": str(t.get("settlement_due_iso") or f"{s_date} 09:00:00"),
                "trade_dates_set": set(),
                "buy_payable": 0.0,
                "sell_receivable": 0.0,
                "tx_count": 0,
            },
        )
        t_date = str(t.get("trade_date") or "")
        if t_date:
            bucket["trade_dates_set"].add(t_date)
        amt = float(t.get("net_amount", 0.0))
        if t.get("type") == "BUY":
            bucket["buy_payable"] = round(bucket["buy_payable"] + amt, 2)
        elif t.get("type") == "SELL":
            bucket["sell_receivable"] = round(bucket["sell_receivable"] + amt, 2)
        bucket["tx_count"] += 1

    schedule: List[Dict[str, Any]] = []
    running_cash = float(bank_cash)
    for s_date in sorted(grouped.keys()):
        b = grouped[s_date]
        net_amt = round(b["sell_receivable"] - b["buy_payable"], 2)
        running_cash = round(running_cash + net_amt, 2)
        schedule.append(
            {
                "settlement_date": s_date,
                "settlement_due_iso": b["settlement_due_iso"],
                "trade_dates": sorted(b["trade_dates_set"]),
                "buy_payable": b["buy_payable"],
                "sell_receivable": b["sell_receivable"],
                "net_amount": net_amt,
                "projected_bank_balance": running_cash,
                "tx_count": b["tx_count"],
            }
        )
    return schedule


def get_user_orders(uid: str, limit: int = 30) -> List[Dict[str, Any]]:
    """取得使用者的台股委託單列表（依建立時間倒序）。"""
    db = get_db()
    if not _is_mock:
        orders_ref = (
            db.collection("users")
            .document(uid)
            .collection("orders")
            .order_by("created_at_iso", direction=firestore.Query.DESCENDING)
            .limit(limit)
        )
        orders: List[Dict[str, Any]] = []
        for doc in orders_ref.stream():
            d = doc.to_dict() or {}
            d["id"] = d.get("id") or doc.id
            orders.append(d)
        return orders

    with _mock_lock:
        data = _load_mock_data()
        user_orders = list(data.get("orders", {}).get(uid, []))
        user_orders.sort(key=lambda x: x.get("created_at_iso", ""), reverse=True)
        return user_orders[:limit]


def get_user_workspace_data(
    uid: str, orders_limit: int = 100, txs_limit: int = 100
) -> Dict[str, Any]:
    """單次併發撈取使用者設定、持股、委託單與成交紀錄，避免多次往返重複查 Firestore。"""
    f_user = _io_pool.submit(get_user_profile, uid)
    f_holdings = _io_pool.submit(get_user_holdings, uid)
    f_orders = _io_pool.submit(get_user_orders, uid, orders_limit)
    f_txs = _io_pool.submit(get_user_transactions, uid, txs_limit)
    return {
        "user": f_user.result(),
        "holdings": f_holdings.result(),
        "orders": f_orders.result(),
        "transactions": f_txs.result(),
    }


def get_user_reserved_summary(
    uid: str,
    symbol: Optional[str] = None,
    user: Optional[Dict[str, Any]] = None,
    orders: Optional[List[Dict[str, Any]]] = None,
    txs: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """統計交割戶存款、T+2 待交割款項、買賣圈存額度與可用下單購買力。"""
    if user is None or orders is None or txs is None:
        f_u = _io_pool.submit(get_user_profile, uid) if user is None else None
        f_o = _io_pool.submit(get_user_orders, uid, 100) if orders is None else None
        f_t = _io_pool.submit(get_user_transactions, uid, 100) if txs is None else None
        if f_u is not None:
            user = f_u.result()
        if f_o is not None:
            orders = f_o.result()
        if f_t is not None:
            txs = f_t.result()

    bank_cash = float(user.get("cash_balance", 0.0)) if user else 0.0

    reserved_sell_qty = 0
    for o in orders:
        if (
            o.get("status") in _ACTIVE_ORDER_STATUSES
            and o.get("side") == "SELL"
            and symbol
            and o.get("symbol") == symbol
        ):
            reserved_sell_qty += int(o.get("remaining_quantity", 0))

    bp = _compute_buying_power(bank_cash, orders, txs)
    schedule = _build_t2_schedule(bank_cash, txs)

    return {
        "bank_cash_balance": bank_cash,
        "total_reserved_cash": bp["other_reserved"],
        "reserved_sell_qty": reserved_sell_qty,
        "t2_pending_payable": bp["t2_payable"],
        "t2_pending_receivable": bp["t2_receivable"],
        "t2_net_settlement": bp["t2_net"],
        "available_cash": bp["available_cash"],
        "t2_schedule": schedule,
    }


def settle_t2_transactions(
    uid: str,
    now_dt: Optional[datetime.datetime] = None,
    preloaded_txs: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    結算已到期（now >= T+2 09:00:00）的 PENDING_T2 交割款項：
    - 依交割日順序先入帳賣出應收，再扣減買進應付
    - 買進扣款時若交割戶存款不足則標記為 DEFAULTED (違約交割)
    """
    dt = now_dt or twse_matching.now_taipei()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=twse_matching.TPE_TZ)
    else:
        dt = dt.astimezone(twse_matching.TPE_TZ)
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")

    txs = preloaded_txs if preloaded_txs is not None else get_user_transactions(uid, limit=100)
    due_txs = [
        t
        for t in txs
        if t.get("settlement_status") == "PENDING_T2"
        and str(t.get("settlement_due_iso") or "") <= now_iso
    ]
    if not due_txs:
        return []

    db = get_db()
    if not _is_mock:
        user_ref = db.collection("users").document(uid)
        tx_coll = user_ref.collection("transactions")

        @firestore.transactional
        def _settle_tx(transaction):
            user_snap = user_ref.get(transaction=transaction)
            if not user_snap.exists:
                return []
            running_cash = float(user_snap.to_dict().get("cash_balance", 0.0))

            all_snaps = list(
                tx_coll.order_by("timestamp", direction=firestore.Query.DESCENDING)
                .limit(100)
                .get(transaction=transaction)
            )
            pending_items = []
            for snap in all_snaps:
                td = snap.to_dict() or {}
                if (
                    td.get("settlement_status") == "PENDING_T2"
                    and str(td.get("settlement_due_iso") or "") <= now_iso
                ):
                    pending_items.append((snap.reference, snap.id, td))

            if not pending_items:
                return []

            pending_items.sort(
                key=lambda x: (
                    str(x[2].get("settlement_date") or ""),
                    0 if x[2].get("type") == "SELL" else 1,
                    str(x[2].get("settlement_due_iso") or ""),
                )
            )

            settled_results = []
            for ref, doc_id, td in pending_items:
                amt = float(td.get("net_amount", 0.0))
                if td.get("type") == "SELL":
                    running_cash = round(running_cash + amt, 2)
                    next_status = "SETTLED"
                else:
                    if running_cash >= amt:
                        running_cash = round(running_cash - amt, 2)
                        next_status = "SETTLED"
                    else:
                        running_cash = round(running_cash - amt, 2)
                        next_status = "DEFAULTED"
                transaction.update(
                    ref,
                    {"settlement_status": next_status, "settled_at_iso": now_iso},
                )
                row = dict(td)
                row["id"] = doc_id
                row["settlement_status"] = next_status
                row["settled_at_iso"] = now_iso
                settled_results.append(row)

            transaction.update(user_ref, {"cash_balance": running_cash})
            return settled_results

        return _settle_tx(db.transaction())

    with _mock_lock:
        data = _load_mock_data()
        user = data.setdefault("users", {}).get(uid)
        if not user:
            return []
        running_cash = float(user.get("cash_balance", 0.0))
        user_txs = data.setdefault("transactions", {}).setdefault(uid, [])
        due_indices = [
            i
            for i, td in enumerate(user_txs)
            if td.get("settlement_status") == "PENDING_T2"
            and str(td.get("settlement_due_iso") or "") <= now_iso
        ]
        if not due_indices:
            return []

        due_indices.sort(
            key=lambda i: (
                str(user_txs[i].get("settlement_date") or ""),
                0 if user_txs[i].get("type") == "SELL" else 1,
                str(user_txs[i].get("settlement_due_iso") or ""),
            )
        )

        settled_results = []
        for idx in due_indices:
            td = user_txs[idx]
            amt = float(td.get("net_amount", 0.0))
            if td.get("type") == "SELL":
                running_cash = round(running_cash + amt, 2)
                next_status = "SETTLED"
            else:
                if running_cash >= amt:
                    running_cash = round(running_cash - amt, 2)
                    next_status = "SETTLED"
                else:
                    running_cash = round(running_cash - amt, 2)
                    next_status = "DEFAULTED"
            td["settlement_status"] = next_status
            td["settled_at_iso"] = now_iso
            settled_results.append(dict(td))

        user["cash_balance"] = running_cash
        _save_mock_data(data)
        return settled_results


def submit_twse_order(
    uid: str,
    symbol: str,
    side: str,
    order_type: str,
    time_in_force: str,
    quantity: int,
    limit_price: Optional[float],
    orderbook: Dict[str, Any],
    session_info: Dict[str, Any],
    now_dt: Optional[datetime.datetime] = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """
    依台灣證交所真實五檔與交易制度執行委託檢核、五檔穿價撮合與資金／庫存圈存：
    - 立即成交與部分成交依實際五檔滑價結算
    - ROD 未成交餘額寫入 orders 委託池並圈存現金（買）或可用庫存（賣）
    - IOC/FOK 未滿足條件依真實規則取消
    """
    side_u = str(side or "").upper()
    ot_u = str(order_type or "").upper()
    tif_u = str(time_in_force or "").upper()

    ok_val, val_msg = twse_matching.validate_order_params(
        symbol=symbol,
        side=side_u,
        order_type=ot_u,
        time_in_force=tif_u,
        quantity=quantity,
        limit_price=limit_price,
        orderbook=orderbook,
        session_info=session_info,
    )
    if not ok_val:
        return False, val_msg, {}

    match_res = twse_matching.match_order(
        side=side_u,
        order_type=ot_u,
        time_in_force=tif_u,
        quantity=quantity,
        limit_price=limit_price,
        orderbook=orderbook,
        session_info=session_info,
    )

    action = match_res["action"]
    fills = match_res["fills"]
    filled_qty = int(match_res["filled_qty"])
    remaining_qty = int(match_res["remaining_qty"])
    resting_limit_price = match_res["resting_limit_price"]
    reason = match_res["reason"]

    odd_lot = quantity < 1000
    dt = now_dt or twse_matching.now_taipei()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=twse_matching.TPE_TZ)
    else:
        dt = dt.astimezone(twse_matching.TPE_TZ)
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")
    order_id = str(uuid.uuid4())[:10]
    target_session = (
        "NEXT_OPEN"
        if session_info.get("is_reservation")
        else (orderbook.get("quote_date") or dt.strftime("%Y-%m-%d"))
    )

    is_active_pending = action in ("PENDING", "PARTIAL_PENDING")
    reserve_cash = (
        _calc_buy_reserve(resting_limit_price, remaining_qty)
        if (side_u == "BUY" and is_active_pending)
        else 0.0
    )
    t2_info = twse_matching.compute_t2_settlement_info(now_iso[:10])

    base_order = {
        "id": order_id,
        "symbol": symbol,
        "side": side_u,
        "order_type": ot_u,
        "time_in_force": tif_u,
        "odd_lot": odd_lot,
        "requested_quantity": quantity,
        "filled_quantity": filled_qty,
        "remaining_quantity": remaining_qty if is_active_pending else 0,
        "limit_price": resting_limit_price,
        "avg_fill_price": 0.0,
        "fills": fills,
        "reserved_cash": reserve_cash,
        "status": action,
        "target_session": target_session,
        "created_quote_date": orderbook.get("quote_date") or dt.strftime("%Y-%m-%d"),
        "status_note": reason,
        "created_at_iso": now_iso,
        "updated_at_iso": now_iso,
    }

    db = get_db()
    if not _is_mock:
        user_ref = db.collection("users").document(uid)
        clean_sym = symbol.replace(".", "_")
        holding_ref = user_ref.collection("holdings").document(clean_sym)
        orders_coll = user_ref.collection("orders")
        order_ref = orders_coll.document(order_id)
        tx_coll_ref = user_ref.collection("transactions")

        @firestore.transactional
        def _order_tx(transaction):
            user_snap = user_ref.get(transaction=transaction)
            if not user_snap.exists:
                raise ValueError("查無使用者帳號")

            current_cash = float(user_snap.to_dict().get("cash_balance", 0.0))
            holding_snap = holding_ref.get(transaction=transaction)
            holding_data = holding_snap.to_dict() if holding_snap.exists else {}
            current_qty = int(holding_data.get("total_quantity", 0))
            current_avg_cost = float(holding_data.get("average_cost", 0.0))

            existing_orders = [
                (o_snap.to_dict() or {})
                for o_snap in orders_coll.order_by(
                    "created_at_iso", direction=firestore.Query.DESCENDING
                )
                .limit(100)
                .get(transaction=transaction)
            ]
            existing_txs = [
                (t_snap.to_dict() or {})
                for t_snap in tx_coll_ref.order_by(
                    "timestamp", direction=firestore.Query.DESCENDING
                )
                .limit(100)
                .get(transaction=transaction)
            ]

            reserved_sell_qty = sum(
                int(od.get("remaining_quantity", 0))
                for od in existing_orders
                if od.get("symbol") == symbol
                and od.get("side") == "SELL"
                and od.get("status") in _ACTIVE_ORDER_STATUSES
            )

            if side_u == "SELL" and action != "CANCELLED":
                avail_qty = current_qty - reserved_sell_qty
                needed_qty = filled_qty + (remaining_qty if is_active_pending else 0)
                if avail_qty < needed_qty:
                    raise ValueError(
                        f"可用庫存不足！目前持有 {current_qty:,} 股，其中 {reserved_sell_qty:,} 股已掛賣單圈存中，僅剩 {max(0, avail_qty):,} 股可委託"
                    )

            settlement = _calc_fills_settlement(
                symbol=symbol,
                side=side_u,
                fills=fills,
                current_qty=current_qty,
                current_avg_cost=current_avg_cost,
            )

            bp = _compute_buying_power(current_cash, existing_orders, existing_txs)
            total_needed = round(settlement["net_amount"] + reserve_cash, 2)
            if side_u == "BUY" and action != "CANCELLED":
                if bp["available_cash"] < total_needed:
                    raise ValueError(
                        f"可用購買力不足！本次買進與掛單圈存共需 NT${total_needed:,.2f}，可用購買力 NT${bp['available_cash']:,.2f}（交割戶存款 NT${current_cash:,.2f}、T+2 待交割淨額 NT${bp['t2_net']:+,.0f}）"
                    )

            base_order["avg_fill_price"] = settlement["avg_fill_price"]

            if action != "CANCELLED" and filled_qty > 0:
                if settlement["new_qty"] == 0:
                    transaction.delete(holding_ref)
                    holding_res = {
                        "symbol": symbol,
                        "total_quantity": 0,
                        "average_cost": 0.0,
                    }
                else:
                    holding_payload = {
                        "symbol": symbol,
                        "total_quantity": settlement["new_qty"],
                        "average_cost": settlement["new_avg_cost"],
                        "updated_at": firestore.SERVER_TIMESTAMP,
                    }
                    transaction.set(holding_ref, holding_payload)
                    holding_res = {
                        "symbol": symbol,
                        "total_quantity": settlement["new_qty"],
                        "average_cost": settlement["new_avg_cost"],
                    }

                new_tx = tx_coll_ref.document()
                transaction.set(
                    new_tx,
                    {
                        "symbol": symbol,
                        "type": side_u,
                        "quantity": filled_qty,
                        "price": settlement["avg_fill_price"],
                        "total_amount": settlement["gross_amount"],
                        "fee": settlement["fee"],
                        "tax": settlement["tax"],
                        "net_amount": settlement["net_amount"],
                        "realized_pnl": settlement["realized_pnl"],
                        "order_type": ot_u,
                        "time_in_force": tif_u,
                        "fills": fills,
                        "order_id": order_id,
                        "trade_date": t2_info["trade_date"],
                        "settlement_date": t2_info["settlement_date"],
                        "settlement_due_iso": t2_info["settlement_due_iso"],
                        "settlement_status": "PENDING_T2",
                        "settled_at_iso": None,
                        "timestamp": firestore.SERVER_TIMESTAMP,
                    },
                )
            else:
                holding_res = {
                    "symbol": symbol,
                    "total_quantity": current_qty,
                    "average_cost": current_avg_cost,
                }

            order_payload = dict(base_order)
            order_payload["timestamp"] = firestore.SERVER_TIMESTAMP
            transaction.set(order_ref, order_payload)

            new_t2_payable = bp["t2_payable"] + (
                settlement["net_amount"] if (action != "CANCELLED" and filled_qty > 0 and side_u == "BUY") else 0.0
            )
            new_t2_receivable = bp["t2_receivable"] + (
                settlement["net_amount"] if (action != "CANCELLED" and filled_qty > 0 and side_u == "SELL") else 0.0
            )
            new_t2_net = round(new_t2_receivable - new_t2_payable, 2)
            new_reserved_all = round(bp["other_reserved"] + (reserve_cash if action != "CANCELLED" else 0.0), 2)
            new_available = round(current_cash + new_t2_net - new_reserved_all, 2)

            return {
                "cash_balance": current_cash,
                "available_cash": new_available,
                "t2_pending_payable": round(new_t2_payable, 2),
                "t2_pending_receivable": round(new_t2_receivable, 2),
                "t2_net_settlement": new_t2_net,
                "settlement_date": t2_info["settlement_date"] if filled_qty > 0 else None,
                "settlement_due_iso": t2_info["settlement_due_iso"] if filled_qty > 0 else None,
                "holding": holding_res,
                "fee": settlement["fee"],
                "tax": settlement["tax"],
                "net_amount": settlement["net_amount"],
                "realized_pnl": settlement["realized_pnl"],
                "order": base_order,
            }

        try:
            res = _order_tx(db.transaction())
            if action == "CANCELLED":
                return False, reason, res
            msg = reason
            if filled_qty > 0:
                msg = f"{reason}（交割款 NT${res['net_amount']:,.0f} 將於 {t2_info['settlement_date']} 09:00 T+2 扣款／入帳）"
            return True, msg, res
        except Exception as e:
            return False, str(e), {}

    # 本地模擬模式
    with _mock_lock:
        data = _load_mock_data()
        users = data.setdefault("users", {})
        user = users.get(uid)
        if not user:
            user = {
                "uid": uid,
                "email": "demo@tw-stock.dev",
                "cash_balance": 1000000.0,
                "created_at": now_iso,
            }
            users[uid] = user

        current_cash = float(user.get("cash_balance", 0.0))
        user_holdings = data.setdefault("holdings", {}).setdefault(uid, {})
        current_holding = user_holdings.get(
            symbol, {"total_quantity": 0, "average_cost": 0.0}
        )
        current_qty = int(current_holding.get("total_quantity", 0))
        current_avg_cost = float(current_holding.get("average_cost", 0.0))
        user_orders = data.setdefault("orders", {}).setdefault(uid, [])
        tx_list = data.setdefault("transactions", {}).setdefault(uid, [])

        reserved_sell_qty = sum(
            int(o.get("remaining_quantity", 0))
            for o in user_orders
            if o.get("symbol") == symbol
            and o.get("side") == "SELL"
            and o.get("status") in _ACTIVE_ORDER_STATUSES
        )

        if side_u == "SELL" and action != "CANCELLED":
            avail_qty = current_qty - reserved_sell_qty
            needed_qty = filled_qty + (remaining_qty if is_active_pending else 0)
            if avail_qty < needed_qty:
                return (
                    False,
                    f"可用庫存不足！目前持有 {current_qty:,} 股，其中 {reserved_sell_qty:,} 股已掛賣單圈存中，僅剩 {max(0, avail_qty):,} 股可委託",
                    {},
                )

        try:
            settlement = _calc_fills_settlement(
                symbol=symbol,
                side=side_u,
                fills=fills,
                current_qty=current_qty,
                current_avg_cost=current_avg_cost,
            )
        except ValueError as e:
            return False, str(e), {}

        bp = _compute_buying_power(current_cash, user_orders, tx_list)
        total_needed = round(settlement["net_amount"] + reserve_cash, 2)
        if side_u == "BUY" and action != "CANCELLED":
            if bp["available_cash"] < total_needed:
                return (
                    False,
                    f"可用購買力不足！本次買進與掛單圈存共需 NT${total_needed:,.2f}，可用購買力 NT${bp['available_cash']:,.2f}（交割戶存款 NT${current_cash:,.2f}、T+2 待交割淨額 NT${bp['t2_net']:+,.0f}）",
                    {},
                )

        base_order["avg_fill_price"] = settlement["avg_fill_price"]
        user_orders.append(dict(base_order))

        if action == "CANCELLED":
            _save_mock_data(data)
            return False, reason, {"order": base_order}

        if filled_qty > 0:
            if settlement["new_qty"] == 0:
                user_holdings.pop(symbol, None)
                holding_res = {
                    "symbol": symbol,
                    "total_quantity": 0,
                    "average_cost": 0.0,
                }
            else:
                user_holdings[symbol] = {
                    "symbol": symbol,
                    "total_quantity": settlement["new_qty"],
                    "average_cost": settlement["new_avg_cost"],
                }
                holding_res = user_holdings[symbol]

            tx_list.append(
                {
                    "id": str(uuid.uuid4())[:8],
                    "symbol": symbol,
                    "type": side_u,
                    "quantity": filled_qty,
                    "price": settlement["avg_fill_price"],
                    "total_amount": settlement["gross_amount"],
                    "fee": settlement["fee"],
                    "tax": settlement["tax"],
                    "net_amount": settlement["net_amount"],
                    "realized_pnl": settlement["realized_pnl"],
                    "order_type": ot_u,
                    "time_in_force": tif_u,
                    "fills": fills,
                    "order_id": order_id,
                    "trade_date": t2_info["trade_date"],
                    "settlement_date": t2_info["settlement_date"],
                    "settlement_due_iso": t2_info["settlement_due_iso"],
                    "settlement_status": "PENDING_T2",
                    "settled_at_iso": None,
                    "timestamp": now_iso,
                }
            )
        else:
            holding_res = {
                "symbol": symbol,
                "total_quantity": current_qty,
                "average_cost": current_avg_cost,
            }

        _save_mock_data(data)

    new_bp = _compute_buying_power(current_cash, user_orders, tx_list)
    msg = reason
    if filled_qty > 0:
        msg = f"{reason}（交割款 NT${settlement['net_amount']:,.0f} 將於 {t2_info['settlement_date']} 09:00 T+2 扣款／入帳）"

    return True, msg, {
        "cash_balance": current_cash,
        "available_cash": new_bp["available_cash"],
        "t2_pending_payable": new_bp["t2_payable"],
        "t2_pending_receivable": new_bp["t2_receivable"],
        "t2_net_settlement": new_bp["t2_net"],
        "settlement_date": t2_info["settlement_date"] if filled_qty > 0 else None,
        "settlement_due_iso": t2_info["settlement_due_iso"] if filled_qty > 0 else None,
        "holding": holding_res,
        "fee": settlement["fee"],
        "tax": settlement["tax"],
        "net_amount": settlement["net_amount"],
        "realized_pnl": settlement["realized_pnl"],
        "order": base_order,
    }


def _resolve_order_state(
    uid: str,
    order_id: str,
    new_status: str,
    note: str,
    now_iso: str,
    fills: Optional[List[Dict[str, Any]]] = None,
    new_remaining_qty: int = 0,
    new_target_session: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """在 ACID Transaction 內更新委託單狀態（過期、撤單、拒單或對價成交交割，採 T+2 交割）。"""
    fills = fills or []
    fill_qty_now = sum(int(f["quantity"]) for f in fills)
    t2_info = twse_matching.compute_t2_settlement_info(now_iso[:10])
    db = get_db()

    if not _is_mock:
        user_ref = db.collection("users").document(uid)
        orders_coll = user_ref.collection("orders")
        order_ref = orders_coll.document(order_id)
        tx_coll_ref = user_ref.collection("transactions")

        @firestore.transactional
        def _resolve_tx(transaction):
            order_snap = order_ref.get(transaction=transaction)
            if not order_snap.exists:
                raise ValueError("找不到該筆委託單")
            od = order_snap.to_dict() or {}
            if od.get("status") not in _ACTIVE_ORDER_STATUSES:
                raise ValueError("此委託單已結案或已撤單，無法重複操作")

            user_snap = user_ref.get(transaction=transaction)
            if not user_snap.exists:
                raise ValueError("查無使用者帳號")

            sym = od["symbol"]
            clean_sym = sym.replace(".", "_")
            holding_ref = user_ref.collection("holdings").document(clean_sym)
            holding_snap = holding_ref.get(transaction=transaction)
            holding_data = holding_snap.to_dict() if holding_snap.exists else {}

            existing_orders = [
                (o_snap.to_dict() or {})
                for o_snap in orders_coll.order_by(
                    "created_at_iso", direction=firestore.Query.DESCENDING
                )
                .limit(100)
                .get(transaction=transaction)
            ]
            existing_txs = [
                (t_snap.to_dict() or {})
                for t_snap in tx_coll_ref.order_by(
                    "timestamp", direction=firestore.Query.DESCENDING
                )
                .limit(100)
                .get(transaction=transaction)
            ]

            current_cash = float(user_snap.to_dict().get("cash_balance", 0.0))
            current_qty = int(holding_data.get("total_quantity", 0))
            current_avg_cost = float(holding_data.get("average_cost", 0.0))

            still_active = new_status in _ACTIVE_ORDER_STATUSES
            next_reserved = (
                _calc_buy_reserve(od.get("limit_price"), new_remaining_qty)
                if (od.get("side") == "BUY" and still_active and new_remaining_qty > 0)
                else 0.0
            )

            settlement = _calc_fills_settlement(
                symbol=sym,
                side=od["side"],
                fills=fills,
                current_qty=current_qty,
                current_avg_cost=current_avg_cost,
            )

            bp = _compute_buying_power(
                current_cash, existing_orders, existing_txs, exclude_order_id=order_id
            )
            if od.get("side") == "BUY" and (fill_qty_now > 0 or next_reserved > 0):
                if bp["available_cash"] < round(settlement["net_amount"] + next_reserved, 2):
                    raise ValueError("可用購買力不足以完成此次撮合交割")

            if fill_qty_now > 0:
                if settlement["new_qty"] == 0:
                    transaction.delete(holding_ref)
                else:
                    transaction.set(
                        holding_ref,
                        {
                            "symbol": sym,
                            "total_quantity": settlement["new_qty"],
                            "average_cost": settlement["new_avg_cost"],
                            "updated_at": firestore.SERVER_TIMESTAMP,
                        },
                    )

                new_tx = tx_coll_ref.document()
                transaction.set(
                    new_tx,
                    {
                        "symbol": sym,
                        "type": od["side"],
                        "quantity": fill_qty_now,
                        "price": settlement["avg_fill_price"],
                        "total_amount": settlement["gross_amount"],
                        "fee": settlement["fee"],
                        "tax": settlement["tax"],
                        "net_amount": settlement["net_amount"],
                        "realized_pnl": settlement["realized_pnl"],
                        "order_type": od.get("order_type", "LIMIT"),
                        "time_in_force": od.get("time_in_force", "ROD"),
                        "fills": fills,
                        "order_id": order_id,
                        "trade_date": t2_info["trade_date"],
                        "settlement_date": t2_info["settlement_date"],
                        "settlement_due_iso": t2_info["settlement_due_iso"],
                        "settlement_status": "PENDING_T2",
                        "settled_at_iso": None,
                        "timestamp": firestore.SERVER_TIMESTAMP,
                    },
                )

            all_fills = list(od.get("fills") or []) + fills
            total_filled = sum(int(f["quantity"]) for f in all_fills)
            total_gross = sum(float(f["price"]) * int(f["quantity"]) for f in all_fills)
            avg_all = round(total_gross / total_filled, 4) if total_filled > 0 else 0.0

            update_fields = {
                "status": new_status,
                "status_note": note,
                "filled_quantity": total_filled,
                "remaining_quantity": new_remaining_qty if still_active else 0,
                "reserved_cash": next_reserved,
                "fills": all_fills,
                "avg_fill_price": avg_all,
                "updated_at_iso": now_iso,
            }
            if new_target_session is not None:
                update_fields["target_session"] = new_target_session

            transaction.update(order_ref, update_fields)
            merged = dict(od)
            merged.update(update_fields)
            merged["cash_balance"] = current_cash
            return merged

        return _resolve_tx(db.transaction())

    # 本地模擬模式
    with _mock_lock:
        data = _load_mock_data()
        user = data.setdefault("users", {}).get(uid)
        if not user:
            raise ValueError("查無使用者帳號")

        user_orders = data.setdefault("orders", {}).setdefault(uid, [])
        od = next((x for x in user_orders if x.get("id") == order_id), None)
        if not od:
            raise ValueError("找不到該筆委託單")
        if od.get("status") not in _ACTIVE_ORDER_STATUSES:
            raise ValueError("此委託單已結案或已撤單，無法重複操作")

        sym = od["symbol"]
        user_holdings = data.setdefault("holdings", {}).setdefault(uid, {})
        current_holding = user_holdings.get(
            sym, {"total_quantity": 0, "average_cost": 0.0}
        )
        current_cash = float(user.get("cash_balance", 0.0))
        current_qty = int(current_holding.get("total_quantity", 0))
        current_avg_cost = float(current_holding.get("average_cost", 0.0))
        tx_list = data.setdefault("transactions", {}).setdefault(uid, [])

        still_active = new_status in _ACTIVE_ORDER_STATUSES
        next_reserved = (
            _calc_buy_reserve(od.get("limit_price"), new_remaining_qty)
            if (od.get("side") == "BUY" and still_active and new_remaining_qty > 0)
            else 0.0
        )

        settlement = _calc_fills_settlement(
            symbol=sym,
            side=od["side"],
            fills=fills,
            current_qty=current_qty,
            current_avg_cost=current_avg_cost,
        )

        bp = _compute_buying_power(
            current_cash, user_orders, tx_list, exclude_order_id=order_id
        )
        if od.get("side") == "BUY" and (fill_qty_now > 0 or next_reserved > 0):
            if bp["available_cash"] < round(settlement["net_amount"] + next_reserved, 2):
                raise ValueError("可用購買力不足以完成此次撮合交割")

        if fill_qty_now > 0:
            if settlement["new_qty"] == 0:
                user_holdings.pop(sym, None)
            else:
                user_holdings[sym] = {
                    "symbol": sym,
                    "total_quantity": settlement["new_qty"],
                    "average_cost": settlement["new_avg_cost"],
                }

            tx_list.append(
                {
                    "id": str(uuid.uuid4())[:8],
                    "symbol": sym,
                    "type": od["side"],
                    "quantity": fill_qty_now,
                    "price": settlement["avg_fill_price"],
                    "total_amount": settlement["gross_amount"],
                    "fee": settlement["fee"],
                    "tax": settlement["tax"],
                    "net_amount": settlement["net_amount"],
                    "realized_pnl": settlement["realized_pnl"],
                    "order_type": od.get("order_type", "LIMIT"),
                    "time_in_force": od.get("time_in_force", "ROD"),
                    "fills": fills,
                    "order_id": order_id,
                    "trade_date": t2_info["trade_date"],
                    "settlement_date": t2_info["settlement_date"],
                    "settlement_due_iso": t2_info["settlement_due_iso"],
                    "settlement_status": "PENDING_T2",
                    "settled_at_iso": None,
                    "timestamp": now_iso,
                }
            )

        all_fills = list(od.get("fills") or []) + fills
        total_filled = sum(int(f["quantity"]) for f in all_fills)
        total_gross = sum(float(f["price"]) * int(f["quantity"]) for f in all_fills)
        avg_all = round(total_gross / total_filled, 4) if total_filled > 0 else 0.0

        od["status"] = new_status
        od["status_note"] = note
        od["filled_quantity"] = total_filled
        od["remaining_quantity"] = new_remaining_qty if still_active else 0
        od["reserved_cash"] = next_reserved
        od["fills"] = all_fills
        od["avg_fill_price"] = avg_all
        od["updated_at_iso"] = now_iso
        if new_target_session is not None:
            od["target_session"] = new_target_session

        _save_mock_data(data)
        res = dict(od)
        res["cash_balance"] = current_cash
        return res


def cancel_order(
    uid: str, order_id: str, now_dt: Optional[datetime.datetime] = None
) -> Tuple[bool, str, Dict[str, Any]]:
    """手動刪除掛單中的委託單，並立即釋放圈存購買力／解除庫存圈存。"""
    dt = now_dt or twse_matching.now_taipei()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=twse_matching.TPE_TZ)
    else:
        dt = dt.astimezone(twse_matching.TPE_TZ)
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")

    try:
        updated = _resolve_order_state(
            uid=uid,
            order_id=order_id,
            new_status="CANCELLED",
            note="使用者手動刪單，已釋放圈存購買力／解除庫存圈存",
            now_iso=now_iso,
            fills=[],
            new_remaining_qty=0,
        )
        summary = get_user_reserved_summary(uid)
        return True, "委託單已刪除，圈存額度已釋放", {
            "order": updated,
            "cash_balance": summary["bank_cash_balance"],
            "available_cash": summary["available_cash"],
            "reserved_cash": summary["total_reserved_cash"],
        }
    except Exception as e:
        return False, str(e), {}


def sync_pending_orders(
    uid: str,
    orderbook_fetcher,
    now_dt: Optional[datetime.datetime] = None,
    preloaded_orders: Optional[List[Dict[str, Any]]] = None,
    preloaded_txs: Optional[List[Dict[str, Any]]] = None,
    shared_ob_cache: Optional[Dict[Tuple[str, bool], Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """
    對活躍掛單與 T+2 到期帳務執行真實規則結算：
    0. 優先結算已到期 (now >= T+2 09:00:00) 之 PENDING_T2 交割款項
    1. 當日 ROD 收盤未成交（13:35 後或跨日）自動失效 EXPIRED 並釋放圈存購買力
    2. 預約單於新交易日開市時補驗真實漲跌停，超出者自動 REJECTED 釋放購買力
    3. 盤中即時比對最新真實五檔（或 13:30~13:35 收盤價），符合條件即刻撮合並建立 T+2 交割
    """
    dt = now_dt or twse_matching.now_taipei()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=twse_matching.TPE_TZ)
    else:
        dt = dt.astimezone(twse_matching.TPE_TZ)

    settle_t2_transactions(uid, now_dt=dt, preloaded_txs=preloaded_txs)

    orders = preloaded_orders if preloaded_orders is not None else get_user_orders(uid, limit=100)
    active_orders = [o for o in orders if o.get("status") in _ACTIVE_ORDER_STATUSES]
    if not active_orders:
        return []

    today_str = dt.strftime("%Y-%m-%d")
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")
    sec = dt.hour * 3600 + dt.minute * 60 + dt.second

    ob_cache: Dict[Tuple[str, bool], Optional[Dict[str, Any]]] = (
        shared_ob_cache if shared_ob_cache is not None else {}
    )
    updates: List[Dict[str, Any]] = []

    for o in active_orders:
        order_id = o["id"]
        sym = o["symbol"]
        odd_lot = bool(o.get("odd_lot"))
        target_session = str(o.get("target_session") or "")

        # 1. ROD 當日收盤未成交自動失效
        if target_session != "NEXT_OPEN" and (
            target_session < today_str
            or (target_session == today_str and sec >= 13 * 3600 + 35 * 60)
        ):
            try:
                upd = _resolve_order_state(
                    uid=uid,
                    order_id=order_id,
                    new_status="EXPIRED",
                    note="當日 ROD 收盤未成交自動失效，已退還圈存資金／解除庫存圈存",
                    now_iso=now_iso,
                    fills=[],
                    new_remaining_qty=0,
                )
                if upd:
                    updates.append(upd)
            except Exception:
                pass
            continue

        cache_key = (sym, odd_lot)
        if cache_key not in ob_cache:
            try:
                ob_cache[cache_key] = orderbook_fetcher(sym, odd_lot=odd_lot)
            except Exception:
                ob_cache[cache_key] = None
        ob = ob_cache[cache_key]
        if not ob:
            continue

        # 2. 預約單檢核是否已進入新的交易日
        next_target_session = None
        created_qdate = str(o.get("created_quote_date") or o.get("created_at_iso", "")[:10])
        if target_session == "NEXT_OPEN":
            if (
                dt.weekday() < 5
                and ob.get("quote_date") == today_str
                and ob.get("quote_date") != created_qdate
                and sec >= 8 * 3600 + 30 * 60
            ):
                next_target_session = today_str
                lim_p = o.get("limit_price")
                lim_up = ob.get("limit_up")
                lim_down = ob.get("limit_down")
                if lim_p is not None and lim_up is not None and lim_down is not None:
                    if float(lim_p) > float(lim_up) or float(lim_p) < float(lim_down):
                        try:
                            upd = _resolve_order_state(
                                uid=uid,
                                order_id=order_id,
                                new_status="REJECTED",
                                note=f"預約委託價 NT${float(lim_p):,.2f} 超出今日漲跌停範圍 ({lim_down}~{lim_up})，已退單退還資金",
                                now_iso=now_iso,
                                fills=[],
                                new_remaining_qty=0,
                                new_target_session=next_target_session,
                            )
                            if upd:
                                updates.append(upd)
                        except Exception:
                            pass
                        continue
            else:
                continue

        eff_target = next_target_session or target_session
        sess = twse_matching.determine_market_session(ob, odd_lot=odd_lot, now_dt=dt)
        closing_settlement = (
            not odd_lot
            and eff_target == today_str
            and ob.get("quote_date") == today_str
            and 13 * 3600 + 30 * 60 <= sec < 13 * 3600 + 35 * 60
            and ob.get("last_trade_price") is not None
        )

        if not sess.get("can_match_now") and not closing_settlement:
            if next_target_session is not None:
                try:
                    upd = _resolve_order_state(
                        uid=uid,
                        order_id=order_id,
                        new_status=o["status"],
                        note="預約委託已轉入今日開盤委託池",
                        now_iso=now_iso,
                        fills=[],
                        new_remaining_qty=int(o.get("remaining_quantity", 0)),
                        new_target_session=next_target_session,
                    )
                    if upd:
                        updates.append(upd)
                except Exception:
                    pass
            continue

        rem_qty = int(o.get("remaining_quantity", 0))
        if rem_qty <= 0:
            continue

        match_res = twse_matching.match_order(
            side=o["side"],
            order_type=o.get("order_type", "LIMIT"),
            time_in_force=o.get("time_in_force", "ROD"),
            quantity=rem_qty,
            limit_price=o.get("limit_price"),
            orderbook=ob,
            session_info=sess,
            closing_settlement=closing_settlement,
        )

        if match_res["filled_qty"] > 0:
            try:
                upd = _resolve_order_state(
                    uid=uid,
                    order_id=order_id,
                    new_status=match_res["action"],
                    note=match_res["reason"],
                    now_iso=now_iso,
                    fills=match_res["fills"],
                    new_remaining_qty=int(match_res["remaining_qty"]),
                    new_target_session=next_target_session,
                )
                if upd:
                    updates.append(upd)
            except Exception:
                pass
        elif next_target_session is not None:
            try:
                upd = _resolve_order_state(
                    uid=uid,
                    order_id=order_id,
                    new_status=o["status"],
                    note="預約委託已轉入今日委託池等待成交",
                    now_iso=now_iso,
                    fills=[],
                    new_remaining_qty=rem_qty,
                    new_target_session=next_target_session,
                )
                if upd:
                    updates.append(upd)
            except Exception:
                pass

    return updates


def run_scheduled_market_sync(
    orderbook_fetcher,
    now_dt: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """
    全站排程自動撮合與 T+2 結算（供 Cloud Scheduler 盤中每分鐘呼叫）：
    - Firestore 模式：透過 Collection Group 僅找出有活躍掛單或待交割交易的使用者
    - Mock 模式：掃描 local_dev_store.json 中所有相關使用者
    """
    dt = now_dt or twse_matching.now_taipei()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=twse_matching.TPE_TZ)
    else:
        dt = dt.astimezone(twse_matching.TPE_TZ)
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")

    db = get_db()
    target_uids: set = set()
    t2_uids: set = set()

    if not _is_mock and db is not None:
        try:
            for snap in (
                db.collection_group("orders")
                .where("status", "in", list(_ACTIVE_ORDER_STATUSES))
                .stream()
            ):
                user_doc = snap.reference.parent.parent
                if user_doc:
                    target_uids.add(user_doc.id)
        except Exception:
            for u_snap in db.collection("users").stream():
                target_uids.add(u_snap.id)

        try:
            for snap in (
                db.collection_group("transactions")
                .where("settlement_status", "==", "PENDING_T2")
                .stream()
            ):
                td = snap.to_dict() or {}
                if str(td.get("settlement_due_iso") or "") <= now_iso:
                    user_doc = snap.reference.parent.parent
                    if user_doc:
                        t2_uids.add(user_doc.id)
        except Exception:
            for u_snap in db.collection("users").stream():
                t2_uids.add(u_snap.id)
    else:
        with _mock_lock:
            data = _load_mock_data()
            for uid, u_orders in (data.get("orders") or {}).items():
                if any(o.get("status") in _ACTIVE_ORDER_STATUSES for o in u_orders):
                    target_uids.add(uid)
            for uid, u_txs in (data.get("transactions") or {}).items():
                if any(
                    t.get("settlement_status") == "PENDING_T2"
                    and str(t.get("settlement_due_iso") or "") <= now_iso
                    for t in u_txs
                ):
                    t2_uids.add(uid)

    all_uids = target_uids | t2_uids
    shared_ob_cache: Dict[Tuple[str, bool], Optional[Dict[str, Any]]] = {}
    orders_updated_count = 0
    t2_settled_count = 0

    for uid in sorted(all_uids):
        try:
            settled = settle_t2_transactions(uid, now_dt=dt)
            t2_settled_count += len(settled)
        except Exception:
            pass
        if uid in target_uids:
            try:
                upd = sync_pending_orders(
                    uid,
                    orderbook_fetcher,
                    now_dt=dt,
                    preloaded_txs=[],
                    shared_ob_cache=shared_ob_cache,
                )
                orders_updated_count += len(upd)
            except Exception:
                pass

    return {
        "checked_at_iso": now_iso,
        "active_uids_count": len(all_uids),
        "orders_updated_count": orders_updated_count,
        "t2_settled_count": t2_settled_count,
    }
