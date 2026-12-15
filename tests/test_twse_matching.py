import datetime
import math
import pytest
import firebase_db
import twse_matching


@pytest.fixture
def mock_store(tmp_path, monkeypatch):
    store_file = tmp_path / "twse_test_store.json"
    monkeypatch.setattr(firebase_db, "_mock_file", store_file)
    monkeypatch.setattr(firebase_db, "_db", None)
    monkeypatch.setattr(firebase_db, "_is_mock", True)
    monkeypatch.setattr(firebase_db, "get_db", lambda: None)
    monkeypatch.setenv("TW_FEE_DISCOUNT", "0.6")
    return store_file


def _sample_ob(
    symbol="2330.TW",
    quote_date="2026-11-25",
    asks=None,
    bids=None,
    limit_up=110.0,
    limit_down=90.0,
    last_price=100.0,
    status_flag="0",
    odd_lot=False,
):
    return {
        "symbol": symbol,
        "clean_code": symbol.split(".")[0],
        "display_name": "台積電",
        "exchange": "TWSE",
        "odd_lot": odd_lot,
        "last_trade_price": last_price,
        "last_trade_vol": 5,
        "prev_close": 100.0,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "limit_up": limit_up,
        "limit_down": limit_down,
        "status_flag": status_flag,
        "quote_date": quote_date,
        "quote_time": "10:30:00",
        "asks": asks if asks is not None else [{"price": 100.0, "shares": 2000, "lots": 2}, {"price": 100.5, "shares": 3000, "lots": 3}],
        "bids": bids if bids is not None else [{"price": 99.5, "shares": 2000, "lots": 2}, {"price": 99.0, "shares": 4000, "lots": 4}],
    }


def _intraday_dt(hour=10, minute=30):
    return datetime.datetime(2026, 11, 25, hour, minute, 0, tzinfo=twse_matching.TPE_TZ)


def test_tick_size_all_tiers_and_etf():
    assert twse_matching.validate_tick_size(9.87, "2303.TW")[0] is True
    assert twse_matching.validate_tick_size(15.25, "2303.TW")[0] is True
    assert twse_matching.validate_tick_size(15.23, "2303.TW")[0] is False
    assert twse_matching.validate_tick_size(75.3, "2317.TW")[0] is True
    assert twse_matching.validate_tick_size(75.35, "2317.TW")[0] is False
    assert twse_matching.validate_tick_size(215.5, "2317.TW")[0] is True
    assert twse_matching.validate_tick_size(215.2, "2317.TW")[0] is False
    assert twse_matching.validate_tick_size(751.0, "2454.TW")[0] is True
    assert twse_matching.validate_tick_size(751.5, "2454.TW")[0] is False
    assert twse_matching.validate_tick_size(2140.0, "2330.TW")[0] is True
    assert twse_matching.validate_tick_size(2141.0, "2330.TW")[0] is False

    # ETF 0050 >= 50 每檔 0.05
    assert twse_matching.validate_tick_size(90.15, "0050.TW")[0] is True
    assert twse_matching.validate_tick_size(90.12, "0050.TW")[0] is False
    assert twse_matching.step_tick_price(100.0, -1, "2317.TW") == 99.9
    assert twse_matching.step_tick_price(100.0, 1, "2317.TW") == 100.5


def test_order_validation_guards():
    ob = _sample_ob()
    sess = twse_matching.determine_market_session(ob, odd_lot=False, now_dt=_intraday_dt())

    # 禁止整張與零股混在同一筆 (1200股)
    ok, msg = twse_matching.validate_order_params("2330.TW", "BUY", "LIMIT", "ROD", 1200, 100.0, ob, sess)
    assert ok is False
    assert "整數倍" in msg

    # 超出漲跌停
    ok, msg = twse_matching.validate_order_params("2330.TW", "BUY", "LIMIT", "ROD", 1000, 115.0, ob, sess)
    assert ok is False
    assert "漲跌停" in msg

    # 盤中零股不得下市價單或 IOC/FOK
    odd_sess = twse_matching.determine_market_session(ob, odd_lot=True, now_dt=_intraday_dt())
    ok, msg = twse_matching.validate_order_params("2330.TW", "BUY", "MARKET", "IOC", 100, None, ob, odd_sess)
    assert ok is False
    assert "ROD 限價單" in msg


def test_sweep_multiple_levels_slippage_and_settlement(mock_store):
    uid = "u_sweep"
    firebase_db.init_user_profile(uid, "sweep@example.com")
    ob = _sample_ob(
        asks=[
            {"price": 100.0, "shares": 2000, "lots": 2},
            {"price": 100.5, "shares": 3000, "lots": 3},
        ]
    )
    sess = twse_matching.determine_market_session(ob, odd_lot=False, now_dt=_intraday_dt())

    # 買進 4 張 (4000股) 市價 IOC -> 吃掉賣一 2000股@100 + 賣二 2000股@100.5
    ok, msg, res = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "MARKET", "IOC", 4000, None, ob, sess, now_dt=_intraday_dt()
    )
    assert ok is True
    assert res["order"]["status"] == "FILLED"
    assert res["order"]["filled_quantity"] == 4000
    assert res["order"]["avg_fill_price"] == 100.25
    expected_gross = 2000 * 100.0 + 2000 * 100.5
    expected_fee = max(20, math.floor(expected_gross * 0.001425 * 0.6))
    assert res["fee"] == expected_fee
    # T 日成交：交割戶存款維持 100 萬，可用購買力即時扣減，建立 2026-11-27 09:00 待交割
    assert res["cash_balance"] == 1000000.0
    assert res["available_cash"] == 1000000.0 - (expected_gross + expected_fee)
    assert res["settlement_date"] == "2026-11-27"
    assert res["settlement_due_iso"] == "2026-11-27 09:00:00"

    # 推進至 T+2 09:00:00 自動扣款
    t2_due = datetime.datetime(2026, 11, 27, 9, 0, 0, tzinfo=twse_matching.TPE_TZ)
    settled = firebase_db.settle_t2_transactions(uid, now_dt=t2_due)
    assert len(settled) == 1
    assert settled[0]["settlement_status"] == "SETTLED"
    assert firebase_db.get_user_profile(uid)["cash_balance"] == 1000000.0 - (expected_gross + expected_fee)


def test_fok_ioc_and_limit_up_lock(mock_store):
    uid = "u_tif"
    firebase_db.init_user_profile(uid, "tif@example.com")
    # 委賣五檔總共只有 3 張
    ob = _sample_ob(asks=[{"price": 100.0, "shares": 3000, "lots": 3}])
    sess = twse_matching.determine_market_session(ob, odd_lot=False, now_dt=_intraday_dt())

    # FOK 買 4 張 -> 深度不足整筆取消
    ok, msg, res = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "MARKET", "FOK", 4000, None, ob, sess, now_dt=_intraday_dt()
    )
    assert ok is False
    assert "FOK" in msg
    assert res["order"]["status"] == "CANCELLED"
    assert firebase_db.get_user_profile(uid)["cash_balance"] == 1000000.0

    # IOC 買 4 張 -> 吃掉 3 張後剩餘 1 張取消
    ok, msg, res = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "MARKET", "IOC", 4000, None, ob, sess, now_dt=_intraday_dt()
    )
    assert ok is True
    assert res["order"]["status"] == "PARTIAL_CANCELLED"
    assert res["order"]["filled_quantity"] == 3000

    # 鎖漲停 (asks=[]) -> 市價 IOC 立即取消
    locked_ob = _sample_ob(asks=[], limit_up=110.0)
    ok, msg, res = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "MARKET", "IOC", 1000, None, locked_ob, sess, now_dt=_intraday_dt()
    )
    assert ok is False
    assert res["order"]["status"] == "CANCELLED"


def test_rod_reserve_sync_fill_cancel_and_expire(mock_store):
    uid = "u_rod"
    firebase_db.init_user_profile(uid, "rod@example.com")
    ob_high = _sample_ob(asks=[{"price": 105.0, "shares": 5000, "lots": 5}])
    sess = twse_matching.determine_market_session(ob_high, odd_lot=False, now_dt=_intraday_dt(10, 0))

    # 1. 掛 ROD 限價 100 買 5 張 -> 未穿價進入 PENDING，交割戶未扣款，購買力已圈存
    ok, _, res = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "LIMIT", "ROD", 5000, 100.0, ob_high, sess, now_dt=_intraday_dt(10, 0)
    )
    assert ok is True
    assert res["order"]["status"] == "PENDING"
    expected_res1 = firebase_db._calc_buy_reserve(100.0, 5000)
    assert res["order"]["reserved_cash"] == expected_res1
    assert firebase_db.get_user_profile(uid)["cash_balance"] == 1000000.0
    assert res["available_cash"] == 1000000.0 - expected_res1

    # 2. 防止超額重複掛單（此時購買力不足再掛 6 張 @ 100）
    ok2, msg2, _ = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "LIMIT", "ROD", 6000, 100.0, ob_high, sess, now_dt=_intraday_dt(10, 1)
    )
    assert ok2 is False
    assert "不足" in msg2

    # 3. 價格下跌，賣一來到 99.0 -> sync_pending_orders 自動以 99.0 成交並釋放多圈差額回可用購買力
    ob_low = _sample_ob(asks=[{"price": 99.0, "shares": 10000, "lots": 10}])
    updates = firebase_db.sync_pending_orders(
        uid, lambda sym, odd_lot=False: ob_low, now_dt=_intraday_dt(10, 5)
    )
    assert len(updates) == 1
    assert updates[0]["status"] == "FILLED"
    actual_cost = 99.0 * 5000 + max(20, math.floor(99.0 * 5000 * 0.001425 * 0.6))
    assert firebase_db.get_user_profile(uid)["cash_balance"] == 1000000.0
    summary = firebase_db.get_user_reserved_summary(uid)
    assert summary["t2_pending_payable"] == actual_cost
    assert summary["available_cash"] == round(1000000.0 - actual_cost, 2)

    # 4. 賣單庫存圈存防重賣：持有 5 張，掛賣 3 張 PENDING，再賣 3 張應遭拒絕，手動刪單後可再賣
    ok_s1, _, s1 = firebase_db.submit_twse_order(
        uid, "2330.TW", "SELL", "LIMIT", "ROD", 3000, 108.0, ob_high, sess, now_dt=_intraday_dt(10, 10)
    )
    assert ok_s1 is True
    assert s1["order"]["status"] == "PENDING"

    ok_s2, msg_s2, _ = firebase_db.submit_twse_order(
        uid, "2330.TW", "SELL", "LIMIT", "ROD", 3000, 108.0, ob_high, sess, now_dt=_intraday_dt(10, 11)
    )
    assert ok_s2 is False
    assert "圈存" in msg_s2

    ok_cancel, _, _ = firebase_db.cancel_order(uid, s1["order"]["id"], now_dt=_intraday_dt(10, 12))
    assert ok_cancel is True

    # 5. 收盤後當日未成交買單自動 EXPIRED 釋放購買力
    avail_before_expire = firebase_db.get_user_reserved_summary(uid)["available_cash"]
    ok_b2, _, b2 = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "LIMIT", "ROD", 1000, 92.0, ob_high, sess, now_dt=_intraday_dt(10, 15)
    )
    assert ok_b2 is True
    assert firebase_db.get_user_reserved_summary(uid)["available_cash"] < avail_before_expire

    exp_updates = firebase_db.sync_pending_orders(
        uid, lambda sym, odd_lot=False: ob_high, now_dt=_intraday_dt(13, 36)
    )
    assert any(u["id"] == b2["order"]["id"] and u["status"] == "EXPIRED" for u in exp_updates)
    assert firebase_db.get_user_reserved_summary(uid)["available_cash"] == avail_before_expire

    # 6. T+2 09:00 到期正式扣款
    t2_due = datetime.datetime(2026, 11, 27, 9, 0, 0, tzinfo=twse_matching.TPE_TZ)
    firebase_db.sync_pending_orders(uid, lambda sym, odd_lot=False: ob_high, now_dt=t2_due)
    assert firebase_db.get_user_profile(uid)["cash_balance"] == round(1000000.0 - actual_cost, 2)


def test_t2_settlement_cycle_netting_and_weekend_skip(mock_store):
    # 1. 營業日與跨週末/假日推算
    assert twse_matching.compute_t2_settlement_info("2026-11-25")["settlement_date"] == "2026-11-27"  # 週三->週五
    assert twse_matching.compute_t2_settlement_info("2026-11-26")["settlement_date"] == "2026-11-30"  # 週四->下週一
    assert twse_matching.compute_t2_settlement_info("2026-11-27")["settlement_date"] == "2026-12-01"  # 週五->下週二
    assert twse_matching.compute_t2_settlement_info("2026-12-31")["settlement_date"] == "2027-01-05"  # 跨元旦與週末

    # 2. 同日買賣餘額交割軋差 + 08:59:59 未扣款、09:00:00 準時扣款入帳
    uid = "u_t2_net"
    firebase_db.init_user_profile(uid, "t2@example.com")
    wed_dt = datetime.datetime(2026, 11, 25, 10, 0, 0, tzinfo=twse_matching.TPE_TZ)
    ob = _sample_ob(
        quote_date="2026-11-25",
        asks=[{"price": 100.0, "shares": 10000, "lots": 10}],
        bids=[{"price": 120.0, "shares": 10000, "lots": 10}],
    )
    sess = twse_matching.determine_market_session(ob, odd_lot=False, now_dt=wed_dt)

    ok_b, _, res_b = firebase_db.submit_twse_order(
        uid, "2330.TW", "BUY", "MARKET", "IOC", 6000, None, ob, sess, now_dt=wed_dt
    )
    assert ok_b is True
    ok_s, _, res_s = firebase_db.submit_twse_order(
        uid, "2330.TW", "SELL", "MARKET", "IOC", 4000, None, ob, sess, now_dt=wed_dt
    )
    assert ok_s is True

    # 週三交割戶仍在 100 萬，週五應付淨額 = buy_net - sell_net
    summary = firebase_db.get_user_reserved_summary(uid)
    assert summary["bank_cash_balance"] == 1000000.0
    assert summary["t2_pending_payable"] == res_b["net_amount"]
    assert summary["t2_pending_receivable"] == res_s["net_amount"]
    assert len(summary["t2_schedule"]) == 1
    expected_final_cash = round(1000000.0 + res_s["net_amount"] - res_b["net_amount"], 2)
    assert summary["t2_schedule"][0]["projected_bank_balance"] == expected_final_cash
    assert summary["available_cash"] == expected_final_cash

    # 週五 08:59:59 尚未到達交割時間 -> 不扣款
    before_9am = datetime.datetime(2026, 11, 27, 8, 59, 59, tzinfo=twse_matching.TPE_TZ)
    assert firebase_db.settle_t2_transactions(uid, now_dt=before_9am) == []
    assert firebase_db.get_user_profile(uid)["cash_balance"] == 1000000.0

    # 週五 09:00:00 準時扣款入帳，全部轉為 SETTLED
    at_9am = datetime.datetime(2026, 11, 27, 9, 0, 0, tzinfo=twse_matching.TPE_TZ)
    settled = firebase_db.settle_t2_transactions(uid, now_dt=at_9am)
    assert len(settled) == 2
    assert all(x["settlement_status"] == "SETTLED" for x in settled)
    assert firebase_db.get_user_profile(uid)["cash_balance"] == expected_final_cash
