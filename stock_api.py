import math
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Any, List, Optional, Tuple
import requests
import yfinance as yf
import pandas as pd

VALID_KLINE_PERIODS = ("1mo", "3mo", "6mo", "1y", "2y", "5y", "max")
DEFAULT_KLINE_PERIOD = "1y"
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,10}(\.(TW|TWO))?$")

TW_STOCK_NAMES: Dict[str, str] = {
    "0050": "元大台灣50",
    "0056": "元大高股息",
    "006208": "富邦台50",
    "00679B": "元大美債20年",
    "00713": "元大台灣高息低波",
    "00878": "國泰永續高股息",
    "00919": "群益台灣精選高息",
    "00929": "復華台灣科技優息",
    "00940": "元大台灣價值高息",
    "1101": "台泥",
    "1216": "統一",
    "1301": "台塑",
    "1303": "南亞",
    "1326": "台化",
    "1503": "士電",
    "1513": "中興電",
    "1519": "華城",
    "2002": "中鋼",
    "2207": "和泰車",
    "2301": "光寶科",
    "2303": "聯電",
    "2308": "台達電",
    "2317": "鴻海",
    "2327": "國巨",
    "2330": "台積電",
    "2345": "智邦",
    "2357": "華碩",
    "2368": "金像電",
    "2376": "技嘉",
    "2379": "瑞昱",
    "2382": "廣達",
    "2395": "研華",
    "2408": "南亞科",
    "2412": "中華電",
    "2454": "聯發科",
    "2603": "長榮",
    "2609": "陽明",
    "2610": "華航",
    "2615": "萬海",
    "2618": "長榮航",
    "2880": "華南金",
    "2881": "富邦金",
    "2882": "國泰金",
    "2883": "凱基金",
    "2884": "玉山金",
    "2885": "元大金",
    "2886": "兆豐金",
    "2887": "台新金",
    "2890": "永豐金",
    "2891": "中信金",
    "2892": "第一金",
    "2912": "統一超",
    "3008": "大立光",
    "3017": "奇鋐",
    "3034": "聯詠",
    "3037": "欣興",
    "3045": "台灣大",
    "3231": "緯創",
    "3324": "雙鴻",
    "3443": "創意",
    "3661": "世芯-KY",
    "3711": "日月光投控",
    "4904": "遠傳",
    "4938": "和碩",
    "5274": "信驊",
    "5871": "中租-KY",
    "5880": "合庫金",
    "6446": "藥華藥",
    "6505": "台塑化",
    "6669": "緯穎",
    "8069": "元太",
}


def get_stock_chinese_name(raw_symbol: str) -> Optional[str]:
    if not raw_symbol:
        return None
    clean_code = re.sub(r"\.(TW|TWO)$", "", str(raw_symbol).strip().upper())
    return TW_STOCK_NAMES.get(clean_code)


class _TTLCache:
    """Thread-safe in-memory TTL cache."""

    def __init__(self, ttl_seconds: int):
        self._ttl = ttl_seconds
        self._store: Dict[Any, Tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> Tuple[bool, Any]:
        now = time.monotonic()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if now >= expires_at:
                self._store.pop(key, None)
                return False, None
            return True, value

    def set(self, key: Any, value: Any) -> None:
        expires_at = time.monotonic() + self._ttl
        with self._lock:
            self._store[key] = (expires_at, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


_symbol_cache = _TTLCache(ttl_seconds=24 * 3600)
_name_cache = _TTLCache(ttl_seconds=24 * 3600)
_info_cache = _TTLCache(ttl_seconds=180)
_kline_cache = _TTLCache(ttl_seconds=1800)
_orderbook_cache = _TTLCache(ttl_seconds=5)

_twse_session = requests.Session()
_twse_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
})


def normalize_symbol(raw_symbol: str) -> str:
    """清理輸入的代號，移除空白並轉為大寫；若不符合台股代號白名單格式則回傳空字串。"""
    if not raw_symbol or not isinstance(raw_symbol, str):
        return ""
    cleaned = raw_symbol.strip().upper()
    if not _SYMBOL_RE.match(cleaned):
        return ""
    return cleaned


def _resolve_symbol_with_hist(
    raw_symbol: str,
) -> Tuple[Optional[str], Optional[yf.Ticker], Optional[pd.DataFrame]]:
    """
    根據台股規則解析代號，並回傳已抓取的 5 日歷史資料以避免重複請求。
    """
    symbol = normalize_symbol(raw_symbol)
    if not symbol:
        return None, None, None

    hit, cached_sym = _symbol_cache.get(symbol)
    if hit:
        if cached_sym is None:
            return None, None, None
        return cached_sym, yf.Ticker(cached_sym), None

    candidates = (
        [symbol]
        if symbol.endswith(".TW") or symbol.endswith(".TWO")
        else [f"{symbol}.TW", f"{symbol}.TWO"]
    )

    for cand in candidates:
        try:
            ticker = yf.Ticker(cand)
            hist = ticker.history(period="5d")
            if not hist.empty:
                _symbol_cache.set(symbol, cand)
                _symbol_cache.set(cand, cand)
                return cand, ticker, hist
        except Exception:
            continue

    return None, None, None


def resolve_symbol(raw_symbol: str) -> Tuple[Optional[str], Optional[yf.Ticker]]:
    """
    根據台股規則解析代號：
    若使用者輸入如 '2330'，自動先嘗試 2330.TW (上市)，若無資料再嘗試 2330.TWO (上櫃)。
    若使用者已經帶有 .TW 或 .TWO，直接使用。
    """
    symbol, ticker, _ = _resolve_symbol_with_hist(raw_symbol)
    return symbol, ticker


def _safe_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _read_fast_info(ticker: yf.Ticker, key: str) -> Optional[float]:
    try:
        fi = ticker.fast_info
        val = fi.get(key) if hasattr(fi, "get") else getattr(fi, key, None)
        return _safe_float(val)
    except Exception:
        return None


def _patch_and_clean_history(hist: pd.DataFrame, ticker: yf.Ticker) -> pd.DataFrame:
    """
    清理 yfinance 歷史資料中的 NaN / 無效列：
    若最新一列因盤後或資料延遲出現 Close=NaN（常見於台股 ETF），嘗試以 fast_info 補齊；
    並濾除所有仍無法取得有效收盤價的列，避免產生 NaN 破壞 JSON 與 K 線圖。
    """
    if hist is None or hist.empty:
        return pd.DataFrame()

    df = hist.copy()
    last_idx = df.index[-1]
    last_close = _safe_float(df.at[last_idx, "Close"]) if "Close" in df.columns else None

    if last_close is None or last_close <= 0:
        fi_close = _read_fast_info(ticker, "lastPrice")
        if fi_close is not None and fi_close > 0:
            fi_open = _read_fast_info(ticker, "open")
            fi_high = _read_fast_info(ticker, "dayHigh")
            fi_low = _read_fast_info(ticker, "dayLow")
            fi_vol = _read_fast_info(ticker, "lastVolume")

            df.at[last_idx, "Close"] = fi_close
            df.at[last_idx, "Open"] = fi_open if (fi_open and fi_open > 0) else fi_close
            df.at[last_idx, "High"] = fi_high if (fi_high and fi_high > 0) else fi_close
            df.at[last_idx, "Low"] = fi_low if (fi_low and fi_low > 0) else fi_close
            cur_vol = _safe_float(df.at[last_idx, "Volume"]) if "Volume" in df.columns else None
            if cur_vol is None or cur_vol < 0:
                df.at[last_idx, "Volume"] = fi_vol if (fi_vol and fi_vol >= 0) else 0

    for col in ("Open", "High", "Low", "Close"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    df = df[df["Close"].notna() & (df["Close"] > 0)].copy()
    if df.empty:
        return df

    for col in ("Open", "High", "Low"):
        if col not in df.columns:
            df[col] = df["Close"]
        else:
            df[col] = df[col].fillna(df["Close"])

    if "Volume" not in df.columns:
        df["Volume"] = 0
    else:
        df["Volume"] = pd.to_numeric(df["Volume"], errors="coerce").fillna(0)

    return df


def _get_display_name(symbol: str, ticker: yf.Ticker) -> str:
    hit, cached_name = _name_cache.get(symbol)
    if hit and cached_name:
        return cached_name

    zh_name = get_stock_chinese_name(symbol)
    if zh_name:
        _name_cache.set(symbol, zh_name)
        return zh_name

    display_name = None
    try:
        display_name = getattr(ticker.fast_info, "company_name", None)
    except Exception:
        display_name = None

    if not display_name:
        try:
            info = ticker.info
            display_name = info.get("shortName") or info.get("longName")
        except Exception:
            display_name = None

    resolved_name = display_name or symbol
    _name_cache.set(symbol, resolved_name)
    return resolved_name


def get_stock_info(raw_symbol: str, force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    """
    取得台股即時/最新資訊，包含最新價、前一日收盤價、漲跌幅與名稱。
    """
    norm = normalize_symbol(raw_symbol)
    if not norm:
        return None

    if not force_refresh:
        hit_sym, cached_sym = _symbol_cache.get(norm)
        if hit_sym and cached_sym:
            hit_info, cached_info = _info_cache.get(cached_sym)
            if hit_info:
                return cached_info

    symbol, ticker, hist = _resolve_symbol_with_hist(norm)
    if not symbol or not ticker:
        return None

    if not force_refresh:
        hit_info, cached_info = _info_cache.get(symbol)
        if hit_info:
            return cached_info

    try:
        if hist is None or hist.empty:
            hist = ticker.history(period="5d")
        hist = _patch_and_clean_history(hist, ticker)
        if hist.empty:
            return None

        last_row = hist.iloc[-1]
        current_price = round(float(last_row["Close"]), 2)

        if len(hist) >= 2:
            prev_close = round(float(hist.iloc[-2]["Close"]), 2)
        else:
            fi_prev = _read_fast_info(ticker, "previousClose")
            prev_close = round(fi_prev, 2) if (fi_prev and fi_prev > 0) else round(float(last_row["Open"]), 2)

        change = round(current_price - prev_close, 2)
        change_pct = round((change / prev_close) * 100, 2) if prev_close != 0 else 0.0
        display_name = _get_display_name(symbol, ticker)
        clean_code = re.sub(r"\.(TW|TWO)$", "", symbol)
        market_badge = "上櫃 TPEx" if symbol.endswith(".TWO") else ("上市 ETF" if clean_code.startswith("00") else "上市 TWSE")

        result = {
            "symbol": symbol,
            "clean_code": clean_code,
            "display_name": display_name,
            "market_badge": market_badge,
            "current_price": current_price,
            "previous_close": prev_close,
            "change": change,
            "change_percent": change_pct,
            "currency": "TWD",
            "volume": int(last_row.get("Volume", 0)),
            "high": round(float(last_row["High"]), 2),
            "low": round(float(last_row["Low"]), 2),
            "open": round(float(last_row["Open"]), 2),
            "date": last_row.name.strftime("%Y-%m-%d"),
        }
        _info_cache.set(symbol, result)
        return result
    except Exception as e:
        print(f"Error fetching stock info for {raw_symbol}: {e}")
        return None


def get_batch_stock_info(
    symbols: List[str], force_refresh: bool = False
) -> Dict[str, Optional[Dict[str, Any]]]:
    """並發批次取得多檔台股即時資訊。"""
    unique_symbols = list(dict.fromkeys(s for s in symbols if s))
    if not unique_symbols:
        return {}

    max_workers = min(8, len(unique_symbols))
    results: Dict[str, Optional[Dict[str, Any]]] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            sym: executor.submit(get_stock_info, sym, force_refresh)
            for sym in unique_symbols
        }
        for sym, fut in futures.items():
            try:
                results[sym] = fut.result()
            except Exception:
                results[sym] = None
    return results


def build_stock_info_from_orderbook(
    ob: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """直接由證交所即時五檔組出個股報價資訊，避免阻塞等待 yfinance 5 日歷史。"""
    if not ob:
        return None
    symbol = ob.get("symbol")
    clean_code = ob.get("clean_code") or (str(symbol).split(".")[0] if symbol else "")
    if not symbol or not clean_code:
        return None

    last_p = _safe_float(ob.get("last_trade_price"))
    prev_close = _safe_float(ob.get("prev_close"))
    current_price = last_p if (last_p and last_p > 0) else prev_close
    if current_price is None or current_price <= 0:
        return None

    prev = prev_close if (prev_close and prev_close > 0) else current_price
    current_price = round(current_price, 2)
    prev = round(prev, 2)
    change = round(current_price - prev, 2)
    change_pct = round((change / prev) * 100, 2) if prev != 0 else 0.0
    market_badge = (
        "上櫃 TPEx"
        if symbol.endswith(".TWO")
        else ("上市 ETF" if clean_code.startswith("00") else "上市 TWSE")
    )
    open_p = _safe_float(ob.get("open"))
    high_p = _safe_float(ob.get("high"))
    low_p = _safe_float(ob.get("low"))
    total_lots = int(ob.get("total_volume") or 0)

    info = {
        "symbol": symbol,
        "clean_code": clean_code,
        "display_name": ob.get("display_name") or get_stock_chinese_name(symbol) or symbol,
        "market_badge": market_badge,
        "current_price": current_price,
        "previous_close": prev,
        "change": change,
        "change_percent": change_pct,
        "currency": "TWD",
        "volume": total_lots * 1000,
        "high": round(high_p, 2) if (high_p and high_p > 0) else current_price,
        "low": round(low_p, 2) if (low_p and low_p > 0) else current_price,
        "open": round(open_p, 2) if (open_p and open_p > 0) else current_price,
        "date": ob.get("quote_date") or "",
    }
    _symbol_cache.set(clean_code, symbol)
    _symbol_cache.set(symbol, symbol)
    _info_cache.set(symbol, info)
    return info


def get_cached_kline(
    raw_symbol: str, period: str = DEFAULT_KLINE_PERIOD
) -> Optional[List[Dict[str, Any]]]:
    """僅讀取記憶體快取中的歷史日 K 線，命中直接回傳、未命中不發起網路請求。"""
    norm = normalize_symbol(raw_symbol)
    if not norm:
        return None
    if period not in VALID_KLINE_PERIODS:
        period = DEFAULT_KLINE_PERIOD

    hit_sym, cached_sym = _symbol_cache.get(norm)
    candidates = (
        [cached_sym]
        if (hit_sym and cached_sym)
        else (
            [norm]
            if norm.endswith(".TW") or norm.endswith(".TWO")
            else [f"{norm}.TW", f"{norm}.TWO"]
        )
    )
    for sym in candidates:
        hit, cached_kline = _kline_cache.get((sym, period))
        if hit:
            return cached_kline
    return None


def get_historical_kline(
    raw_symbol: str, period: str = DEFAULT_KLINE_PERIOD
) -> Optional[List[Dict[str, Any]]]:
    """
    取得過去歷史日 K 線資料，格式化為 TradingView Lightweight Charts 規格：
    [{ "time": "2024-01-01", "open": 100.0, "high": 105.0, "low": 98.0, "close": 103.0, "volume": 12345 }]
    """
    norm = normalize_symbol(raw_symbol)
    if not norm:
        return None
    if period not in VALID_KLINE_PERIODS:
        period = DEFAULT_KLINE_PERIOD

    cached = get_cached_kline(norm, period=period)
    if cached is not None:
        return cached

    hit_sym, cached_sym = _symbol_cache.get(norm)
    candidates = (
        [cached_sym]
        if (hit_sym and cached_sym)
        else (
            [norm]
            if norm.endswith(".TW") or norm.endswith(".TWO")
            else [f"{norm}.TW", f"{norm}.TWO"]
        )
    )

    for sym in candidates:
        if not sym:
            continue
        try:
            ticker = yf.Ticker(sym)
            hist = ticker.history(period=period, interval="1d")
            hist = _patch_and_clean_history(hist, ticker)
            if hist.empty:
                continue

            _symbol_cache.set(norm, sym)
            _symbol_cache.set(sym, sym)

            hist = hist.reset_index()
            dt_col = "Date" if "Date" in hist.columns else hist.columns[0]

            bars_by_date: Dict[str, Dict[str, Any]] = {}
            for _, row in hist.iterrows():
                dt = row[dt_col]
                if hasattr(dt, "strftime"):
                    time_str = dt.strftime("%Y-%m-%d")
                else:
                    time_str = str(dt)[:10]

                bars_by_date[time_str] = {
                    "time": time_str,
                    "open": round(float(row["Open"]), 2),
                    "high": round(float(row["High"]), 2),
                    "low": round(float(row["Low"]), 2),
                    "close": round(float(row["Close"]), 2),
                    "volume": max(0, int(row.get("Volume", 0))),
                }

            kline_data = sorted(bars_by_date.values(), key=lambda x: x["time"])
            _kline_cache.set((sym, period), kline_data)
            return kline_data
        except Exception as e:
            print(f"Error fetching kline for {sym}: {e}")
            continue
    return None


def _parse_orderbook_levels(
    prices_str: Any, vols_str: Any, unit_multiplier: int
) -> List[Dict[str, Any]]:
    """解析證交所最佳五檔價量字串（例如 '2140.0000_2145.0000_' 與 '25_237_'）。"""
    if not prices_str or not vols_str or str(prices_str).strip() == "-" or str(vols_str).strip() == "-":
        return []
    p_parts = [x for x in str(prices_str).split("_") if x != ""]
    v_parts = [x for x in str(vols_str).split("_") if x != ""]
    levels: List[Dict[str, Any]] = []
    for p_raw, v_raw in zip(p_parts, v_parts):
        p_val = _safe_float(p_raw)
        v_val = _safe_float(v_raw)
        if p_val is None or p_val <= 0 or v_val is None or v_val <= 0:
            continue
        raw_int = int(round(v_val))
        if raw_int <= 0:
            continue
        shares = raw_int * unit_multiplier
        entry: Dict[str, Any] = {
            "price": round(p_val, 2),
            "shares": shares,
            "lots": raw_int if unit_multiplier == 1000 else None,
        }
        levels.append(entry)
    return levels


def get_realtime_orderbook(
    raw_symbol: str, odd_lot: bool = False, force_refresh: bool = False
) -> Optional[Dict[str, Any]]:
    """
    向台灣證交所／櫃買中心官方基本市況報導 API 取得真實即時最佳五檔與撮合狀態：
    - 整股：https://mis.twse.com.tw/stock/api/getStockInfo.jsp (張 -> *1000 股)
    - 盤中零股：https://mis.twse.com.tw/stock/api/getOddInfo.jsp (股)
    嚴格使用真實市場數據，5 秒快取對齊證交所刷新週期。
    """
    norm = normalize_symbol(raw_symbol)
    if not norm:
        return None

    clean_code = re.sub(r"\.(TW|TWO)$", "", norm)
    cache_key = (clean_code, bool(odd_lot))
    if not force_refresh:
        hit, cached_ob = _orderbook_cache.get(cache_key)
        if hit:
            return cached_ob

    hit_sym, cached_sym = _symbol_cache.get(norm)
    sym_hint = cached_sym if (hit_sym and cached_sym) else norm

    code_lower = clean_code.lower()
    if sym_hint.endswith(".TW"):
        ex_ch = f"tse_{code_lower}.tw"
    elif sym_hint.endswith(".TWO"):
        ex_ch = f"otc_{code_lower}.tw"
    else:
        ex_ch = f"tse_{code_lower}.tw|otc_{code_lower}.tw"

    url = (
        "https://mis.twse.com.tw/stock/api/getOddInfo.jsp"
        if odd_lot
        else "https://mis.twse.com.tw/stock/api/getStockInfo.jsp"
    )

    try:
        resp = _twse_session.get(
            url, params={"ex_ch": ex_ch, "json": "1", "delay": "0"}, timeout=6
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        msg_array = payload.get("msgArray") or []

        target_item = None
        for item in msg_array:
            if isinstance(item, dict) and str(item.get("c") or "").strip():
                target_item = item
                break
        if not target_item:
            return None

        ex_raw = str(target_item.get("ex") or "tse").lower()
        code_upper = str(target_item.get("c")).strip().upper()
        resolved_symbol = f"{code_upper}.{'TWO' if ex_raw == 'otc' else 'TW'}"

        _symbol_cache.set(norm, resolved_symbol)
        _symbol_cache.set(clean_code, resolved_symbol)
        _symbol_cache.set(resolved_symbol, resolved_symbol)

        raw_name = str(target_item.get("n") or "").strip()
        if raw_name and not get_stock_chinese_name(resolved_symbol):
            _name_cache.set(resolved_symbol, raw_name)

        unit_mult = 1 if odd_lot else 1000
        bids = _parse_orderbook_levels(target_item.get("b"), target_item.get("g"), unit_mult)
        asks = _parse_orderbook_levels(target_item.get("a"), target_item.get("f"), unit_mult)

        trade_obj = target_item.get("trade") if isinstance(target_item.get("trade"), dict) else {}
        last_price = _safe_float(target_item.get("z"))
        if last_price is None:
            last_price = _safe_float(trade_obj.get("z"))

        last_vol = _safe_float(target_item.get("s"))
        if last_vol is None:
            last_vol = _safe_float(trade_obj.get("v"))

        raw_d = str(target_item.get("d") or "").strip()
        if len(raw_d) == 8 and raw_d.isdigit():
            formatted_date = f"{raw_d[:4]}-{raw_d[4:6]}-{raw_d[6:8]}"
        else:
            formatted_date = raw_d

        result = {
            "symbol": resolved_symbol,
            "clean_code": code_upper,
            "display_name": get_stock_chinese_name(resolved_symbol) or raw_name or resolved_symbol,
            "full_name": str(target_item.get("nf") or "").strip(),
            "exchange": "TPEx" if ex_raw == "otc" else "TWSE",
            "odd_lot": bool(odd_lot),
            "last_trade_price": round(last_price, 2) if last_price is not None else None,
            "last_trade_vol": int(round(last_vol)) if last_vol is not None else None,
            "last_trade_time": str(trade_obj.get("t") or target_item.get("t") or "").strip(),
            "prev_close": _safe_float(target_item.get("y")),
            "open": _safe_float(target_item.get("o")),
            "high": _safe_float(target_item.get("h")),
            "low": _safe_float(target_item.get("l")),
            "limit_up": _safe_float(target_item.get("u")),
            "limit_down": _safe_float(target_item.get("w")),
            "total_volume": int(round(_safe_float(target_item.get("v")) or 0)),
            "trial_price": _safe_float(target_item.get("pz")),
            "trial_volume": int(round(_safe_float(target_item.get("ps")))) if _safe_float(target_item.get("ps")) is not None else None,
            "status_flag": str(target_item.get("ip") or "0"),
            "quote_date": formatted_date,
            "quote_time": str(target_item.get("t") or "").strip(),
            "bids": bids,
            "asks": asks,
        }
        _orderbook_cache.set(cache_key, result)
        return result
    except Exception as e:
        print(f"Error fetching TWSE orderbook for {raw_symbol}: {e}")
        return None
