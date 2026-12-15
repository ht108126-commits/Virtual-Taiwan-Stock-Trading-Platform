import json
import pandas as pd
import stock_api


class _FakeTicker:
    def __init__(self, hist_5d, hist_1y, fast_info=None):
        self._hist_5d = hist_5d
        self._hist_1y = hist_1y
        self.fast_info = fast_info or {}

    def history(self, period="5d", interval="1d"):
        return self._hist_5d if period == "5d" else self._hist_1y


def _make_df(rows, dates):
    idx = pd.to_datetime(dates)
    return pd.DataFrame(rows, index=idx)


def test_trailing_nan_row_patched_from_fast_info(monkeypatch):
    stock_api._symbol_cache.clear()
    stock_api._name_cache.clear()
    stock_api._info_cache.clear()
    stock_api._kline_cache.clear()

    df_5d = _make_df(
        [
            {"Open": 103.5, "High": 104.2, "Low": 100.8, "Close": 100.95, "Volume": 1000},
            {"Open": float("nan"), "High": float("nan"), "Low": float("nan"), "Close": float("nan"), "Volume": 2000},
        ],
        ["2026-11-12", "2026-11-13"],
    )
    fake_ticker = _FakeTicker(
        hist_5d=df_5d,
        hist_1y=df_5d,
        fast_info={
            "company_name": "0050 ETF",
            "lastPrice": 102.5,
            "open": 102.85,
            "dayHigh": 104.4,
            "dayLow": 102.1,
            "lastVolume": 2000,
        },
    )
    monkeypatch.setattr(stock_api.yf, "Ticker", lambda sym: fake_ticker)

    info = stock_api.get_stock_info("0050")
    assert info is not None
    assert info["current_price"] == 102.5
    assert info["previous_close"] == 100.95
    assert info["change"] == 1.55
    assert info["open"] == 102.85

    kline = stock_api.get_historical_kline("0050", period="1y")
    assert len(kline) == 2
    assert kline[-1]["close"] == 102.5
    json.dumps({"info": info, "kline": kline}, allow_nan=False)


def test_nan_rows_dropped_when_fast_info_empty_and_dates_deduped(monkeypatch):
    stock_api._symbol_cache.clear()
    stock_api._name_cache.clear()
    stock_api._info_cache.clear()
    stock_api._kline_cache.clear()

    df = _make_df(
        [
            {"Open": 99.0, "High": 100.0, "Low": 98.0, "Close": 99.5, "Volume": 500},
            {"Open": 99.0, "High": 101.0, "Low": 98.5, "Close": 100.0, "Volume": 600},
            {"Open": float("nan"), "High": float("nan"), "Low": float("nan"), "Close": float("nan"), "Volume": float("nan")},
        ],
        ["2026-11-12", "2026-11-12", "2026-11-13"],
    )
    fake_ticker = _FakeTicker(hist_5d=df, hist_1y=df, fast_info={"company_name": "Test ETF"})
    monkeypatch.setattr(stock_api.yf, "Ticker", lambda sym: fake_ticker)

    info = stock_api.get_stock_info("0050")
    assert info["current_price"] == 100.0
    assert info["date"] == "2026-11-12"

    kline = stock_api.get_historical_kline("0050", period="1y")
    assert len(kline) == 1
    assert kline[0]["time"] == "2026-11-12"
    assert kline[0]["close"] == 100.0
    json.dumps({"info": info, "kline": kline}, allow_nan=False)
