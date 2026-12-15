import os
import re
import time
import hmac
import hashlib
import threading
from collections import defaultdict, deque
from datetime import timedelta
from urllib.parse import urlparse
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import firebase_db
import stock_api
import twse_matching

_is_debug = os.environ.get("FLASK_DEBUG", "True").lower() == "true"
_default_dev_secret = "tw_stock_trader_super_secret_key_2026"
_configured_secret = os.environ.get("FLASK_SECRET_KEY", "").strip()

if not _is_debug and (not _configured_secret or _configured_secret == _default_dev_secret):
    raise RuntimeError("正式環境 (FLASK_DEBUG=False) 必須設定安全的 FLASK_SECRET_KEY")

_SESSION_TTL_SECONDS = 12 * 3600

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
app.secret_key = _configured_secret or _default_dev_secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not _is_debug,
    SESSION_COOKIE_NAME="__Host-tw_session" if not _is_debug else "tw_session",
    PERMANENT_SESSION_LIFETIME=timedelta(seconds=_SESSION_TTL_SECONDS),
    MAX_CONTENT_LENGTH=64 * 1024,
)

ENABLE_DEMO_LOGIN = os.environ.get("ENABLE_DEMO_LOGIN", "True" if _is_debug else "False").lower() == "true"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_SENSITIVE_RATE_PATHS = frozenset({
    "/api/backend-login",
    "/api/register",
    "/api/session-login",
    "/api/demo-login",
    "/api/cron/sync",
})


class _RateLimiter:
    """執行緒安全之滑動視窗速率限制器（防暴力破解與高頻濫用）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._buckets = defaultdict(deque)

    def allow(self, key: str, limit: int, window_sec: int = 60) -> bool:
        now = time.monotonic()
        cutoff = now - window_sec
        with self._lock:
            q = self._buckets[key]
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            if len(self._buckets) > 4096:
                stale = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for k in stale:
                    self._buckets.pop(k, None)
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_rate_limiter = _RateLimiter()


def _establish_login_session(uid: str, email: str) -> None:
    """清除舊 Session 防止 Session Fixation，並簽發含發行時間的永久 Session。"""
    session.clear()
    session.permanent = True
    session["uid"] = uid
    session["email"] = email
    session["iat"] = int(time.time())


@app.before_request
def security_gatekeeper():
    """多層請求防護：速率限制、跨站請求偽造 (CSRF) 驗證與 Content-Type 白名單"""
    if request.path.startswith("/api/"):
        use_ratelimit = not app.config.get("TESTING") or app.config.get("RATELIMIT_ENABLED", False)
        if use_ratelimit:
            client_ip = (request.remote_addr or "unknown").split(",")[0].strip()
            is_sensitive = request.path in _SENSITIVE_RATE_PATHS
            limit = 12 if is_sensitive else 90
            bucket_key = f"{client_ip}:{'auth' if is_sensitive else 'api'}"
            if not _rate_limiter.allow(bucket_key, limit=limit, window_sec=60):
                return jsonify({"success": False, "message": "請求過於頻繁，請稍後再試"}), 429

    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        if request.path != "/api/cron/sync":
            sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                if request.path.startswith("/api/"):
                    return jsonify({"success": False, "message": "跨站請求已被拒絕"}), 403
                return "Forbidden: Cross-origin request denied", 403

            source = request.headers.get("Origin") or request.headers.get("Referer")
            if source:
                parsed = urlparse(source)
                if parsed.netloc != request.host:
                    if request.path.startswith("/api/"):
                        return jsonify({"success": False, "message": "跨站請求已被拒絕"}), 403
                    return "Forbidden: Cross-origin request denied", 403

        if request.path.startswith("/api/"):
            ct = (request.content_type or "").strip().lower()
            has_body = bool(request.content_length and request.content_length > 0)
            if ct:
                if not ct.startswith("application/json"):
                    return jsonify({"success": False, "message": "僅支援 application/json 請求格式"}), 415
            elif has_body:
                return jsonify({"success": False, "message": "缺少有效的 Content-Type: application/json 標頭"}), 415


@app.after_request
def apply_security_headers(response):
    """附加完整 HTTP 資安標頭與敏感端點禁快取策略"""
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=(), usb=()")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin-allow-popups")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://unpkg.com https://www.gstatic.com https://apis.google.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "font-src 'self' https://cdn.jsdelivr.net https://fonts.gstatic.com data:; "
        "img-src 'self' data: https:; "
        "connect-src 'self' https://*.googleapis.com https://*.firebaseio.com https://*.firebaseapp.com https://cdn.jsdelivr.net https://unpkg.com; "
        "frame-src 'self' https://*.firebaseapp.com https://accounts.google.com https://apis.google.com; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'self'; "
        "form-action 'self'",
    )
    if request.is_secure or not _is_debug:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if "uid" in session or request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    return response


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        uid = session.get("uid")
        iat = session.get("iat")
        expired = isinstance(iat, (int, float)) and (time.time() - iat) > _SESSION_TTL_SECONDS
        if not uid or expired:
            if expired:
                session.clear()
            if request.path.startswith("/api/"):
                return jsonify({
                    "success": False,
                    "message": "登入狀態已過期，請重新登入",
                    "redirect": url_for("login"),
                }), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated_function


@app.errorhandler(HTTPException)
def handle_http_exception(e):
    if request.path.startswith("/api/"):
        msg = e.description
        if e.code == 413:
            msg = "請求內容超過大小上限"
        elif e.code == 429:
            msg = "請求過於頻繁，請稍後再試"
        return jsonify({"success": False, "message": msg}), e.code
    return e


@app.errorhandler(Exception)
def handle_unexpected_exception(e):
    app.logger.exception("Unhandled error on %s", request.path)
    if request.path.startswith("/api/"):
        return jsonify({"success": False, "message": "伺服器內部錯誤，請稍後再試"}), 500
    raise e


@app.context_processor
def inject_user():
    """全域模板變數：使用者狀態"""
    return {
        "current_user_email": session.get("email"),
        "current_user_uid": session.get("uid"),
        "is_authenticated": "uid" in session,
    }


def _has_due_t2(txs, now_dt=None) -> bool:
    if not txs:
        return False
    dt = now_dt or twse_matching.now_taipei()
    now_iso = dt.strftime("%Y-%m-%d %H:%M:%S")
    return any(
        t.get("settlement_status") == "PENDING_T2"
        and str(t.get("settlement_due_iso") or "") <= now_iso
        for t in txs
    )


@app.route("/")
@login_required
def index():
    """儀表板：個人投資組合總覽、持股明細、現金餘額、未實現損益"""
    uid = session["uid"]
    ws = firebase_db.get_user_workspace_data(uid, orders_limit=100, txs_limit=100)
    user = ws["user"]
    if not user:
        user = firebase_db.init_user_profile(uid, session.get("email", "unknown@user.com"))
        ws["user"] = user

    need_t2_refresh = _has_due_t2(ws["transactions"])
    try:
        updates = firebase_db.sync_pending_orders(
            uid,
            stock_api.get_realtime_orderbook,
            preloaded_orders=ws["orders"],
            preloaded_txs=ws["transactions"],
        )
    except Exception as e:
        app.logger.warning("sync_pending_orders failed on index: %s", e)
        updates = []

    if updates or need_t2_refresh:
        ws = firebase_db.get_user_workspace_data(uid, orders_limit=100, txs_limit=100)
        user = ws["user"] or user

    cash_balance = float(user.get("cash_balance", 0.0))
    reserved_summary = firebase_db.get_user_reserved_summary(
        uid, user=user, orders=ws["orders"], txs=ws["transactions"]
    )
    reserved_cash = float(reserved_summary.get("total_reserved_cash", 0.0))
    raw_holdings = ws["holdings"]

    holdings_display = []
    total_stock_value = 0.0
    total_cost_basis = 0.0

    batch_info = stock_api.get_batch_stock_info([item["symbol"] for item in raw_holdings])

    for item in raw_holdings:
        sym = item["symbol"]
        qty = item["total_quantity"]
        avg_cost = item["average_cost"]

        info = batch_info.get(sym)
        if info:
            current_price = info["current_price"]
            display_name = info["display_name"]
            day_change = info["change"]
            day_change_pct = info["change_percent"]
        else:
            current_price = avg_cost
            display_name = stock_api.get_stock_chinese_name(sym) or sym
            day_change = 0.0
            day_change_pct = 0.0

        market_val = round(qty * current_price, 2)
        cost_val = round(qty * avg_cost, 2)
        pnl = round(market_val - cost_val, 2)
        pnl_pct = round((pnl / cost_val) * 100, 2) if cost_val > 0 else 0.0

        total_stock_value += market_val
        total_cost_basis += cost_val

        holdings_display.append({
            "symbol": sym,
            "display_name": display_name,
            "quantity": qty,
            "average_cost": avg_cost,
            "current_price": current_price,
            "market_value": market_val,
            "cost_value": cost_val,
            "unrealized_pnl": pnl,
            "unrealized_pnl_percent": pnl_pct,
            "day_change": day_change,
            "day_change_percent": day_change_pct,
        })

    available_cash = float(reserved_summary.get("available_cash", cash_balance))
    t2_pending_payable = float(reserved_summary.get("t2_pending_payable", 0.0))
    t2_pending_receivable = float(reserved_summary.get("t2_pending_receivable", 0.0))
    t2_net_settlement = float(reserved_summary.get("t2_net_settlement", 0.0))
    t2_schedule = reserved_summary.get("t2_schedule", [])

    net_cash_equity = round(cash_balance + t2_net_settlement, 2)
    total_assets = round(net_cash_equity + total_stock_value, 2)
    total_unrealized_pnl = round(total_stock_value - total_cost_basis, 2)
    total_pnl_pct = (
        round((total_unrealized_pnl / total_cost_basis) * 100, 2)
        if total_cost_basis > 0
        else 0.0
    )

    initial_capital = 1000000.0
    total_return = round(total_assets - initial_capital, 2)
    total_return_pct = round((total_return / initial_capital) * 100, 2)
    cash_weight_pct = round((max(0.0, net_cash_equity) / total_assets) * 100, 1) if total_assets > 0 else 100.0
    stock_weight_pct = round(max(0.0, 100.0 - cash_weight_pct), 1) if total_assets > 0 else 0.0

    for h in holdings_display:
        h["clean_code"] = h["symbol"].split(".")[0]
        h["weight_pct"] = round((h["market_value"] / total_assets) * 100, 1) if total_assets > 0 else 0.0

    recent_txs = [dict(tx) for tx in ws["transactions"][:10]]
    for tx in recent_txs:
        sym_str = str(tx.get("symbol") or "")
        tx["clean_code"] = sym_str.split(".")[0]
        tx["display_name"] = stock_api.get_stock_chinese_name(sym_str) or sym_str

    all_orders = ws["orders"][:30]
    active_orders = []
    for o in all_orders:
        if o.get("status") in ("PENDING", "PARTIAL_PENDING"):
            o_copy = dict(o)
            sym_str = str(o_copy.get("symbol") or "")
            o_copy["clean_code"] = sym_str.split(".")[0]
            o_copy["display_name"] = stock_api.get_stock_chinese_name(sym_str) or sym_str
            active_orders.append(o_copy)

    return render_template(
        "index.html",
        cash_balance=cash_balance,
        reserved_cash=reserved_cash,
        available_cash=available_cash,
        t2_pending_payable=t2_pending_payable,
        t2_pending_receivable=t2_pending_receivable,
        t2_net_settlement=t2_net_settlement,
        t2_schedule=t2_schedule,
        total_stock_value=total_stock_value,
        total_cost_basis=round(total_cost_basis, 2),
        total_assets=total_assets,
        total_unrealized_pnl=total_unrealized_pnl,
        total_pnl_percent=total_pnl_pct,
        total_return=total_return,
        total_return_percent=total_return_pct,
        cash_weight_pct=cash_weight_pct,
        stock_weight_pct=stock_weight_pct,
        holdings=holdings_display,
        transactions=recent_txs,
        active_orders=active_orders,
    )


@app.route("/trade")
@login_required
def trade():
    """下單交易介面：秒載入骨架 + 真實五檔直通 + 前端非同步補載 K 線"""
    uid = session["uid"]
    raw_symbol = request.args.get("symbol", "2330").strip()
    period = request.args.get("period", stock_api.DEFAULT_KLINE_PERIOD).strip()
    if period not in stock_api.VALID_KLINE_PERIODS:
        period = stock_api.DEFAULT_KLINE_PERIOD

    def _safe_fetch_ob():
        try:
            return stock_api.get_realtime_orderbook(raw_symbol, odd_lot=False)
        except Exception:
            return None

    f_ws = firebase_db._io_pool.submit(firebase_db.get_user_workspace_data, uid, 100, 100)
    f_ob = firebase_db._io_pool.submit(_safe_fetch_ob)
    ws = f_ws.result()
    orderbook = f_ob.result()

    need_t2_refresh = _has_due_t2(ws["transactions"])
    try:
        updates = firebase_db.sync_pending_orders(
            uid,
            stock_api.get_realtime_orderbook,
            preloaded_orders=ws["orders"],
            preloaded_txs=ws["transactions"],
        )
    except Exception as e:
        app.logger.warning("sync_pending_orders failed on trade: %s", e)
        updates = []

    if updates or need_t2_refresh:
        ws = firebase_db.get_user_workspace_data(uid, orders_limit=100, txs_limit=100)

    user = ws["user"]
    cash_balance = float(user.get("cash_balance", 0.0)) if user else 0.0

    stock_info = stock_api.build_stock_info_from_orderbook(orderbook)
    if not stock_info:
        stock_info = stock_api.get_stock_info(raw_symbol)

    kline_data = stock_api.get_cached_kline(stock_info["symbol"], period=period) if stock_info else []
    market_session = twse_matching.determine_market_session(orderbook, odd_lot=False)

    current_holding_qty = 0
    current_holding_avg_cost = 0.0
    if stock_info:
        for h in ws["holdings"]:
            if h["symbol"] == stock_info["symbol"] or h["symbol"].startswith(stock_info["clean_code"]):
                current_holding_qty = h["total_quantity"]
                current_holding_avg_cost = float(h.get("average_cost", 0.0))
                break

    reserved_summary = firebase_db.get_user_reserved_summary(
        uid,
        symbol=stock_info["symbol"] if stock_info else None,
        user=user,
        orders=ws["orders"],
        txs=ws["transactions"],
    )
    reserved_cash = float(reserved_summary.get("total_reserved_cash", 0.0))
    reserved_sell_qty = int(reserved_summary.get("reserved_sell_qty", 0))
    available_holding_qty = max(0, current_holding_qty - reserved_sell_qty)
    available_cash = float(reserved_summary.get("available_cash", cash_balance))
    t2_pending_payable = float(reserved_summary.get("t2_pending_payable", 0.0))
    t2_pending_receivable = float(reserved_summary.get("t2_pending_receivable", 0.0))
    t2_net_settlement = float(reserved_summary.get("t2_net_settlement", 0.0))
    t2_schedule = reserved_summary.get("t2_schedule", [])
    next_t2_info = twse_matching.compute_t2_settlement_info(twse_matching.now_taipei())

    user_orders = []
    for o in ws["orders"][:25]:
        o_copy = dict(o)
        sym_str = str(o_copy.get("symbol") or "")
        o_copy["clean_code"] = sym_str.split(".")[0]
        o_copy["display_name"] = stock_api.get_stock_chinese_name(sym_str) or sym_str
        user_orders.append(o_copy)

    return render_template(
        "trade.html",
        cash_balance=cash_balance,
        reserved_cash=reserved_cash,
        available_cash=available_cash,
        t2_pending_payable=t2_pending_payable,
        t2_pending_receivable=t2_pending_receivable,
        t2_net_settlement=t2_net_settlement,
        t2_schedule=t2_schedule,
        next_t2_info=next_t2_info,
        current_holding_qty=current_holding_qty,
        available_holding_qty=available_holding_qty,
        reserved_sell_qty=reserved_sell_qty,
        current_holding_avg_cost=current_holding_avg_cost,
        stock=stock_info,
        orderbook=orderbook,
        market_session=market_session,
        kline_data=kline_data or [],
        search_query=raw_symbol,
        period=period,
        fee_discount=firebase_db.get_fee_discount(),
        stock_catalog=stock_api.TW_STOCK_NAMES,
        user_orders=user_orders,
    )


@app.route("/guide")
def guide():
    """新手使用說明與台股基本交易規則互動學習頁面（公開頁面，未登入亦可瀏覽）"""
    next_t2_info = twse_matching.compute_t2_settlement_info(twse_matching.now_taipei())
    return render_template(
        "guide.html",
        fee_discount=firebase_db.get_fee_discount(),
        next_t2_info=next_t2_info,
    )


@app.route("/login")
def login():
    """登入與註冊頁面 (整合 Firebase Auth Web UI)"""
    if "uid" in session:
        return redirect(url_for("index"))
    is_mock = firebase_db.is_mock_mode()
    web_api_key = os.environ.get("FIREBASE_WEB_API_KEY", "")
    return render_template(
        "login.html",
        web_api_key=web_api_key,
        enable_demo_login=ENABLE_DEMO_LOGIN,
        is_mock_mode=is_mock,
        firebase_error=firebase_db.get_firebase_error(),
    )


@app.route("/api/register", methods=["POST"])
def api_register():
    """透過 Firebase Admin SDK 或本地模擬模式註冊使用者並建立 Session"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    raw_email = data.get("email", "")
    raw_password = data.get("password", "")
    if not isinstance(raw_email, str) or not isinstance(raw_password, str):
        return jsonify({"success": False, "message": "請求參數格式不正確"}), 400
    email = raw_email.strip()
    password = raw_password

    if not email or len(email) > 254 or not _EMAIL_RE.match(email):
        return jsonify({"success": False, "message": "電子郵件格式不正確"}), 400
    if len(password) < 6 or len(password) > 128:
        return jsonify({"success": False, "message": "密碼長度需介於 6 至 128 個字元"}), 400

    if firebase_db.is_mock_mode():
        ok, msg, mock_user = firebase_db.register_mock_user(email, password)
        if not ok:
            return jsonify({"success": False, "message": msg}), 400
        _establish_login_session(mock_user["uid"], mock_user["email"])
        return jsonify({"success": True, "message": msg, "redirect": url_for("index")})

    try:
        firebase_db.get_db()
        from firebase_admin import auth
        user = auth.create_user(email=email, password=password)
        _establish_login_session(user.uid, user.email)
        firebase_db.init_user_profile(user.uid, user.email)
        return jsonify({"success": True, "message": "註冊成功！即將前往儀表板", "redirect": url_for("index")})
    except Exception as e:
        app.logger.warning("Register error: %s", e)
        err_str = str(e)
        if "EMAIL_EXISTS" in err_str or "already exists" in err_str.lower():
            msg = "此電子郵件已存在，請直接登入"
        elif "INVALID_EMAIL" in err_str:
            msg = "電子郵件格式不正確"
        else:
            msg = "註冊失敗，請確認輸入資料後再試"
        return jsonify({"success": False, "message": msg}), 400


@app.route("/logout", methods=["POST"])
def logout():
    """清除 Session 登出 (僅允許 POST 防範強制登出 CSRF)"""
    session.clear()
    flash("您已成功登出系統。", "info")
    return redirect(url_for("login"))


# ---------------- API 端點 ---------------- #

@app.route("/api/demo-login", methods=["POST"])
def demo_login():
    """示範帳號一鍵快速登入 (僅限 ENABLE_DEMO_LOGIN=True 時開放)"""
    if not ENABLE_DEMO_LOGIN:
        return jsonify({"success": False, "message": "示範帳號登入已停用"}), 403
    uid = "demo_tw_trader"
    email = "trader@virtual.tw"
    _establish_login_session(uid, email)
    firebase_db.init_user_profile(uid, email)
    return jsonify({"success": True, "redirect": url_for("index")})


@app.route("/api/backend-login", methods=["POST"])
def api_backend_login():
    """透過 Firebase Auth REST API 或本地模擬模式驗證帳密並建立 Session"""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    raw_email = data.get("email", "")
    raw_password = data.get("password", "")
    if not isinstance(raw_email, str) or not isinstance(raw_password, str):
        return jsonify({"success": False, "message": "請求參數格式不正確"}), 400
    email = raw_email.strip()
    password = raw_password
    if not email or len(email) > 254 or not _EMAIL_RE.match(email) or not password or len(password) > 128:
        return jsonify({"success": False, "message": "電子郵件或密碼格式不正確"}), 400

    if firebase_db.is_mock_mode():
        ok, msg, mock_user = firebase_db.authenticate_mock_user(email, password)
        if not ok:
            return jsonify({"success": False, "message": msg}), 400
        _establish_login_session(mock_user["uid"], mock_user["email"])
        return jsonify({"success": True, "message": msg, "redirect": url_for("index")})

    web_api_key = os.environ.get("FIREBASE_WEB_API_KEY", "")

    if not web_api_key:
        return jsonify({"success": False, "message": "尚未設定 FIREBASE_WEB_API_KEY"}), 400

    url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key={web_api_key}"
    try:
        import requests
        res = requests.post(url, json={"email": email, "password": password, "returnSecureToken": True}, timeout=10)
        res_data = res.json()
        if res.status_code == 200:
            uid = res_data["localId"]
            _establish_login_session(uid, email)
            firebase_db.init_user_profile(uid, email)
            return jsonify({"success": True, "message": "登入成功！", "redirect": url_for("index")})
        else:
            err_code = res_data.get("error", {}).get("message", "登入失敗")
            if "INVALID_LOGIN_CREDENTIALS" in err_code or "EMAIL_NOT_FOUND" in err_code or "INVALID_PASSWORD" in err_code:
                err_code = "電子郵件或密碼不正確"
            return jsonify({"success": False, "message": err_code}), 400
    except Exception as e:
        app.logger.exception("Backend login failed: %s", e)
        return jsonify({"success": False, "message": "伺服器驗證失敗，請稍後再試"}), 500


@app.route("/api/session-login", methods=["POST"])
def session_login():
    """接收前端 Firebase Auth 傳遞的 ID Token 並建立 Flask Session"""
    data = request.get_json(silent=True) or {}
    id_token = data.get("idToken")

    if not id_token or not isinstance(id_token, str):
        return jsonify({"success": False, "message": "缺少認證權杖"}), 400

    try:
        decoded_claims = firebase_db.verify_firebase_token(id_token)
        if not decoded_claims:
            return jsonify({"success": False, "message": "權杖無效或已過期"}), 401

        uid = decoded_claims.get("uid")
        email = decoded_claims.get("email") or f"{uid[:8]}@virtual.trade"

        # 寫入 Session（防 Session Fixation）
        _establish_login_session(uid, email)

        # 初始化資料庫使用者資料
        firebase_db.init_user_profile(uid, email)

        return jsonify({"success": True, "message": "登入成功", "redirect": url_for("index")})
    except Exception as e:
        app.logger.exception("Session login failed: %s", e)
        return jsonify({"success": False, "message": "伺服器驗證失敗，請稍後再試"}), 500


@app.route("/api/trade", methods=["POST"])
@login_required
def api_execute_trade():
    """執行台股真實五檔買賣委託與撮合 API"""
    uid = session["uid"]
    data = request.get_json(silent=True) or {}

    symbol_input = str(data.get("symbol", "")).strip()
    trade_type = str(data.get("type", "")).upper()
    raw_qty = data.get("quantity", 0)
    if isinstance(raw_qty, bool) or not isinstance(raw_qty, (int, str)):
        return jsonify({"success": False, "message": "下單數量格式不正確"}), 400
    try:
        quantity = int(raw_qty)
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "下單數量格式不正確"}), 400

    if (
        not stock_api.normalize_symbol(symbol_input)
        or trade_type not in ["BUY", "SELL"]
        or quantity <= 0
        or quantity > twse_matching.MAX_ORDER_SHARES
    ):
        return jsonify({"success": False, "message": "請求參數不完整或無效"}), 400

    raw_limit_price = data.get("limit_price")
    has_limit_price = raw_limit_price is not None and str(raw_limit_price).strip() != ""
    raw_order_type = str(data.get("order_type") or "").strip().upper()
    order_type = raw_order_type or ("LIMIT" if has_limit_price else "MARKET")
    raw_tif = str(data.get("time_in_force") or "").strip().upper()
    time_in_force = raw_tif or ("IOC" if order_type == "MARKET" else "ROD")

    limit_price = None
    if order_type == "LIMIT":
        if isinstance(raw_limit_price, bool) or not has_limit_price:
            return jsonify({"success": False, "message": "限價單必須指定有效的委託價格"}), 400
        try:
            limit_price = float(raw_limit_price)
        except (ValueError, TypeError):
            return jsonify({"success": False, "message": "委託價格格式不正確"}), 400

    odd_lot = quantity < 1000
    # 嚴格向台灣證交所／櫃買中心抓取即時五檔，抓不到就拒絕撮合，絕不使用延遲價或假五檔
    ob = stock_api.get_realtime_orderbook(symbol_input, odd_lot=odd_lot, force_refresh=True)
    if not ob:
        return jsonify({
            "success": False,
            "message": "目前無法取得證交所即時五檔報價，為確保 100% 真實市場撮合已拒絕委託，請稍後再試",
        }), 503

    target_symbol = ob["symbol"]
    sess = twse_matching.determine_market_session(ob, odd_lot=odd_lot)

    success, message, result = firebase_db.submit_twse_order(
        uid=uid,
        symbol=target_symbol,
        side=trade_type,
        order_type=order_type,
        time_in_force=time_in_force,
        quantity=quantity,
        limit_price=limit_price,
        orderbook=ob,
        session_info=sess,
    )

    reserved_summary = firebase_db.get_user_reserved_summary(uid, symbol=target_symbol)
    if isinstance(result, dict):
        result["reserved_cash"] = reserved_summary["total_reserved_cash"]
        result["reserved_sell_qty"] = reserved_summary["reserved_sell_qty"]
        result["available_cash"] = reserved_summary["available_cash"]
        result["t2_pending_payable"] = reserved_summary["t2_pending_payable"]
        result["t2_pending_receivable"] = reserved_summary["t2_pending_receivable"]
        result["t2_net_settlement"] = reserved_summary["t2_net_settlement"]
        result["t2_schedule"] = reserved_summary["t2_schedule"]
        holding_qty = int((result.get("holding") or {}).get("total_quantity", 0))
        result["available_holding_qty"] = max(0, holding_qty - reserved_summary["reserved_sell_qty"])

    if success:
        return jsonify({
            "success": True,
            "message": message,
            "data": result,
        })
    else:
        return jsonify({
            "success": False,
            "message": message,
            "data": result,
        }), 400


@app.route("/api/orderbook/<symbol>")
@login_required
def api_orderbook(symbol):
    """取得台灣證交所／櫃買中心即時最佳五檔與盤況狀態"""
    norm = stock_api.normalize_symbol(symbol)
    if not norm:
        return jsonify({"success": False, "message": "台股代號格式不正確"}), 400

    odd_lot = request.args.get("odd_lot", "0") == "1"
    uid = session["uid"]
    try:
        firebase_db.sync_pending_orders(uid, stock_api.get_realtime_orderbook)
    except Exception as e:
        app.logger.warning("sync_pending_orders failed on orderbook: %s", e)

    ob = stock_api.get_realtime_orderbook(norm, odd_lot=odd_lot, force_refresh=True)
    if not ob:
        return jsonify({"success": False, "message": "目前無法取得證交所即時五檔資料"}), 404

    sess = twse_matching.determine_market_session(ob, odd_lot=odd_lot)
    user = firebase_db.get_user_profile(uid)
    cash_balance = float(user.get("cash_balance", 0.0)) if user else 0.0

    holding_qty = 0
    holding_avg_cost = 0.0
    for h in firebase_db.get_user_holdings(uid):
        if h["symbol"] == ob["symbol"] or h["symbol"].startswith(ob["clean_code"]):
            holding_qty = h["total_quantity"]
            holding_avg_cost = float(h.get("average_cost", 0.0))
            break

    reserved = firebase_db.get_user_reserved_summary(uid, symbol=ob["symbol"])
    available_holding_qty = max(0, holding_qty - reserved["reserved_sell_qty"])

    return jsonify({
        "success": True,
        "orderbook": ob,
        "session": sess,
        "account": {
            "cash_balance": cash_balance,
            "reserved_cash": reserved["total_reserved_cash"],
            "available_cash": reserved["available_cash"],
            "t2_pending_payable": reserved["t2_pending_payable"],
            "t2_pending_receivable": reserved["t2_pending_receivable"],
            "t2_net_settlement": reserved["t2_net_settlement"],
            "t2_schedule": reserved["t2_schedule"],
            "holding_qty": holding_qty,
            "reserved_sell_qty": reserved["reserved_sell_qty"],
            "available_holding_qty": available_holding_qty,
            "holding_avg_cost": holding_avg_cost,
        },
    })


@app.route("/api/orders")
@login_required
def api_get_orders():
    """取得並同步使用者委託單狀態"""
    uid = session["uid"]
    try:
        firebase_db.sync_pending_orders(uid, stock_api.get_realtime_orderbook)
    except Exception as e:
        app.logger.warning("sync_pending_orders failed on /api/orders: %s", e)

    orders = firebase_db.get_user_orders(uid, limit=30)
    for o in orders:
        sym_str = str(o.get("symbol") or "")
        o["clean_code"] = sym_str.split(".")[0]
        o["display_name"] = stock_api.get_stock_chinese_name(sym_str) or sym_str

    user = firebase_db.get_user_profile(uid)
    cash_balance = float(user.get("cash_balance", 0.0)) if user else 0.0
    reserved = firebase_db.get_user_reserved_summary(uid)

    return jsonify({
        "success": True,
        "orders": orders,
        "cash_balance": cash_balance,
        "reserved_cash": reserved["total_reserved_cash"],
        "available_cash": reserved["available_cash"],
        "t2_pending_payable": reserved["t2_pending_payable"],
        "t2_pending_receivable": reserved["t2_pending_receivable"],
        "t2_net_settlement": reserved["t2_net_settlement"],
        "t2_schedule": reserved["t2_schedule"],
    })


@app.route("/api/orders/<order_id>/cancel", methods=["POST"])
@login_required
def api_cancel_order(order_id):
    """手動刪除掛單中的委託單"""
    if not _ORDER_ID_RE.match(str(order_id or "")):
        return jsonify({"success": False, "message": "無效的委託單編號格式"}), 400
    uid = session["uid"]
    ok, msg, res = firebase_db.cancel_order(uid, order_id)
    if not ok:
        return jsonify({"success": False, "message": msg}), 400

    reserved = firebase_db.get_user_reserved_summary(uid)
    res["reserved_cash"] = reserved["total_reserved_cash"]
    res["available_cash"] = reserved["available_cash"]
    res["t2_pending_payable"] = reserved["t2_pending_payable"]
    res["t2_pending_receivable"] = reserved["t2_pending_receivable"]
    res["t2_net_settlement"] = reserved["t2_net_settlement"]
    return jsonify({
        "success": True,
        "message": msg,
        "data": res,
    })


@app.route("/api/stock/<symbol>")
@login_required
def api_stock_data(symbol):
    """取得特定標的的即時資訊與歷史日 K 線資料"""
    period = request.args.get("period", stock_api.DEFAULT_KLINE_PERIOD).strip()
    if period not in stock_api.VALID_KLINE_PERIODS:
        period = stock_api.DEFAULT_KLINE_PERIOD

    kline = stock_api.get_historical_kline(symbol, period=period)
    info = stock_api.get_stock_info(symbol) if not kline else (stock_api.get_stock_info(symbol) or {"symbol": symbol})
    if not info and not kline:
        return jsonify({"success": False, "message": "查無此股票資料"}), 404

    return jsonify({
        "success": True,
        "info": info,
        "period": period,
        "kline": kline or []
    })


def _get_cron_secret() -> str:
    configured = os.environ.get("CRON_SECRET", "").strip()
    if configured:
        return configured
    return hashlib.sha256(f"{app.secret_key}:twse_cron".encode("utf-8")).hexdigest()


@app.route("/api/cron/sync", methods=["POST"])
def api_cron_sync():
    """供 Cloud Scheduler 盤中每分鐘呼叫：自動撮合全站活躍委託與結算 T+2 交割款。"""
    expected = _get_cron_secret()
    provided = request.headers.get("X-Cron-Secret", "").strip()
    if not provided:
        auth_hdr = request.headers.get("Authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()

    if not provided or not hmac.compare_digest(provided, expected):
        return jsonify({"success": False, "message": "Unauthorized cron trigger"}), 403

    summary = firebase_db.run_scheduled_market_sync(stock_api.get_realtime_orderbook)
    return jsonify({"success": True, "summary": summary})


if __name__ == "__main__":
    # 開發伺服器執行 (debug 預設僅綁定 127.0.0.1 避免暴露 Werkzeug Debugger)
    port = int(os.environ.get("PORT", 5000))
    debug = os.environ.get("FLASK_DEBUG", "True").lower() == "true"
    host = os.environ.get("HOST", "127.0.0.1" if debug else "0.0.0.0")
    print(f"台股虛擬交易平台已啟動: http://{host}:{port}")
    app.run(host=host, port=port, debug=debug)
