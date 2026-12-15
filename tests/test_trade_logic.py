import datetime
import pytest
import firebase_db


@pytest.fixture
def mock_store(tmp_path, monkeypatch):
    store_file = tmp_path / "test_store.json"
    monkeypatch.setattr(firebase_db, "_mock_file", store_file)
    monkeypatch.setattr(firebase_db, "_db", None)
    monkeypatch.setattr(firebase_db, "_is_mock", True)
    monkeypatch.setattr(firebase_db, "get_db", lambda: None)
    monkeypatch.setenv("TW_FEE_DISCOUNT", "0.6")
    return store_file


def test_buy_and_sell_whole_lot_with_fee_tax_and_realized_pnl(mock_store):
    uid = "u_test_1"
    firebase_db.init_user_profile(uid, "test@example.com")

    # 買進 1000 股 @ 100 = 100,000; 手續費 floor(100000 * 0.001425 * 0.6) = 85
    ok, msg, res = firebase_db.execute_trade(uid, "2330.TW", "BUY", 1000, 100.0)
    assert ok is True
    assert res["fee"] == 85
    assert res["tax"] == 0
    assert res["net_amount"] == 100085.0
    assert res["cash_balance"] == 1000000.0 - 100085.0
    assert res["holding"]["total_quantity"] == 1000
    expected_avg = round(100085 / 1000, 2)
    assert res["holding"]["average_cost"] == expected_avg

    # 賣出 1000 股 @ 120 = 120,000; 手續費 floor(120000 * 0.001425 * 0.6) = 102; 證交稅 0.3% = 360
    ok, msg, sell_res = firebase_db.execute_trade(uid, "2330.TW", "SELL", 1000, 120.0)
    assert ok is True
    assert sell_res["fee"] == 102
    assert sell_res["tax"] == 360
    assert sell_res["net_amount"] == 120000.0 - 102 - 360
    assert sell_res["holding"]["total_quantity"] == 0
    assert sell_res["realized_pnl"] == round((120000.0 - 102 - 360) - (expected_avg * 1000), 2)

    # 全數賣出後持股應清空
    assert firebase_db.get_user_holdings(uid) == []


def test_odd_lot_and_etf_tax_rate(mock_store):
    uid = "u_test_2"
    firebase_db.init_user_profile(uid, "etf@example.com")

    # 買進零股 10 股 @ 100 = 1,000; 零股低消 NT$1
    ok, _, buy_res = firebase_db.execute_trade(uid, "0050.TW", "BUY", 10, 100.0)
    assert ok is True
    assert buy_res["fee"] == 1

    # 賣出 ETF 10 股 @ 100 = 1,000; 證交稅 0.1% = floor(1000 * 0.001) = 1
    ok, _, sell_res = firebase_db.execute_trade(uid, "0050.TW", "SELL", 10, 100.0)
    assert ok is True
    assert sell_res["fee"] == 1
    assert sell_res["tax"] == 1


def test_insufficient_cash_and_holdings(mock_store):
    uid = "u_test_3"
    firebase_db.init_user_profile(uid, "err@example.com")

    ok, msg, _ = firebase_db.execute_trade(uid, "2330.TW", "BUY", 2000, 600.0)
    assert ok is False
    assert "現金餘額不足" in msg

    ok, msg, _ = firebase_db.execute_trade(uid, "2330.TW", "SELL", 100, 600.0)
    assert ok is False
    assert "持股庫存不足" in msg


def test_mock_verify_token_is_deterministic(mock_store):
    c1 = firebase_db.verify_firebase_token("some_random_token_123")
    c2 = firebase_db.verify_firebase_token("some_random_token_123")
    assert c1["uid"] == c2["uid"]
    assert c1["uid"].startswith("user_")


def test_format_taipei_timestamp_converts_utc_to_tpe():
    utc_dt = datetime.datetime(2026, 11, 26, 3, 13, 54, tzinfo=datetime.timezone.utc)
    assert firebase_db._format_taipei_timestamp(utc_dt) == "2026-11-26 11:13:54"

    tpe_tz = datetime.timezone(datetime.timedelta(hours=8))
    tpe_dt = datetime.datetime(2026, 11, 26, 11, 13, 54, tzinfo=tpe_tz)
    assert firebase_db._format_taipei_timestamp(tpe_dt) == "2026-11-26 11:13:54"
