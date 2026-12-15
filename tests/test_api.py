import datetime
import pytest
import app as flask_app
import firebase_db
import stock_api
import twse_matching


def _fake_ob(sym="2330.TW", odd_lot=False, price=500.0):
    code = stock_api.normalize_symbol(sym).split(".")[0] or "2330"
    return {
        "symbol": f"{code}.TW",
        "clean_code": code,
        "display_name": stock_api.get_stock_chinese_name(code) or code,
        "exchange": "TWSE",
        "odd_lot": odd_lot,
        "last_trade_price": price,
        "last_trade_vol": 10,
        "prev_close": price,
        "open": price,
        "high": price,
        "low": price,
        "limit_up": round(price * 1.1, 2),
        "limit_down": round(price * 0.9, 2),
        "total_volume": 1000,
        "status_flag": "0",
        "quote_date": "2026-11-25",
        "quote_time": "10:30:00",
        "asks": [{"price": price, "shares": 10000, "lots": 10 if not odd_lot else None}],
        "bids": [{"price": round(price - 1, 2), "shares": 10000, "lots": 10 if not odd_lot else None}],
    }


@pytest.fixture
def client(tmp_path, monkeypatch):
    store_file = tmp_path / "api_store.json"
    monkeypatch.setattr(firebase_db, "_mock_file", store_file)
    monkeypatch.setattr(firebase_db, "_db", None)
    monkeypatch.setattr(firebase_db, "_is_mock", True)
    monkeypatch.setattr(firebase_db, "get_db", lambda: None)
    monkeypatch.setattr(flask_app, "ENABLE_DEMO_LOGIN", True)
    flask_app.app.config["TESTING"] = True
    return flask_app.app.test_client()


def test_requires_login(client):
    res = client.get("/")
    assert res.status_code == 302
    assert "/login" in res.headers["Location"]


def test_demo_login_toggle(client, monkeypatch):
    monkeypatch.setattr(flask_app, "ENABLE_DEMO_LOGIN", False)
    res = client.post("/api/demo-login")
    assert res.status_code == 403

    monkeypatch.setattr(flask_app, "ENABLE_DEMO_LOGIN", True)
    res = client.post("/api/demo-login")
    assert res.status_code == 200
    assert res.get_json()["success"] is True


def test_stock_api_period_and_trade_flow(client, monkeypatch):
    monkeypatch.setattr(
        stock_api,
        "get_stock_info",
        lambda sym, force_refresh=False: {
            "symbol": "2330.TW",
            "clean_code": "2330",
            "display_name": "TSMC",
            "current_price": 500.0,
            "previous_close": 495.0,
            "change": 5.0,
            "change_percent": 1.01,
            "currency": "TWD",
            "volume": 10000,
            "high": 502.0,
            "low": 496.0,
            "open": 497.0,
            "date": "2026-11-14",
        },
    )
    monkeypatch.setattr(
        stock_api,
        "get_historical_kline",
        lambda sym, period="1y": [
            {"time": "2026-01-02", "open": 490.0, "high": 500.0, "low": 488.0, "close": 498.0, "volume": 5000}
        ],
    )
    monkeypatch.setattr(
        stock_api,
        "get_batch_stock_info",
        lambda syms, force_refresh=False: {},
    )
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: _fake_ob(sym, odd_lot=odd_lot, price=500.0),
    )
    monkeypatch.setattr(
        twse_matching,
        "now_taipei",
        lambda: datetime.datetime(2026, 11, 25, 10, 30, 0, tzinfo=twse_matching.TPE_TZ),
    )

    client.post("/api/demo-login")

    res = client.get("/api/stock/2330?period=2y")
    assert res.status_code == 200
    body = res.get_json()
    assert body["success"] is True
    assert body["period"] == "2y"
    assert len(body["kline"]) == 1

    # 無效 period 應自動退回預設 1y
    res_bad = client.get("/api/stock/2330?period=99y")
    assert res_bad.status_code == 200
    assert res_bad.get_json()["period"] == "1y"

    # 下單買進
    trade_res = client.post("/api/trade", json={"symbol": "2330", "type": "BUY", "quantity": 1000})
    assert trade_res.status_code == 200
    t_body = trade_res.get_json()
    assert t_body["success"] is True
    assert t_body["data"]["holding"]["total_quantity"] == 1000

    # 儀表板可正常渲染
    dash = client.get("/")
    assert dash.status_code == 200


def test_api_requires_login_returns_json_401(client):
    res = client.post("/api/trade", json={"symbol": "2330", "type": "BUY", "quantity": 1})
    assert res.status_code == 401
    assert res.is_json
    assert res.get_json()["success"] is False

    res_stock = client.get("/api/stock/2330")
    assert res_stock.status_code == 401
    assert res_stock.is_json


def test_api_unexpected_error_returns_json_500(client, monkeypatch):
    monkeypatch.setitem(flask_app.app.config, "TESTING", False)
    monkeypatch.setitem(flask_app.app.config, "PROPAGATE_EXCEPTIONS", False)

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(firebase_db, "init_user_profile", _boom)
    res = client.post("/api/demo-login")
    assert res.status_code == 500
    assert res.is_json
    body = res.get_json()
    assert body["success"] is False
    assert "boom" not in body["message"]
    assert "伺服器內部錯誤" in body["message"]


def test_mock_register_and_login_flow(client):
    reg = client.post("/api/register", json={"email": "new@example.com", "password": "secret123"})
    assert reg.status_code == 200
    assert reg.get_json()["success"] is True

    # GET /logout 應被拒絕 (405)，僅允許 POST
    assert client.get("/logout").status_code == 405
    client.post("/logout")

    bad = client.post("/api/backend-login", json={"email": "new@example.com", "password": "wrong"})
    assert bad.status_code == 400
    assert bad.get_json()["success"] is False

    ok = client.post("/api/backend-login", json={"email": "new@example.com", "password": "secret123"})
    assert ok.status_code == 200
    assert ok.get_json()["success"] is True


def test_security_headers_and_csrf_and_input_guards(client):
    login_page = client.get("/login")
    assert login_page.headers.get("X-Content-Type-Options") == "nosniff"
    assert login_page.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert login_page.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"

    # 跨站 Origin POST 應被拒絕 (403)
    csrf_res = client.post("/api/demo-login", headers={"Origin": "https://evil.example.com"})
    assert csrf_res.status_code == 403

    # 傳統 HTML form-urlencoded POST 打 /api/* 應被拒絕 (415)
    form_res = client.post("/api/demo-login", data={"foo": "bar"})
    assert form_res.status_code == 415

    # 正常登入後測試交易參數嚴格檢查
    client.post("/api/demo-login", json={})

    # 布林值 quantity=True 不得當作 1 股通過
    bool_qty = client.post("/api/trade", json={"symbol": "2330", "type": "BUY", "quantity": True})
    assert bool_qty.status_code == 400

    # 非法股票代號格式不得通過
    bad_sym = client.post("/api/trade", json={"symbol": "../../etc/passwd", "type": "BUY", "quantity": 100})
    assert bad_sym.status_code == 400


def test_get_db_falls_back_when_firestore_probe_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(firebase_db, "_db", None)
    monkeypatch.setattr(firebase_db, "_is_mock", False)
    monkeypatch.setattr(firebase_db, "_firebase_error", None)
    monkeypatch.delenv("USE_MOCK_DB", raising=False)
    monkeypatch.delenv("FIREBASE_REQUIRED", raising=False)

    fake_key = tmp_path / "key.json"
    fake_key.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT_KEY", str(fake_key))
    monkeypatch.setattr(firebase_db.firebase_admin, "_apps", ["dummy"])

    class _BadDoc:
        def get(self, timeout=5):
            raise PermissionError("403 Permission denied")

    class _BadCollection:
        def document(self, _):
            return _BadDoc()

    class _BadClient:
        def collection(self, _):
            return _BadCollection()

    monkeypatch.setattr(firebase_db.firestore, "client", lambda: _BadClient())

    db = firebase_db.get_db()
    assert db is None
    assert firebase_db.is_mock_mode() is True
    assert "403 Permission denied" in (firebase_db.get_firebase_error() or "")


def test_ui_templates_and_chinese_names(client, monkeypatch):
    stock_api._name_cache.clear()
    assert stock_api.get_stock_chinese_name("2330.TW") == "台積電"
    assert stock_api.get_stock_chinese_name("0050") == "元大台灣50"
    assert stock_api._get_display_name("0050.TW", None) == "元大台灣50"

    login_res = client.get("/login")
    assert login_res.status_code == 200
    login_html = login_res.get_data(as_text=True)
    assert "themeToggleBtn" in login_html
    assert "togglePasswordVisibility" in login_html

    def _fake_info(sym, force_refresh=False):
        code = stock_api.normalize_symbol(sym).split(".")[0] or "2330"
        return {
            "symbol": f"{code}.TW",
            "clean_code": code,
            "display_name": stock_api.get_stock_chinese_name(code) or code,
            "market_badge": "上市 ETF" if code.startswith("00") else "上市 TWSE",
            "current_price": 100.0,
            "previous_close": 98.0,
            "change": 2.0,
            "change_percent": 2.04,
            "currency": "TWD",
            "volume": 5000000,
            "high": 101.0,
            "low": 98.0,
            "open": 99.0,
            "date": "2026-11-24",
        }

    monkeypatch.setattr(stock_api, "get_stock_info", _fake_info)
    monkeypatch.setattr(
        stock_api,
        "get_historical_kline",
        lambda sym, period="1y": [
            {"time": "2026-11-24", "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 5000000}
        ],
    )
    monkeypatch.setattr(
        stock_api,
        "get_batch_stock_info",
        lambda syms, force_refresh=False: {s: _fake_info(s) for s in syms},
    )
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: _fake_ob(sym, odd_lot=odd_lot, price=100.0),
    )
    monkeypatch.setattr(
        twse_matching,
        "now_taipei",
        lambda: datetime.datetime(2026, 11, 25, 10, 30, 0, tzinfo=twse_matching.TPE_TZ),
    )

    client.post("/api/demo-login", json={})
    client.post("/api/trade", json={"symbol": "2330", "type": "BUY", "quantity": 1000})

    dash_res = client.get("/")
    assert dash_res.status_code == 200
    dash_html = dash_res.get_data(as_text=True)
    assert "Portfolio Allocation" in dash_html
    assert "台積電" in dash_html
    assert "holdingsSearch" in dash_html
    assert "txTypeFilterGroup" in dash_html

    trade_2330 = client.get("/trade?symbol=2330")
    assert trade_2330.status_code == 200
    html_2330 = trade_2330.get_data(as_text=True)
    assert "台積電" in html_2330
    assert "computeSMA" in html_2330
    assert "chartLegendBar" in html_2330
    assert "orderEstPnlRow" in html_2330

    trade_0050 = client.get("/trade?symbol=0050")
    assert trade_0050.status_code == 200
    html_0050 = trade_0050.get_data(as_text=True)
    assert "元大台灣50" in html_0050
    assert "上市 ETF" in html_0050


def test_orderbook_and_orders_api(client, monkeypatch):
    monkeypatch.setattr(
        twse_matching,
        "now_taipei",
        lambda: datetime.datetime(2026, 11, 25, 10, 30, 0, tzinfo=twse_matching.TPE_TZ),
    )
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: _fake_ob(sym, odd_lot=odd_lot, price=200.0),
    )

    client.post("/api/demo-login", json={})

    # 1. 五檔 API
    ob_res = client.get("/api/orderbook/2330")
    assert ob_res.status_code == 200
    ob_data = ob_res.get_json()
    assert ob_data["success"] is True
    assert ob_data["session"]["session"] == "CONTINUOUS"
    assert len(ob_data["orderbook"]["asks"]) == 1

    # 2. 送出未穿價限價 ROD 買單 (委託 190 < 賣一 200) -> PENDING 圈存
    ord_res = client.post(
        "/api/trade",
        json={
            "symbol": "2330",
            "type": "BUY",
            "quantity": 1000,
            "order_type": "LIMIT",
            "time_in_force": "ROD",
            "limit_price": 190.0,
        },
    )
    assert ord_res.status_code == 200
    ord_body = ord_res.get_json()
    assert ord_body["success"] is True
    order_id = ord_body["data"]["order"]["id"]
    assert ord_body["data"]["order"]["status"] == "PENDING"
    assert ord_body["data"]["reserved_cash"] > 190000.0

    # 3. 查詢委託匣
    list_res = client.get("/api/orders")
    assert list_res.status_code == 200
    assert len(list_res.get_json()["orders"]) == 1

    # 4. 手動刪單退還圈存資金
    cancel_res = client.post(f"/api/orders/{order_id}/cancel", json={})
    assert cancel_res.status_code == 200
    c_body = cancel_res.get_json()
    assert c_body["success"] is True
    assert c_body["data"]["cash_balance"] == 1000000.0
    assert c_body["data"]["reserved_cash"] == 0.0

    # 5. 若無法取得證交所真實五檔，回傳 503 拒絕假裝成交
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: None,
    )
    fail_res = client.post("/api/trade", json={"symbol": "2330", "type": "BUY", "quantity": 1000})
    assert fail_res.status_code == 503
    assert fail_res.get_json()["success"] is False


def test_cron_sync_endpoint_and_fast_workspace(client, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "test-cron-secret-2026")
    # 1. 未帶金鑰或錯誤金鑰應回 403
    unauth = client.post("/api/cron/sync", json={})
    assert unauth.status_code == 403

    bad = client.post("/api/cron/sync", json={}, headers={"X-Cron-Secret": "wrong"})
    assert bad.status_code == 403

    # 2. 盤中送出一筆買進限價 190 (當賣一為 200) -> PENDING 圈存
    monkeypatch.setattr(
        twse_matching,
        "now_taipei",
        lambda: datetime.datetime(2026, 11, 25, 10, 0, 0, tzinfo=twse_matching.TPE_TZ),
    )
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: _fake_ob(sym, odd_lot=odd_lot, price=200.0),
    )
    client.post("/api/demo-login", json={})
    ord_res = client.post(
        "/api/trade",
        json={
            "symbol": "2330",
            "type": "BUY",
            "quantity": 1000,
            "order_type": "LIMIT",
            "time_in_force": "ROD",
            "limit_price": 190.0,
        },
    )
    assert ord_res.status_code == 200
    assert ord_res.get_json()["data"]["order"]["status"] == "PENDING"

    # 3. 之後市場賣一降到 188，由 Cloud Scheduler 打 /api/cron/sync 自動掃單撮合
    monkeypatch.setattr(
        stock_api,
        "get_realtime_orderbook",
        lambda sym, odd_lot=False, force_refresh=False: _fake_ob(sym, odd_lot=odd_lot, price=188.0),
    )
    cron_res = client.post(
        "/api/cron/sync",
        json={},
        headers={"X-Cron-Secret": "test-cron-secret-2026"},
    )
    assert cron_res.status_code == 200
    c_body = cron_res.get_json()
    assert c_body["success"] is True
    assert c_body["summary"]["orders_updated_count"] == 1

    # 4. 驗證 /trade 可由 orderbook 直接渲染且 kline 快取未命中時秒吐頁面
    stock_api._kline_cache.clear()
    trade_res = client.get("/trade?symbol=2330")
    assert trade_res.status_code == 200
    assert "台積電" in trade_res.get_data(as_text=True)


def test_guide_page_public_and_authenticated(client):
    # 未登入新手與評審可直接瀏覽 /guide
    pub = client.get("/guide")
    assert pub.status_code == 200
    pub_html = pub.get_data(as_text=True)
    assert "紅漲綠跌" in pub_html
    assert "T+2 交割制度" in pub_html
    assert "runCostCalc" in pub_html
    assert "quizContainer" in pub_html

    # 登入頁需包含連往 /guide 的入口
    login_html = client.get("/login").get_data(as_text=True)
    assert "/guide" in login_html

    # 已登入狀態亦可正常開啟 /guide
    client.post("/api/demo-login", json={})
    auth_res = client.get("/guide")
    assert auth_res.status_code == 200


def test_hardened_security_defenses(client, monkeypatch):
    # 1. X-Forwarded-Host 偽造不得繞過同源檢查
    host_poison = client.post(
        "/api/demo-login",
        json={},
        headers={"X-Forwarded-Host": "evil.example.com", "Origin": "https://evil.example.com"},
    )
    assert host_poison.status_code == 403

    # 2. Sec-Fetch-Site: cross-site 無 Origin 亦須被 403 攔截
    sfs_res = client.post("/api/demo-login", json={}, headers={"Sec-Fetch-Site": "cross-site"})
    assert sfs_res.status_code == 403

    # 3. 完整資安標頭 (CSP / Permissions-Policy / Cache-Control)
    login_res = client.get("/login")
    assert "default-src 'self'" in (login_res.headers.get("Content-Security-Policy") or "")
    assert "camera=()" in (login_res.headers.get("Permissions-Policy") or "")

    # 4. JSON 型別混淆（非字串 password/email）回傳 400
    bad_type = client.post("/api/register", json={"email": "a@b.com", "password": ["1", "2", "3", "4", "5", "6"]})
    assert bad_type.status_code == 400

    # 5. 已登入後 /api/* 回傳 no-store，且非法 order_id 格式回傳 400
    client.post("/api/demo-login", json={})
    orders_res = client.get("/api/orders")
    assert orders_res.status_code == 200
    assert "no-store" in (orders_res.headers.get("Cache-Control") or "")

    bad_oid = client.post("/api/orders/invalid$id/cancel", json={})
    assert bad_oid.status_code == 400

    # 6. 超大請求 (> 64KB) 回傳 413
    oversized = client.post(
        "/api/register",
        data='{"email":"a@b.com","password":"' + ("x" * 70000) + '"}',
        content_type="application/json",
    )
    assert oversized.status_code == 413

    # 7. 速率限制 (>12 次/分鐘) 回傳 429
    flask_app._rate_limiter.reset()
    monkeypatch.setitem(flask_app.app.config, "RATELIMIT_ENABLED", True)
    statuses = [client.post("/api/backend-login", json={"email": "a@b.com", "password": "wrong"}).status_code for _ in range(13)]
    assert statuses[-1] == 429
    flask_app._rate_limiter.reset()
