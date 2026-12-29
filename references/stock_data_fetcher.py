#!/usr/bin/env python3
"""
Stock Data Fetcher + Technical Indicator Calculator
Outputs structured JSON for downstream AI agents / analysis pipelines.
No AI/LLM calls -- pure data + math.

Adjustment standard: All data sources in the degradation chain use forward-adjusted (qfq) prices, see _SOURCE_ADJUSTMENT comments for details.
If any source fails, immediately throw error and switch to next source; never silently degrade to non-adjusted data.

Data source priority (graceful degradation):
  A-share: Tushare Pro (if TUSHARE_TOKEN set) > Tencent Finance (free, stdlib, qfq) > THS Official API(if HITHINK_FINANCE_API_KEY set) > efinance > THS > akshare > yfinance
  HK:      Tencent Finance (free, stdlib, qfq) > efinance > akshare > yfinance
  US:      Tencent Finance > yfinance

News search priority (via --news flag):
  A-share:   akshare East Moneyindividual stock news (free, no key) > Tavily > SerpAPI > skip (use WebSearch in Agent)
  HK/US: Tavily (if TAVILY_API_KEY set) > SerpAPI (if SERPAPI_KEY set) > skip (use WebSearch in Agent)

Usage:
    python3 stock_data_fetcher.py --stocks "600519,TSLA,HK00700" [--days 120] [--news]

Environment variables (optional, for enhanced data):
    TUSHARE_TOKEN    - Tushare Pro token (free signup at tushare.pro)
    HITHINK_FINANCE_API_KEY - THS official finance data API key (issued via THS account at fuyao.aicubes.cn; provides A-share forward-adjusted quotes/valuation/financials/ticker search; official recommended variable name, shared by REST/MCP/CLI/Python; compatible aliases FUYAO_API_KEY / THS_API_KEY)
    TAVILY_API_KEY   - Tavily API key (1000 free calls/month)
    SERPAPI_KEY       - SerpAPI key (100 free calls/month)
"""

from __future__ import annotations

import os
import sys
import json
import time
import argparse
import warnings
from datetime import datetime, timedelta

warnings.filterwarnings("ignore")

# Data source availability detection
_AVAILABLE_SOURCES = {}

def _check_source(name):
    """Lazy-check if a data source library is importable AND usable.

    Some installs (e.g. broken efinance) import at top level but lack the
    subpackage we actually call (efinance.stock), so verify the subpackage
    too instead of failing later at fetch time.
    """
    if name not in _AVAILABLE_SOURCES:
        if name == "ths":
            # THS uses only stdlib (urllib/json/re) — no pip package needed
            _AVAILABLE_SOURCES[name] = True
            return True
        try:
            mod = __import__(name)
            if name == "efinance":
                import importlib
                importlib.import_module("efinance.stock")
                if getattr(mod, "stock", None) is None:
                    raise ImportError("efinance.stock subpackage unavailable")
            _AVAILABLE_SOURCES[name] = True
        except Exception as e:
            _AVAILABLE_SOURCES[name] = False
            _log(f"Data source '{name}' unusable: {type(e).__name__}: {e}")
    return _AVAILABLE_SOURCES[name]

def _log(msg):
    """Log to stderr so it doesn't pollute JSON stdout."""
    print(f"[INFO] {msg}", file=sys.stderr)


# ============================================================
# Market normalization constants
# ============================================================

MARKET_CURRENCY = {
    "cn_a": "CNY",
    "cn_hk": "HKD",
    "us": "USD",
}

# Trading-rule objects per market (N-03: market-specific execution constraints).
# Describes lot size, T+1 settlement, limit-up/down regime, and trading-calendar
# reference so reports can state market rules explicitly instead of silently.
_MARKET_RULES = {
    "cn_a": {
        "exchange": "SSE/SZE/BSE",
        "currency": "CNY",
        "t_plus_1": True,
        "limit_up_pct": 10.0,       # main board; STAR/ChiNext/BSE use 20%/30% (see tradability)
        "limit_down_pct": 10.0,
        "lot_size": 100,            # A-share trades in 100-share board lots
        "has_limit_up_down": True,
        "trading_calendar_ref": "SSE",
        "execution_notes": (
            "T+1 settlement; sealed limit-up cannot be bought intraday; "
            "limit-down may block stop-loss fills; large float unlocks can "
            "create overnight gap risk."
        ),
    },
    "cn_hk": {
        "exchange": "HKEX",
        "currency": "HKD",
        "t_plus_1": False,
        "limit_up_pct": None,       # no daily limit for most HK stocks (±10% for some)
        "limit_down_pct": None,
        "lot_size": 100,            # typical HK lot size (varies by stock)
        "has_limit_up_down": False,
        "trading_calendar_ref": "HKEX",
        "execution_notes": (
            "No T+1; no hard daily limit for most stocks; USD/HKD linked "
            "exchange-rate environment; mainland exposure for some names."
        ),
    },
    "us": {
        "exchange": "NYSE/NASDAQ/AMEX",
        "currency": "USD",
        "t_plus_1": False,
        "limit_up_pct": None,
        "limit_down_pct": None,
        "lot_size": 1,
        "has_limit_up_down": False,
        "trading_calendar_ref": "US market calendar (NYSE/AMEX)",
        "execution_notes": (
            "No T+1; no daily limit-up/down; after-hours trading may cause "
            "price gaps; quarterly reporting (GAAP / non-GAAP)."
        ),
    },
}


def market_currency(market: str) -> str:
    """Return the ISO currency code for a market ('cn_a'/'cn_hk'/'us')."""
    return MARKET_CURRENCY.get(market, "USD")


def market_rules(market: str) -> dict:
    """Return a copy of the market trading-rule object for *market*."""
    return dict(_MARKET_RULES.get(market, _MARKET_RULES["us"]))


# ============================================================
# SECTION 1: Stock Code Parser
# ============================================================

def classify_stock(code: str) -> tuple:
    """
    Returns (market, normalized_code, display_code)
    - market: 'cn_a', 'cn_hk', 'us', or 'unknown'
    - normalized_code: bare code used by data-source APIs (e.g. '00700', '600519', 'AAPL')
    - display_code: canonical display form (e.g. 'HK00700', '600519', 'AAPL')

    Accepted input formats:
    - A-share: 600519, 600519.SH, SH600519
    - HK: HK00700, 0700.HK, 00700.HK
    - US: AAPL, TSLA
    - Chinese company name (resolved via THS/akshare at fetch time)
    """
    code = code.strip()
    upper = code.upper()

    # HK with .HK suffix: 0700.HK -> ('cn_hk', '00700', '0700.HK')
    if upper.endswith(".HK") and upper[:-3].isdigit():
        hk_num = upper[:-3].zfill(5)
        return ("cn_hk", hk_num, upper)

    # HK with HK prefix: HK00700 -> ('cn_hk', '00700', 'HK00700')
    if upper.startswith("HK") and upper[2:].isdigit():
        return ("cn_hk", upper[2:].zfill(5), upper)

    # A-share: 600519 -> ('cn_a', '600519', '600519')
    if upper.isdigit() and len(upper) == 6:
        return ("cn_a", upper, upper)

    # US: TSLA -> ('us', 'TSLA', 'TSLA')
    # Only accepts ASCII letters; Chinese names (e.g., "Kweichow Moutai") isalpha is also True，must be excluded,
    # Hand over to THS official ticker search (requires HITHINK_FINANCE_API_KEY) to parse; explicitly reject when no Key.
    if upper.isalpha() and upper.isascii() and 1 <= len(upper) <= 5:
        return ("us", upper, upper)

    # A-share with suffix: 600519.SH -> strip
    if "." in upper:
        base, suffix = upper.rsplit(".", 1)
        if suffix in ("SH", "SZ", "SS") and base.isdigit():
            return ("cn_a", base, base)

    # A-share with prefix: SH600519 -> strip
    if upper[:2] in ("SH", "SZ") and upper[2:].isdigit():
        return ("cn_a", upper[2:], upper[2:])

    return ("unknown", code, code)


def to_yfinance_code(code: str, market: str) -> str:
    """Convert to Yahoo Finance ticker format."""
    if market == "cn_hk":
        num = code.lstrip("0") or "0"
        return f"{num.zfill(4)}.HK"
    if market == "us":
        return code
    # A-share
    if code.startswith(("600", "601", "603", "688")):
        return f"{code}.SS"
    if code.startswith(("51", "52", "56", "58")):
        return f"{code}.SS"
    return f"{code}.SZ"


# ============================================================
# SECTION 2: Data Fetchers (with graceful degradation)
# ============================================================

def _df_to_ohlcv(df, days):
    """Convert a normalized DataFrame to OHLCV list."""
    import pandas as pd
    for c in ["open", "close", "high", "low", "volume", "amount", "pct_chg"]:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.sort_values("date").tail(days).reset_index(drop=True)
    ohlcv = []
    for _, row in df.iterrows():
        ohlcv.append({
            "date": str(row.get("date", "")),
            "open": _safe_float(row.get("open")),
            "high": _safe_float(row.get("high")),
            "low": _safe_float(row.get("low")),
            "close": _safe_float(row.get("close")),
            "volume": _safe_float(row.get("volume")),
            "amount": _safe_float(row.get("amount")),
            "pct_chg": _safe_float(row.get("pct_chg")),
        })
    return ohlcv


# --- Tushare Pro (Priority 0, needs TUSHARE_TOKEN) ---

def _fetch_tushare_a(code: str, days: int):
    """Fetch A-share via Tushare Pro (qfq forward-adjusted). Returns (ohlcv, source) or raises.

    Adjustment unified: must use pro_bar(adj='qfq'). pro.daily() produces non-adjusted data, on ex-dividend dates
    will produce false price jumps, contaminating MA/MACD/RSI/drawdown. When pro_bar fails, immediately throw error, let degradation chain
    switch to next forward-adjusted source, never silently degrade to non-adjusted.
    """
    token = os.environ.get("TUSHARE_TOKEN")
    if not token:
        raise EnvironmentError("TUSHARE_TOKEN not set")
    import tushare as ts
    pro = ts.pro_api(token)
    ts_code = f"{code}.SH" if code.startswith(("600", "601", "603", "688")) else f"{code}.SZ"
    end_date = datetime.now().strftime("%Y%m%d")
    start_date = (datetime.now() - timedelta(days=days * 2)).strftime("%Y%m%d")
    df = ts.pro_bar(ts_code=ts_code, api=pro, adj="qfq",
                    start_date=start_date, end_date=end_date)
    if df is None or df.empty:
        raise ValueError(f"Tushare returned no data for {code}")
    col_map = {
        "trade_date": "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "vol": "volume",
        "amount": "amount", "pct_chg": "pct_chg",
    }
    df = df.rename(columns=col_map)
    df["date"] = df["date"].apply(lambda x: f"{x[:4]}-{x[4:6]}-{x[6:]}" if len(str(x)) == 8 else x)
    _log(f"[{code}] Using Tushare Pro (qfq forward-adjusted)")
    return _df_to_ohlcv(df, days), "tushare"


# --- efinance (Priority 1, free) ---

def _fetch_efinance_a(code: str, days: int):
    """Fetch A-share via efinance (EastMoney). Returns (ohlcv, source) or raises."""
    import efinance as ef
    df = ef.stock.get_quote_history(code, fqt=1)  # fqt=1: forward-adjusted (explicitly specified to prevent default value changes)
    if df is None or df.empty:
        raise ValueError(f"efinance returned no data for {code}")
    col_map = {
        "date": "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "volume": "volume",
        "turnover": "amount", "change percent": "pct_chg",
    }
    df = df.rename(columns=col_map)
    _log(f"[{code}] Using efinance (qfq forward-adjusted)")
    return _df_to_ohlcv(df, days), "efinance"


def _fetch_efinance_hk(code: str, days: int):
    """Fetch HK stock via efinance."""
    import efinance as ef
    df = ef.stock.get_quote_history(code, stock_type="hk", fqt=1)  # fqt=1: forward-adjusted
    if df is None or df.empty:
        raise ValueError(f"efinance returned no data for HK{code}")
    col_map = {
        "date": "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "volume": "volume",
        "turnover": "amount", "change percent": "pct_chg",
    }
    df = df.rename(columns=col_map)
    _log(f"[HK{code}] Using efinance (qfq forward-adjusted)")
    return _df_to_ohlcv(df, days), "efinance"


# --- THS/10jqka (Priority 2, free, zero-dependency via stdlib) ---
#
# Public JSONP endpoints of d.10jqka.com.cn (THSquotes). The hs_ prefix only
# covers A-shares; HK/US return 502 from this endpoint family, so THS is
# wired into the A-share chain only.

def _ths_http_get(url: str, timeout: int = 12, retries: int = 1) -> str:
    """GET a THS JSONP endpoint with browser-like headers.

    retries: number of extra attempts on failure. K-line paths pass
    retries=0 (fail fast — the graceful degradation chain catches errors);
    the low-volume realtime path may retry once.
    """
    import urllib.request
    last_err = None
    for _attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 "
                              "Safari/537.36",
                "Referer": "http://q.10jqka.com.cn/",
                "Accept": "*/*",
            })
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:
            last_err = e
    raise last_err


def _ths_parse_jsonp(body: str) -> dict:
    """Strip the JSONP wrapper `func({...})` and return the inner dict."""
    import json
    import re
    m = re.match(r"^[^(]+\((.*)\)\s*;?\s*$", body, re.S)
    if not m:
        raise ValueError("THS returned unexpected (non-JSONP) response")
    return json.loads(m.group(1))


def _ths_parse_kline_rows(data_str: str) -> list:
    """Parse a THS kline payload into normalized OHLCV bars.

    Row format (CSV, semicolon separated):
      YYYYMMDD,open,high,low,close,volume,amount,pct_chg,...
    volume unit = lots (1 lot = 100 shares), amount unit = CNY.
    """
    bars = []
    for row in (data_str or "").split(";"):
        f = row.split(",")
        if len(f) < 7:
            continue
        try:
            date = f[0].strip()
            if len(date) != 8 or not date.isdigit():
                continue
            open_ = float(f[1]); high = float(f[2])
            low = float(f[3]); close = float(f[4])
            if min(open_, high, low, close) <= 0:
                continue
            bars.append({
                "date": f"{date[:4]}-{date[4:6]}-{date[6:]}",
                "open": _safe_float(open_),
                "high": _safe_float(high),
                "low": _safe_float(low),
                "close": _safe_float(close),
                "volume": _safe_float(f[5]),
                "amount": _safe_float(f[6]),
                "pct_chg": None,
            })
        except (ValueError, IndexError):
            continue
    return bars


def _fetch_ths_a(code: str, days: int) -> tuple:
    """Fetch A-share daily K-line from THS (10jqka).

    - last.js returns the ~140 most recent trading days in one request.
    - For longer ranges we merge year files (YYYY.js) backwards from the
      current year, each returning that whole year's daily bars. Year files
      occasionally 502; we skip-and-warn instead of failing hard.
    Returns (ohlcv, source). No API key and no third-party dependency.
    """
    base = f"http://d.10jqka.com.cn/v6/line/hs_{code}/01/"
    bars = []
    try:
        body = _ths_http_get(f"{base}last.js", retries=0)
        bars = _ths_parse_kline_rows(_ths_parse_jsonp(body).get("data", ""))
    except Exception as e:
        _log(f"[{code}] THS last.js failed: {e}")

    if len(bars) < days:
        year = datetime.now().year
        have_dates = {b["date"] for b in bars}
        fetched = 0
        while len(bars) < days and fetched < 6:  # cap ~6 years (~1500 bars)
            body = None
            try:
                body = _ths_http_get(f"{base}{year}.js", retries=0)
                ybars = _ths_parse_kline_rows(_ths_parse_jsonp(body).get("data", ""))
            except Exception as e:
                _log(f"[{code}] THS {year}.js unavailable: {e}")
            if body is not None:
                for b in ybars:
                    if b["date"] not in have_dates:
                        bars.append(b)
                        have_dates.add(b["date"])
            fetched += 1
            year -= 1

    if not bars:
        raise ValueError(f"THS returned no data for {code}")

    bars.sort(key=lambda b: b["date"])
    for i in range(1, len(bars)):
        prev, curr = bars[i - 1]["close"], bars[i]["close"]
        if prev and curr and prev > 0:
            bars[i]["pct_chg"] = round((curr - prev) / prev * 100, 2)

    _log(f"[{code}] Using THS (free, stdlib-only, {len(bars)} bars)")
    return bars[-days:], "ths"


def _fetch_realtime_ths(code: str) -> dict:
    """Fetch A-share realtime snapshot from THS today.js + last.js.

    today.js field IDs are undocumented, so we read price/volume/amount with
    best-effort guards and recompute change_pct against the last completed
    daily close from last.js — the math stays self-consistent even if some
    vendor field lands on a surprising value. When today.js is unavailable
    (after hours, endpoint flakiness, ...) we fall back to the latest daily
    bar from last.js so the caller still gets a usable snapshot.
    """
    base = f"http://d.10jqka.com.cn/v6/line/hs_{code}/01/"
    rt = {}
    price = None
    date_today = ""
    try:
        node = _ths_parse_jsonp(_ths_http_get(f"{base}today.js", timeout=10))
        node = node.get(f"hs_{code}") or node
        price = _safe_float(node.get("11"))
        if price:
            date_today = str(node.get("1") or "").replace("-", "")
            rt = {
                "name": node.get("name", code),
                "price": price,
                "high": _safe_float(node.get("8")),
                "low": _safe_float(node.get("9")),
                "volume": _safe_float(node.get("13")),
                "amount": _safe_float(node.get("19")),
            }
    except Exception as e:
        _log(f"[{code}] THS today.js failed: {e}")

    try:
        last = _ths_parse_jsonp(_ths_http_get(f"{base}last.js", timeout=10, retries=0))
        bars = _ths_parse_kline_rows(last.get("data", ""))
        if not bars:
            raise ValueError("empty kline rows")
        prev_close = None
        for b in reversed(bars):
            if not date_today or b["date"].replace("-", "") < date_today:
                prev_close = b["close"]
                break
        if not rt:
            # today.js unavailable / no live price — use latest daily bar
            rt = {
                "name": last.get("name") or code,
                "price": bars[-1]["close"],
                "high": bars[-1]["high"],
                "low": bars[-1]["low"],
                "volume": bars[-1]["volume"],
                "amount": bars[-1]["amount"],
            }
            price = bars[-1]["close"]
            prev_close = bars[-2]["close"] if len(bars) > 1 else None
        if prev_close is None and len(bars) > 1:
            prev_close = bars[-2]["close"]
        if prev_close and prev_close > 0 and price:
            rt["change_pct"] = round((price - prev_close) / prev_close * 100, 2)
    except Exception as e:
        _log(f"[{code}] THS last.js (realtime) failed: {e}")
    return rt


# --- THS Official API (fuyao.aicubes.cn, requires HITHINK_FINANCE_API_KEY, compatible with FUYAO_API_KEY / THS_API_KEY) ---
#
# Official structured finance data REST API: snake_case fields, includes change percent, supports forward/backward adjustment,
# also has valuation (PE/PB/PS/PCF), financial indicators, ticker search and other enhanced data. Only covers A-shares.
# When API Key is not configured, all functions are skipped directly, not affecting the zero-config degradation chain.

def _ths_api_key() -> str:
    """THS Official API Key.

    Official recommended variable name HITHINK_FINANCE_API_KEY (shared by REST/MCP/CLI/Python four endpoints);
    FUYAO_API_KEY / THS_API_KEY kept as compatible aliases.
    """
    return (
        os.environ.get("HITHINK_FINANCE_API_KEY")
        or os.environ.get("FUYAO_API_KEY")
        or os.environ.get("THS_API_KEY")
        or ""
    )


def _fuyao_get(path: str, params: dict = None) -> dict:
    """GET THS Official API, carries X-api-key authentication, returns ApiResponse envelope.

    Transient HTTP 429/5xx are retried with short backoff (respects Retry-After when
    present, capped at 6s); network-level blips (URLError/timeout) get one extra
    attempt. Persistent failures raise on the final attempt.
    """
    import json as _json
    import urllib.error
    import urllib.parse
    import urllib.request
    key = _ths_api_key()
    if not key:
        raise EnvironmentError("HITHINK_FINANCE_API_KEY not set (aliases FUYAO_API_KEY / THS_API_KEY also checked)")
    url = "https://fuyao.aicubes.cn" + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    req = urllib.request.Request(url, headers={
        "X-api-key": key,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    })
    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                return _json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            # HTTPError subclasses URLError/OSError — must be handled first.
            if e.code in (429, 502, 503, 504) and attempt < max_attempts:
                wait = 1.5 * attempt
                ra = e.headers.get("Retry-After") if getattr(e, "headers", None) else None
                if ra:
                    try:
                        wait = max(wait, min(float(ra), 6.0))
                    except (TypeError, ValueError):
                        pass
                _log(f"THS API {path} HTTP {e.code} (attempt {attempt}/{max_attempts}), retrying in {wait:.1f}s")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            # Network blips (timeout/DNS reset): a single quick extra attempt, then give up.
            if attempt < 2:
                _log(f"THS API {path} network error (attempt {attempt}/2): {e}; retrying in 1.5s")
                time.sleep(1.5)
                continue
            raise
    raise RuntimeError(f"THS API {path}: retries exhausted")


def _fuyao_thscode(code: str) -> str:
    """A-share pure code -> complete thscode (600519 -> 600519.SH, 920xxx -> 920xxx.BJ)."""
    if code.startswith(("600", "601", "603", "605", "688", "689", "51", "52", "56", "58")):
        return f"{code}.SH"
    if code.startswith(("43", "83", "87", "88", "92")):
        return f"{code}.BJ"
    return f"{code}.SZ"


def _fetch_fuyao_a(code: str, days: int) -> tuple:
    """A-share historical K-line via THS Official API (forward-adjusted, fields have official semantics).

    Returns (ohlcv, source). Window span calculated by script based on days, official limit 10 years.
    """
    end_ms = int(datetime.now().timestamp() * 1000)
    start_ms = int((datetime.now() - timedelta(days=days * 2)).timestamp() * 1000)
    resp = _fuyao_get("/api/a-share/prices/historical", {
        "thscode": _fuyao_thscode(code),
        "interval": "1d",
        "start": start_ms,
        "end": end_ms,
        "adjust": "forward",
    })
    if resp.get("code") != 0:
        raise ValueError(f"THS Official API: {resp.get('message')}")
    items = (resp.get("data") or {}).get("item") or []
    bars = []
    for it in items:
        try:
            d = datetime.fromtimestamp(int(it["date_ms"]) / 1000)
        except (KeyError, TypeError, ValueError):
            continue
        bars.append({
            "date": d.strftime("%Y-%m-%d"),
            "open": _safe_float(it.get("open_price")),
            "high": _safe_float(it.get("high_price")),
            "low": _safe_float(it.get("low_price")),
            "close": _safe_float(it.get("close_price")),
            "volume": _safe_float(it.get("volume")),
            "amount": _safe_float(it.get("turnover")),
            "pct_chg": None,
        })
    if not bars:
        raise ValueError(f"THS Official API returned no data for {code}")
    bars.sort(key=lambda b: b["date"])
    for i in range(1, len(bars)):
        prev, curr = bars[i - 1]["close"], bars[i]["close"]
        if prev and curr and prev > 0:
            bars[i]["pct_chg"] = round((curr - prev) / prev * 100, 2)
    _log(f"[{code}] Using THS Official API (forward-adjusted, {len(bars)} bars)")
    return bars[-days:], "ths_api"


def _fetch_realtime_fuyao(code: str) -> dict:
    """A-share real-time quotes + valuation via THS Official API (snapshot includes official change percent).

    Quote snapshot does not include Chinese name and valuation, so call valuation snapshot again to supplement name / PE / PB / PS / PCF.
    """
    resp = _fuyao_get("/api/a-share/prices/snapshot", {"thscodes": _fuyao_thscode(code)})
    if resp.get("code") != 0:
        raise ValueError(f"THS Official API snapshot: {resp.get('message')}")
    items = (resp.get("data") or {}).get("item") or []
    if not items:
        return {}
    it = items[0]
    rt = {
        "name": code,
        "price": _safe_float(it.get("last_price")),
        "change_pct": _safe_float(it.get("price_change_ratio_pct")),
        "open": _safe_float(it.get("open_price")),
        "high": _safe_float(it.get("high_price")),
        "low": _safe_float(it.get("low_price")),
        "pre_close": _safe_float(it.get("prev_price")),
        "volume": _safe_float(it.get("volume")),
        "amount": _safe_float(it.get("turnover")),
    }
    try:
        vresp = _fuyao_get("/api/a-share/valuations/snapshot", {"thscodes": _fuyao_thscode(code)})
        vit = ((vresp.get("data") or {}).get("item") or [{}])[0]
        if vit:
            rt["name"] = vit.get("name") or rt["name"]
            rt["pe_ratio"] = _safe_float(vit.get("pe_ttm"))
            rt["pe_ttm"] = rt["pe_ratio"]  # backward-compat alias (template uses pe_ratio)
            rt["pb_ratio"] = _safe_float(vit.get("pb_mrq"))
            rt["ps_ttm"] = _safe_float(vit.get("ps_ttm"))
            rt["pcf_ttm"] = _safe_float(vit.get("pcf_ttm"))
    except Exception:
        pass
    return rt


def _qq_a_symbol(code: str) -> str:
    """A-share pure code -> Tencent realtime quote symbol (600519 -> sh600519, 920xxx -> bj920xxx).

    Reuses `_fuyao_thscode` so exchange classification stays in one place.
    """
    return f"{_fuyao_thscode(code).rsplit('.', 1)[-1].lower()}{code}"


def _valuation_tencent(market: str, code: str) -> dict:
    """P/E (+ P/B for A-share) from the single-code Tencent quote (qt.gtimg.cn).

    Cheapest fallback: one small stdlib-only request, no key, domestic
    connection. A-share quotes carry both dynamic P/E and P/B; HK/US quotes
    only populate dynamic P/E, so their P/B comes back None.
    """
    if market == "cn_a":
        symbol = _qq_a_symbol(code)
    elif market == "cn_hk":
        symbol = f"hk{code}"
    else:
        symbol = f"us{code}"
    rt = _fetch_realtime_qt(symbol)
    return {"pe_ratio": rt.get("pe_ratio"), "pb_ratio": rt.get("pb_ratio")}


def _valuation_akshare(market: str, code: str) -> dict:
    """P/E + P/B from akshare full-market spot (EastMoney, can be rate-limited)."""
    import akshare as ak
    if market == "cn_a":
        spot = ak.stock_zh_a_spot_em()
        row = spot[spot["code"] == code]
        if row.empty:
            return {}
        r = row.iloc[0]
        return {"pe_ratio": _safe_float(r.get("P/E ratio - dynamic")),
                "pb_ratio": _safe_float(r.get("P/B ratio"))}
    spot = ak.stock_hk_spot_em()
    row = spot[spot["code"] == str(code)]
    if row.empty:
        return {}
    r = row.iloc[0]
    return {"pe_ratio": _safe_float(r.get("P/E ratio")),
            "pb_ratio": _safe_float(r.get("P/B ratio"))}


def _valuation_efinance(market: str, code: str) -> dict:
    """P/E + P/B from efinance base info (A-share only; EastMoney push2)."""
    if market != "cn_a":
        return {}
    import efinance as ef
    s = ef.stock.get_base_info(code)
    if s is None:
        return {}
    return {"pe_ratio": _safe_float(s.get("市盈率(动)")),
            "pb_ratio": _safe_float(s.get("市净率"))}


def _valuation_yfinance(market: str, code: str) -> dict:
    """P/E + P/B from yfinance `.info` (works when EastMoney endpoints are blocked)."""
    import yfinance as yf
    info = yf.Ticker(to_yfinance_code(code, market)).info
    if not info:
        return {}
    return {"pe_ratio": _safe_float(info.get("trailingPE")),
            "pb_ratio": _safe_float(info.get("priceToBook"))}


# Fallback order per market: cheapest / most reliable source first. EastMoney
# endpoints (akshare spot, efinance push2) are blocked or heavily rate-limited
# on some networks, so the single-code Tencent quote leads for A-share.
_VALUATION_CHAIN = {
    "cn_a": ("tencent", "akshare", "efinance", "yfinance"),
    "cn_hk": ("yfinance", "tencent", "akshare"),
    "us": ("yfinance", "tencent"),
}


def _fetch_valuation_spot(market: str, code: str) -> dict:
    """Fetch P/E and P/B from fallback sources for a quote missing valuation fields.

    O-1: when the primary valuation source fails (e.g. THS Official API
    valuation endpoint returned HTTP 429 while its price snapshot succeeded)
    or the price came from a source that ships no pe/pb, P/E and P/B must
    still reach the dashboard. Sources are tried in `_VALUATION_CHAIN` order
    for the market; the first one returning at least one non-null value wins.

    Returns {"pe_ratio": float|None, "pb_ratio": float|None, "source": str}
    or {} (never raises).
    """
    fetch = {"tencent": _valuation_tencent, "akshare": _valuation_akshare,
             "efinance": _valuation_efinance, "yfinance": _valuation_yfinance}
    for name in _VALUATION_CHAIN.get(market, ()):
        try:
            val = fetch[name](market, code)
        except Exception as e:
            _log(f"[{market}:{code}] {name} valuation enrichment failed: "
                 f"{type(e).__name__}: {str(e)[:120]}")
            continue
        if val and (val.get("pe_ratio") is not None or val.get("pb_ratio") is not None):
            val["source"] = name
            return val
    return {}


def _enrich_valuation(rt: dict, market: str, code: str) -> dict:
    """Fill missing pe_ratio / pb_ratio in *rt* from a free fallback source.

    Called when a realtime quote has a price but lacks valuation fields
    (e.g. THS Official API valuation 429, or a source that doesn't ship
    pe/pb). Non-fatal: a failure here simply leaves the fields missing
    rather than propagating an error. When something is actually filled,
    `valuation_source` records which fallback served it.
    """
    if not rt or not rt.get("price"):
        return rt
    if rt.get("pe_ratio") is None and rt.get("pe_ttm") is not None:
        rt["pe_ratio"] = rt["pe_ttm"]  # legacy alias -> template field (P/E Ratio)
    needs_pe = rt.get("pe_ratio") is None
    needs_pb = rt.get("pb_ratio") is None
    if not needs_pe and not needs_pb:
        return rt
    val = _fetch_valuation_spot(market, code)
    if not val:
        return rt
    filled = False
    if needs_pe and val.get("pe_ratio") is not None:
        rt["pe_ratio"] = val["pe_ratio"]
        rt["pe_ttm"] = val["pe_ratio"]  # backward-compat alias
        filled = True
    if needs_pb and val.get("pb_ratio") is not None:
        rt["pb_ratio"] = val["pb_ratio"]
        filled = True
    if filled and val.get("source"):
        rt["valuation_source"] = val["source"]
    return rt


def _search_fuyao(query: str) -> list:
    """THS official ticker search: parse standard tickers by thscode / ticker / Chinese name.

    Returns [{"thscode", "ticker", "name", "market", ...}]; parse failure returns null list.
    """
    resp = _fuyao_get("/api/meta/tickers/search", {"q": query})
    if resp.get("code") != 0:
        return []
    return (resp.get("data") or {}).get("item") or []


# --- akshare (Priority 3, free) ---

def _fetch_akshare_a(code: str, days: int):
    """Fetch A-share via akshare (qfq forward-adjusted). Failure immediately throws error to degradation chain, never degrades to non-adjusted."""
    import akshare as ak
    end_date = datetime.now().strftime("%Y%m%d")
    start_date = (datetime.now() - timedelta(days=days * 2)).strftime("%Y%m%d")
    df = ak.stock_zh_a_hist(symbol=code, period="daily",
                            start_date=start_date, end_date=end_date, adjust="qfq")
    if df is None or df.empty:
        raise ValueError(f"akshare returned no data for {code}")
    col_map = {
        "date": "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "volume": "volume",
        "turnover": "amount", "change percent": "pct_chg",
    }
    df = df.rename(columns=col_map)
    _log(f"[{code}] Using akshare (qfq forward-adjusted)")
    return _df_to_ohlcv(df, days), "akshare"




def _fetch_akshare_hk(code: str, days: int):
    """Fetch HK stock via akshare (qfq forward-adjusted). Failure immediately throws error to degradation chain, never degrades to non-adjusted."""
    import akshare as ak
    end_date = datetime.now().strftime("%Y%m%d")
    start_date = (datetime.now() - timedelta(days=days * 2)).strftime("%Y%m%d")
    df = ak.stock_hk_hist(symbol=code, period="daily",
                          start_date=start_date, end_date=end_date, adjust="qfq")
    if df is None or df.empty:
        raise ValueError(f"akshare returned no data for HK{code}")
    col_map = {
        "date": "date", "open": "open", "close": "close",
        "high": "high", "low": "low", "volume": "volume",
        "turnover": "amount", "change percent": "pct_chg",
    }
    df = df.rename(columns=col_map)
    _log(f"[HK{code}] Using akshare (qfq forward-adjusted)")
    return _df_to_ohlcv(df, days), "akshare"


# --- yfinance (Priority 4, free, fallback for all markets) ---

def _fetch_yfinance(code: str, market: str, days: int):
    """Fetch any stock via yfinance (universal fallback)."""
    import yfinance as yf
    yf_code = to_yfinance_code(code, market)
    ticker = yf.Ticker(yf_code)
    # auto_adjust=True: forward-adjusted caliber, unified with A-share qfq chain (old version yfinance defaults to False, must be explicit)
    hist = ticker.history(period=f"{days}d", auto_adjust=True)
    if hist is None or hist.empty:
        raise ValueError(f"yfinance returned no data for {yf_code}")
    ohlcv = []
    for idx, row in hist.iterrows():
        date_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
        ohlcv.append({
            "date": date_str,
            "open": _safe_float(row.get("Open")),
            "high": _safe_float(row.get("High")),
            "low": _safe_float(row.get("Low")),
            "close": _safe_float(row.get("Close")),
            "volume": _safe_float(row.get("Volume")),
            "amount": None, "pct_chg": None,
        })
    for i in range(1, len(ohlcv)):
        prev = ohlcv[i - 1]["close"]
        curr = ohlcv[i]["close"]
        # Both closes must be valid (not None) to compute pct_chg;
        # yfinance may return NaN rows (e.g. halted/no-volume days)
        # which _safe_float() converts to None.
        if prev is not None and curr is not None and prev > 0:
            ohlcv[i]["pct_chg"] = round((curr - prev) / prev * 100, 2)
    _log(f"[{code}] Using yfinance (free, fallback)")
    return ohlcv, "yfinance"


# --- Tencent Finance (free, zero-dependency via stdlib, stable domestic connection) ---
#
# Covers HK/US K-line (fqkline) and real-time quotes (qt.gtimg.cn). Under domestic network, East Money
# (efinance/akshare) connections are often reset, Yahoo (yfinance) correctly blocks mainland IPs with persistent 429,
# Tencent interface is a stable fallback that can be directly connected domestically. K-line row format is
# [date, open, close, high, low, volume, ...] (note OCLH order, not OHLC);
# Real-time quotes are GBK encoded, `~`-delimited field strings. No authentication, no official quota statement, please control frequency.

_QQ_US_SYMBOL_CACHE = {}


def _qq_http_get(url: str, timeout: int = 12) -> bytes:
    """GET a Tencent quote endpoint with browser-like headers (stdlib only)."""
    import urllib.request
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 "
                      "Safari/537.36",
        "Referer": "https://gu.qq.com/",
        "Accept": "*/*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _qq_kline(symbol: str, days: int) -> list:
    """Fetch daily qfq OHLCV rows for a Tencent symbol (hk00700 / usTSLA.OQ)."""
    url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
           f"?param={symbol},day,,,{days},qfq")
    payload = json.loads(_qq_http_get(url).decode("utf-8", errors="replace"))
    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise ValueError(f"tencent kline bad response for {symbol}")
    node = (payload.get("data") or {}).get(symbol) or {}
    rows = node.get("qfqday") or node.get("day") or []
    if not rows:
        raise ValueError(f"tencent kline returned no rows for {symbol}")
    ohlcv = []
    for row in rows:
        # row[6:] may be a dividend-info dict on HK qfq rows — ignore it.
        try:
            ohlcv.append({
                "date": str(row[0]),
                "open": _safe_float(row[1]),
                "close": _safe_float(row[2]),
                "high": _safe_float(row[3]),
                "low": _safe_float(row[4]),
                "volume": _safe_float(row[5]),
                "amount": None, "pct_chg": None,
            })
        except (IndexError, TypeError, ValueError):
            continue
    return [r for r in ohlcv if r["close"] is not None]


def _qq_add_pct_chg(ohlcv: list) -> list:
    """Compute daily pct_chg from consecutive closes (Tencent rows lack it)."""
    for i in range(1, len(ohlcv)):
        prev, curr = ohlcv[i - 1]["close"], ohlcv[i]["close"]
        if prev is not None and curr is not None and prev > 0:
            ohlcv[i]["pct_chg"] = round((curr - prev) / prev * 100, 2)
    return ohlcv


def _qq_us_symbol(code: str) -> str:
    """Resolve the US exchange suffix for Tencent symbols: .OQ(NASDAQ)/.N(NYSE)."""
    if code in _QQ_US_SYMBOL_CACHE:
        return _QQ_US_SYMBOL_CACHE[code]
    last_err = None
    for suffix in ("OQ", "N"):
        symbol = f"us{code}.{suffix}"
        try:
            if _qq_kline(symbol, 5):
                _QQ_US_SYMBOL_CACHE[code] = symbol
                return symbol
        except Exception as e:
            last_err = e
    raise last_err or ValueError(f"tencent: cannot resolve US symbol for {code}")


def _fetch_qq_a(code: str, days: int):
    """Fetch A-share daily K-line via Tencent fqkline (qfq, stdlib only).

    Verified against the THS official series (2026-09-16, 002032 / 600011):
    identical trading dates; historical closes differ by at most 0.03% (one
    cent of rounding — both are forward-adjusted calibers). Volume comes back
    in lots (手), so it is x100-converted to shares to match the THS/akshare/
    efinance rows; all consumers use ratios (vol_ratio / OBV), which are
    unit-invariant either way. `amount` stays None (Tencent fqkline does not
    provide turnover; nothing downstream consumes bar-level amount).
    """
    symbol = _qq_a_symbol(code)
    ohlcv = _qq_kline(symbol, days + 10)[-days:]
    if not ohlcv:
        raise ValueError(f"tencent returned no data for {symbol}")
    for bar in ohlcv:
        if bar.get("volume") is not None:
            bar["volume"] = round(bar["volume"] * 100, 4)  # lots -> shares
    _log(f"[{code}] Using tencent/qq (free, qfq)")
    return _qq_add_pct_chg(ohlcv), "tencent"


def _fetch_qq_hk(code: str, days: int):
    """Fetch HK stock via Tencent fqkline."""
    ohlcv = _qq_kline(f"hk{code}", days + 10)[-days:]
    if not ohlcv:
        raise ValueError(f"tencent returned no data for HK{code}")
    _log(f"[HK{code}] Using tencent/qq (free)")
    return _qq_add_pct_chg(ohlcv), "tencent"


def _fetch_qq_us(code: str, days: int):
    """Fetch US stock via Tencent fqkline."""
    symbol = _qq_us_symbol(code)
    ohlcv = _qq_kline(symbol, days + 10)[-days:]
    if not ohlcv:
        raise ValueError(f"tencent returned no data for {symbol}")
    _log(f"[{code}] Using tencent/qq (free, symbol={symbol})")
    return _qq_add_pct_chg(ohlcv), "tencent"


def _clean_qq_name(name: str) -> str:
    """Normalize a Tencent quote name.

    gtimg pads CJK names to a fixed display width with spaces ("苏 泊 尔" for
    苏泊尔), which would leak into the dashboard and into name-based logic.
    Spaces only appear as padding for CJK names, so strip them there and leave
    Latin names (where spaces are meaningful) untouched.
    """
    if name and _has_cjk(name):
        return "".join(name.split())
    return name


def _parse_qt_quote(body: str) -> dict:
    """Parse a qt.gtimg.cn realtime quote line (GBK, `~`-separated fields).

    Field layout (classic gtimg): 1=name 3=current price 4=previous close 5=today open 6=volume (lots)
    31=change amount 32=change% 33=high 34=low 37=turnover (10k) 38=turnover rate 39=P/E ratio
    44=circulating market cap (100M) 45=total market cap (100M) 46=P/B ratio — HK/US some fields may be null.
    Market cap fields ×1e8 converted to original currency absolute value, consistent with efinance/yfinance caliber.
    """
    import re
    m = re.search(r'="([^"]*)"', body)
    if not m:
        return {}
    f = m.group(1).split("~")

    def g(i):
        return f[i] if i < len(f) else ""

    price = _safe_float(g(3))
    if not price:
        return {}

    def raw(i):
        v = _safe_float(g(i))
        return v * 1e8 if v is not None else None

    return {
        "name": _clean_qq_name(g(1)),
        "price": price,
        "pre_close": _safe_float(g(4)),
        "open": _safe_float(g(5)),
        "volume": _safe_float(g(6)),
        "change_amount": _safe_float(g(31)),
        "change_pct": _safe_float(g(32)),
        "high": _safe_float(g(33)),
        "low": _safe_float(g(34)),
        "amount": _safe_float(g(37)),
        "turnover_rate": _safe_float(g(38)),
        "pe_ratio": _safe_float(g(39)),
        "circ_mv": raw(44),
        "total_mv": raw(45),
        "pb_ratio": _safe_float(g(46)),
        "realtime_source": "tencent",
    }


def _fetch_realtime_qt(symbol: str) -> dict:
    """Fetch one realtime quote from qt.gtimg.cn (GBK-encoded)."""
    body = _qq_http_get(f"https://qt.gtimg.cn/q={symbol}").decode("gbk", errors="replace")
    return _parse_qt_quote(body)


# --- Realtime quote fetchers ---

def _fetch_realtime_a(code: str) -> dict:
    """Fetch A-share realtime quote with fallback."""
    # Priority 1: Tencent single quote (free, stdlib-only, ~0.2s; carries name/price/
    # change%/turnover/P-E/P-B/market cap, i.e. every field downstream consumes)
    try:
        rt = _fetch_realtime_qt(_qq_a_symbol(code))
        if rt.get("price"):
            return _enrich_valuation(rt, "cn_a", code)
    except Exception:
        pass
    # Priority 2: THS Official API (official fields + valuation; needs key, may 429)
    if _ths_api_key():
        try:
            rt = _fetch_realtime_fuyao(code)
            if rt.get("price"):
                return _enrich_valuation(rt, "cn_a", code)
        except Exception:
            pass
    # Priority 3: akshare spot (EastMoney full-market snapshot)
    if _check_source("akshare"):
        try:
            import akshare as ak
            spot_df = ak.stock_zh_a_spot_em()
            row = spot_df[spot_df["code"] == code]
            if not row.empty:
                r = row.iloc[0]
                rt = {
                    "name": str(r.get("name", code)),
                    "price": _safe_float(r.get("latest price")),
                    "change_pct": _safe_float(r.get("change percent")),
                    "change_amount": _safe_float(r.get("change amount")),
                    "volume": _safe_float(r.get("volume")),
                    "amount": _safe_float(r.get("turnover")),
                    "amplitude": _safe_float(r.get("amplitude")),
                    "turnover_rate": _safe_float(r.get("turnover rate")),
                    "pe_ratio": _safe_float(r.get("P/E ratio - dynamic")),
                    "pb_ratio": _safe_float(r.get("P/B ratio")),
                    "total_mv": _safe_float(r.get("total market cap")),
                    "circ_mv": _safe_float(r.get("circulating market cap")),
                    "high": _safe_float(r.get("high")),
                    "low": _safe_float(r.get("low")),
                    "open": _safe_float(r.get("today open")),
                    "pre_close": _safe_float(r.get("previous close")),
                    "volume_ratio": _safe_float(r.get("volume ratio")),
                }
                return _enrich_valuation(rt, "cn_a", code)
        except Exception:
            pass
    # Priority 4: efinance
    if _check_source("efinance"):
        try:
            import efinance as ef
            qt = ef.stock.get_realtime_quotes([code])
            if qt is not None and not qt.empty:
                r = qt.iloc[0]
                rt = {
                    "name": str(r.get("stock name", code)),
                    "price": _safe_float(r.get("latest price")),
                    "change_pct": _safe_float(r.get("change percent")),
                }
                return _enrich_valuation(rt, "cn_a", code)
        except Exception:
            pass
    # Priority 5: THS free endpoint (stdlib-only; works when EastMoney endpoints are blocked)
    try:
        rt = _fetch_realtime_ths(code)
        if rt.get("price"):
            return _enrich_valuation(rt, "cn_a", code)
    except Exception:
        pass
    # Priority 6: yfinance (works even when akshare/efinance endpoints are blocked)
    if _check_source("yfinance"):
        try:
            import yfinance as yf
            info = yf.Ticker(to_yfinance_code(code, "cn_a")).info
            if info:
                rt = {
                    "name": info.get("shortName") or info.get("longName") or code,
                    "price": _safe_float(info.get("currentPrice") or info.get("regularMarketPrice")),
                    "change_pct": _safe_float(info.get("regularMarketChangePercent")),
                    "pe_ratio": _safe_float(info.get("trailingPE")),
                    "pb_ratio": _safe_float(info.get("priceToBook")),
                    "total_mv": _safe_float(info.get("marketCap")),
                    "high": _safe_float(info.get("dayHigh")),
                    "low": _safe_float(info.get("dayLow")),
                    "open": _safe_float(info.get("regularMarketOpen")),
                    "pre_close": _safe_float(info.get("regularMarketPreviousClose")),
                    "week_52_high": _safe_float(info.get("fiftyTwoWeekHigh")),
                    "week_52_low": _safe_float(info.get("fiftyTwoWeekLow")),
                }
                return _enrich_valuation(rt, "cn_a", code)
        except Exception:
            pass
    return {}


def _fetch_realtime_hk(code: str) -> dict:
    """Fetch HK realtime quote.

    Degradation chain mirrors the promoted K-line chain: tencent → efinance → akshare → yfinance.
    Tencent single quote leads (stdlib-only, ~0.2s, name/price/change%/P-E; P/B filled by the
    valuation fallback chain), so the ~35s EastMoney connection timeouts observed on
    rate-limited networks are no longer on the common path. Each source failure writes log
    (no longer silently pass and return null dict).
    """
    # Priority 1: Tencent single quote (free, stdlib-only, stable domestic connection)
    try:
        rt = _fetch_realtime_qt(f"hk{code}")
        if rt.get("price"):
            return _enrich_valuation(rt, "cn_hk", code)
    except Exception as e:
        _log(f"[HK{code}] tencent real-time snapshot failed: {e}")

    # Priority 2: efinance (single-code snapshot, rich fields)
    if _check_source("efinance"):
        try:
            import efinance as ef
            qt = ef.stock.get_latest_quote(code)
            if qt is not None and not qt.empty:
                r = qt.iloc[0]
                rt = {
                    "name": str(r.get("name", f"HK{code}")),
                    "price": _safe_float(r.get("latest price")),
                    "change_pct": _safe_float(r.get("change percent")),
                    "change_amount": _safe_float(r.get("change amount")),
                    "volume": _safe_float(r.get("volume")),
                    "amount": _safe_float(r.get("turnover")),
                    "turnover_rate": _safe_float(r.get("turnover rate")),
                    "volume_ratio": _safe_float(r.get("volume ratio")),
                    "pe_ratio": _safe_float(r.get("dynamic P/E ratio")),
                    "total_mv": _safe_float(r.get("total market cap")),
                    "circ_mv": _safe_float(r.get("circulating market cap")),
                    "high": _safe_float(r.get("high")),
                    "low": _safe_float(r.get("low")),
                    "open": _safe_float(r.get("today open")),
                    "pre_close": _safe_float(r.get("yesterdayclose")),
                    "realtime_source": "efinance",
                }
                if rt["price"]:
                    return _enrich_valuation(rt, "cn_hk", code)
        except Exception as e:
            _log(f"[HK{code}] efinance real-time snapshot failed: {e}")

    # Priority 2: akshare East Money HK full market snapshot (only source with HK P/B)
    if _check_source("akshare"):
        try:
            import akshare as ak
            spot_df = ak.stock_hk_spot_em()
            matched = spot_df[spot_df["code"] == code]
            if not matched.empty:
                r = matched.iloc[0]
                rt = {
                    "name": str(r.get("name", f"HK{code}")),
                    "price": _safe_float(r.get("latest price")),
                    "change_pct": _safe_float(r.get("change percent")),
                    "volume": _safe_float(r.get("volume")),
                    "pe_ratio": _safe_float(r.get("P/E ratio")),
                    "pb_ratio": _safe_float(r.get("P/B ratio")),
                    "total_mv": _safe_float(r.get("total market cap")),
                    "realtime_source": "akshare",
                }
                return _enrich_valuation(rt, "cn_hk", code)
        except Exception as e:
            _log(f"[HK{code}] akshare real-time snapshot failed: {e}")

    # Priority 4: yfinance (works when EastMoney endpoints are blocked)
    if _check_source("yfinance"):
        try:
            import yfinance as yf
            info = yf.Ticker(to_yfinance_code(code, "cn_hk")).info
            if info:
                return {
                    "name": info.get("shortName") or info.get("longName") or f"HK{code}",
                    "price": _safe_float(info.get("currentPrice") or info.get("regularMarketPrice")),
                    "change_pct": _safe_float(info.get("regularMarketChangePercent")),
                    "volume": _safe_float(info.get("regularMarketVolume")),
                    "pe_ratio": _safe_float(info.get("trailingPE")),
                    "pb_ratio": _safe_float(info.get("priceToBook")),
                    "total_mv": _safe_float(info.get("marketCap")),
                    "high": _safe_float(info.get("dayHigh")),
                    "low": _safe_float(info.get("dayLow")),
                    "open": _safe_float(info.get("regularMarketOpen")),
                    "pre_close": _safe_float(info.get("regularMarketPreviousClose")),
                    "week_52_high": _safe_float(info.get("fiftyTwoWeekHigh")),
                    "week_52_low": _safe_float(info.get("fiftyTwoWeekLow")),
                    "realtime_source": "yfinance",
                }
        except Exception as e:
            _log(f"[HK{code}] yfinance real-time snapshotfailure: {e}")
    return {}


def _fetch_realtime_us(code: str) -> dict:
    """Fetch US realtime quote: yfinance (fields richer) → tencent (stable domestic connection)."""
    try:
        import yfinance as yf
        info = yf.Ticker(code).info
        if info and (info.get("currentPrice") or info.get("regularMarketPrice")):
            return {
                "name": info.get("shortName") or info.get("longName") or code,
                "price": _safe_float(info.get("currentPrice") or info.get("regularMarketPrice")),
                "change_pct": _safe_float(info.get("regularMarketChangePercent")),
                "volume": _safe_float(info.get("regularMarketVolume")),
                "pe_ratio": _safe_float(info.get("trailingPE")),
                "pb_ratio": _safe_float(info.get("priceToBook")),
                "total_mv": _safe_float(info.get("marketCap")),
                "high": _safe_float(info.get("dayHigh")),
                "low": _safe_float(info.get("dayLow")),
                "open": _safe_float(info.get("regularMarketOpen")),
                "pre_close": _safe_float(info.get("regularMarketPreviousClose")),
                "week_52_high": _safe_float(info.get("fiftyTwoWeekHigh")),
                "week_52_low": _safe_float(info.get("fiftyTwoWeekLow")),
                "avg_volume": _safe_float(info.get("averageVolume")),
                "dividend_yield": _safe_float(info.get("dividendYield")),
                "sector": info.get("sector", ""),
                "industry": info.get("industry", ""),
                "realtime_source": "yfinance",
            }
    except Exception as e:
        _log(f"[{code}] yfinance real-time snapshotfailure: {e}")
    # Tencent fallback (free, stdlib-only, stable domestic connection)
    # Note: Real-time quote symbols do not have exchange suffix (usTSLA), adding .OQ/.N will cause ticker not found;
    # K-line interface is the opposite, must have suffix (see _qq_us_symbol).
    try:
        rt = _fetch_realtime_qt(f"us{code}")
        if rt.get("price"):
            return _enrich_valuation(rt, "us", code)
    except Exception as e:
        _log(f"[{code}] tencent real-time snapshot failed: {e}")
    return {}


# --- Priority router ---

# Adjustment caliber audit (2026-09 empirical verification): All sources in degradation chain use forward-adjusted (qfq),
# if any source fails, immediately throw error and switch to next source, never silently degrade to non-adjusted.
# - tushare:   pro_bar(adj='qfq')          (pro.daily() is non-adjusted, deprecated)
# - ths_api:   Official API adjust=forward forward-adjusted
# - efinance:  get_quote_history(fqt=1) forward-adjusted
# - ths:       d.10jqka.com.cn /01/ 段即forward-adjusted（verified point-by-point against Tencent qfq）
# - akshare:   stock_zh_a_hist / stock_hk_hist adjust='qfq'
# - tencent:   fqkline param=...,qfq
# - yfinance:  history(auto_adjust=True)
_SOURCE_ADJUSTMENT = "qfq (forward-adjusted)"


def fetch_cn_a(code: str, days: int) -> dict:
    """Fetch A-share: Tushare Pro (if token set) > Tencent (stdlib, stable) > THS Official API > efinance > THS > akshare > yfinance."""
    ohlcv = None
    source = "unknown"
    errors = []

    # Priority 0: Tushare Pro (explicitly token-configured, so it outranks the free chain)
    if os.environ.get("TUSHARE_TOKEN") and _check_source("tushare"):
        try:
            ohlcv, source = _fetch_tushare_a(code, days)
        except Exception as e:
            errors.append(f"tushare: {e}")

    # Priority 1: Tencent fqkline (free, stdlib-only, qfq caliber verified against THS;
    # ~0.2s vs several seconds for the key-gated THS API and no rate limiting)
    if ohlcv is None:
        try:
            ohlcv, source = _fetch_qq_a(code, days)
        except Exception as e:
            errors.append(f"tencent: {e}")

    # Priority 2: THS Official API (requires HITHINK_FINANCE_API_KEY, forward-adjusted + structured fields)
    if ohlcv is None and _ths_api_key():
        try:
            ohlcv, source = _fetch_fuyao_a(code, days)
        except Exception as e:
            errors.append(f"ths_api: {e}")

    # Priority 3: efinance
    if ohlcv is None and _check_source("efinance"):
        try:
            ohlcv, source = _fetch_efinance_a(code, days)
        except Exception as e:
            errors.append(f"efinance: {e}")

    # Priority 4: THS (free, no pip dependency)
    if ohlcv is None:
        try:
            ohlcv, source = _fetch_ths_a(code, days)
        except Exception as e:
            errors.append(f"ths: {e}")

    # Priority 5: akshare
    if ohlcv is None and _check_source("akshare"):
        try:
            ohlcv, source = _fetch_akshare_a(code, days)
        except Exception as e:
            errors.append(f"akshare: {e}")

    # Priority 6: yfinance (universal fallback)
    if ohlcv is None and _check_source("yfinance"):
        try:
            ohlcv, source = _fetch_yfinance(code, "cn_a", days)
        except Exception as e:
            errors.append(f"yfinance: {e}")

    if ohlcv is None:
        raise ValueError(f"All data sources failed for A-share {code}: {'; '.join(errors)}")

    realtime = _fetch_realtime_a(code)
    name = realtime.get("name", code)
    return {"ohlcv": ohlcv, "realtime": realtime, "name": name, "source": source,
            "currency": market_currency("cn_a"), "market_rules": market_rules("cn_a"),
            "adjustment": _SOURCE_ADJUSTMENT, "errors": errors}


def fetch_hk(code: str, days: int) -> dict:
    """Fetch HK stock: Tencent (stdlib, stable) > efinance > akshare > yfinance."""
    ohlcv = None
    source = "unknown"
    errors = []

    # Priority 1: Tencent fqkline (free, stdlib-only, qfq; no dependency on the
    # frequently unreachable EastMoney push2his host)
    try:
        ohlcv, source = _fetch_qq_hk(code, days)
    except Exception as e:
        errors.append(f"tencent: {e}")

    # Priority 2: efinance (single-code snapshot, richer fields)
    if ohlcv is None and _check_source("efinance"):
        try:
            ohlcv, source = _fetch_efinance_hk(code, days)
        except Exception as e:
            errors.append(f"efinance: {e}")

    # Priority 3: akshare
    if ohlcv is None and _check_source("akshare"):
        try:
            ohlcv, source = _fetch_akshare_hk(code, days)
        except Exception as e:
            errors.append(f"akshare: {e}")

    # Priority 4: yfinance (universal fallback)
    if ohlcv is None and _check_source("yfinance"):
        try:
            ohlcv, source = _fetch_yfinance(code, "cn_hk", days)
        except Exception as e:
            errors.append(f"yfinance: {e}")

    if ohlcv is None:
        raise ValueError(f"All data sources failed for HK{code}: {'; '.join(errors)}")

    realtime = _fetch_realtime_hk(code)
    if not realtime.get("price") and ohlcv:
        # All real-time sources failed -> use last daily bar as fallback, ensuring dashboard still has current price/change percent (same as fetch_us)
        last = ohlcv[-1]
        realtime = {
            **realtime,
            "name": realtime.get("name") or f"HK{code}",
            "price": last["close"],
            "change_pct": last.get("pct_chg"),
            "realtime_source": "last_daily_bar",
        }
        errors.append("realtime: all quote sources failed, using last daily bar")
    name = realtime.get("name") or f"HK{code}"
    return {"ohlcv": ohlcv, "realtime": realtime, "name": name, "source": source,
            "currency": market_currency("cn_hk"), "market_rules": market_rules("cn_hk"),
            "adjustment": _SOURCE_ADJUSTMENT, "errors": errors}


def fetch_us(code: str, days: int) -> dict:
    """Fetch US stock: tencent (stable domestic connection) -> yfinance (fallback)."""
    ohlcv = None
    source = "unknown"
    errors = []

    # Priority 1: Tencent (free, stdlib-only, stable domestic connection)
    try:
        ohlcv, source = _fetch_qq_us(code, days)
    except Exception as e:
        errors.append(f"tencent: {e}")

    # Priority 2: yfinance (universal fallback)
    if ohlcv is None and _check_source("yfinance"):
        try:
            ohlcv, source = _fetch_yfinance(code, "us", days)
        except Exception as e:
            errors.append(f"yfinance: {e}")

    if ohlcv is None:
        raise ValueError(f"All data sources failed for US {code}: {'; '.join(errors)}")

    realtime = _fetch_realtime_us(code)
    if not realtime.get("price") and ohlcv:
        last = ohlcv[-1]
        realtime = {
            **realtime,
            "name": realtime.get("name") or code,
            "price": last["close"],
            "change_pct": last.get("pct_chg"),
            "realtime_source": "last_daily_bar",
        }
        errors.append("realtime: all quote sources failed, using last daily bar")
    name = realtime.get("name", code)
    return {"ohlcv": ohlcv, "realtime": realtime, "name": name, "source": source,
            "currency": market_currency("us"), "market_rules": market_rules("us"),
            "errors": errors}


# ============================================================
# SECTION 2.5: News Search (optional, with graceful degradation)
# ============================================================

def _clean_news_field(v) -> str:
    """Normalize a news field: None/NaN/'nan'/'None' -> '', strip whitespace."""
    s = str(v).strip() if v is not None else ""
    return "" if s.lower() in ("none", "nan") else s


def _fetch_news_akshare(code: str, max_results: int = 5) -> list:
    """A-share individual stock news via akshare East Money (stock_news_em). Free, no API Key required.

    Returns list of {"title", "content", "url", "date", "source", "publisher"},
    Sorted by release time descending. Only supports A-share 6-digit codes.

    Robustness: current akshare returns Chinese column names (新闻标题/新闻内容/...),
    older builds / doc examples use English aliases — both are accepted via a per-row
    alias lookup. Rows whose title/content/url are all empty (blank placeholder
    payloads) are dropped, and [] is returned when nothing usable remains so the
    caller can retry / fall through to the next source.
    """
    import akshare as ak
    df = ak.stock_news_em(symbol=code)
    if df is None or df.empty:
        return []
    rows = []
    for _, r in df.iterrows():
        try:
            def _field(*aliases):
                for a in aliases:
                    v = _clean_news_field(r.get(a))
                    if v:
                        return v
                return ""

            title = _field("新闻标题", "news title", "title")
            content = _field("新闻内容", "newscontent", "content").replace("\n", " ")[:200]
            url = _field("新闻链接", "newslink", "url")
            if not (title or content or url):
                continue  # blank placeholder row from East Money
            rows.append({
                "title": title,
                "content": content,
                "url": url,
                "date": _field("发布时间", "releasetime", "datetime", "date"),
                "source": "akshare-em",
                "publisher": _field("文章来源", "article source", "source") or "East Money",
            })
        except Exception:
            continue
    rows.sort(key=lambda x: x["date"], reverse=True)
    return rows[:max_results]


def search_news(stock_name: str, code: str, max_results: int = 5, market: str = "cn_a") -> list:
    """
    Search news with priority:
      A-share: akshare East Moneyindividual stock news (free, no key) > Tavily > SerpAPI > empty
      HK/US: Tavily > SerpAPI > empty
    Returns list of {"title": ..., "content": ..., "url": ..., "date": ..., "source": ...}
    """
    # Priority 0: akshare East Money individual stock news (A-share exclusive, free, no key).
    # East Money occasionally returns a transient blank/garbage payload (observed: rows
    # with all-empty fields), so one short pause + retry before falling through to
    # Tavily/SerpAPI.
    if market == "cn_a" and _check_source("akshare"):
        last_err = None
        for attempt in (1, 2):
            try:
                results = _fetch_news_akshare(code, max_results)
            except Exception as e:
                last_err, results = e, []
            if results:
                _log(f"[{code}] News via akshare/East Money ({len(results)} results)")
                return results
            if attempt == 1:
                time.sleep(1.5)  # blank payloads are usually transient; brief pause then retry
        if last_err is not None:
            _log(f"[{code}] akshare news failed after retry: {last_err}")
        else:
            _log(f"[{code}] akshare news blank after retry, falling through to next source")

    # Priority 1: Tavily
    tavily_key = os.environ.get("TAVILY_API_KEY")
    if tavily_key:
        try:
            from tavily import TavilyClient
            client = TavilyClient(api_key=tavily_key)
            query = f"{stock_name} {code} stock news"
            resp = client.search(query=query, max_results=max_results, search_depth="basic")
            results = []
            for r in resp.get("results", [])[:max_results]:
                results.append({
                    "title": r.get("title", ""),
                    "content": r.get("content", "")[:200],
                    "url": r.get("url", ""),
                    "date": r.get("published_date") or r.get("publishedDate"),
                    "source": "tavily",
                })
            if results:
                _log(f"[{code}] News via Tavily ({len(results)} results)")
                return results
        except Exception as e:
            _log(f"[{code}] Tavily failed: {e}")

    # Priority 1: SerpAPI
    serpapi_key = os.environ.get("SERPAPI_KEY")
    if serpapi_key:
        try:
            from serpapi import GoogleSearch
            params = {
                "engine": "google_news",
                "q": f"{stock_name} {code} stock news OR earnings OR announcement",
                "api_key": serpapi_key,
                "num": max_results,
                "hl": "zh-CN",
                "gl": "CN",
            }
            search = GoogleSearch(params)
            data = search.get_dict()
            results = []
            for r in data.get("organic_results", [])[:max_results]:
                results.append({
                    "title": r.get("title", ""),
                    "content": r.get("snippet", "") or r.get("body", "")[:200],
                    "url": r.get("link", ""),
                    "date": r.get("date"),  # Google News: relative time string like "3 days ago"
                    "source": "serpapi",
                })
            if results:
                _log(f"[{code}] News via Google News via SerpAPI ({len(results)} results)")
                return results
        except Exception as e:
            _log(f"[{code}] SerpAPI failed: {e}")

    # No news source available - return empty, let Agent use WebSearch
    _log(f"[{code}] No news source available, skipping (Agent will use WebSearch)")
    return []


# --- News structuring: dates + time decay + deterministic sentiment ---

def _parse_news_date(raw):
    """Parse a news date string into ISO 'YYYY-MM-DD' (or None).

    Handles absolute formats, ISO with timezone, and relative strings from
    Google News/Tavily ("3 days ago", "x hours ago", "yesterday"...).
    """
    if not raw:
        return None
    raw = str(raw).strip()
    fmts = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
            "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y-%m-%d %H:%M", "%Y-%m-%d")
    for f in fmts:
        try:
            return datetime.strptime(raw, f).strftime("%Y-%m-%d")
        except ValueError:
            continue
    import re
    m = re.match(r"(\d{4}-\d{1,2}-\d{1,2})", raw)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            pass
    now = datetime.now()
    # relative English: "3 days ago", "2 hours ago", "5 months ago" ...
    m = re.search(r"(\d+)\s*(minutes?|hours?|days?|weeks?|months?)\s*ago", raw, re.I)
    if m:
        num, unit = int(m.group(1)), m.group(2).lower()
        delta = {"minute": timedelta(minutes=num), "hour": timedelta(hours=num),
                 "day": timedelta(days=num), "week": timedelta(weeks=num),
                 "month": timedelta(days=30 * num)}
        for k, v in delta.items():
            if unit.startswith(k):
                return (now - v).strftime("%Y-%m-%d")
        return None
    # relative Chinese: "3天前", "12小时前", "2个月前" ... + legacy English tokens
    m = re.search(r"(\d+)\s*(分钟|小时|天|日|周|个月|月|minute|hour|day|week|month)\s*(?:前|ago)?", raw)
    if m:
        num, unit = int(m.group(1)), m.group(2)
        delta = {"分钟": timedelta(minutes=num), "minute": timedelta(minutes=num),
                 "小时": timedelta(hours=num), "hour": timedelta(hours=num),
                 "天": timedelta(days=num), "日": timedelta(days=num), "day": timedelta(days=num),
                 "周": timedelta(weeks=num), "week": timedelta(weeks=num),
                 "个月": timedelta(days=30 * num), "月": timedelta(days=30 * num), "month": timedelta(days=30 * num)}
        return (now - delta[unit]).strftime("%Y-%m-%d")
    if "yesterday" in raw.lower() or "昨天" in raw or "昨日" in raw:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    if "today" in raw.lower() or "今天" in raw or "今日" in raw:
        return now.strftime("%Y-%m-%d")
    return None


_NEWS_POSITIVE = [
    "positive", "pre-profit increase", "net profit growth", "year-over-year growth", "beat expectations", "new high",
    "win bid", "selected", "signed", "major contract", "buyback", "increase holding", "dividend",
    "cash dividend", "upgrade", "approved", "cooperation", "capacity expansion", "price increase", "turn loss to profit", "profit",
    "利好", "预增", "净利增长", "净利润增长", "同比增长", "超预期", "创新高", "中标", "入选", "签约", "签署",
    "重大合同", "回购", "增持", "分红", "派息", "现金分红", "上调评级", "获批", "战略合作", "扩产", "提价", "涨价", "扭亏",
]
_NEWS_NEGATIVE = [
    "negative", "pre-loss", "first loss", "loss", "net profit decline", "year-over-year decline",
    "below expectations", "reduce holding", "plan to reduce", "liquidate", "unlock", "pledge", "freeze", "penalty",
    "fine", "case filed", "investigation", "warning letter", "regulatory letter", "violation", "illegal", "lawsuit", "arbitration",
    "goodwill impairment", "impairment provision", "delisting", "market maker", "downgrade", "terminate", "failure", "resignation",
    "departure", "under investigation", "inquiry",
    "利空", "预亏", "首亏", "亏损", "净利下滑", "净利润下滑", "同比下降", "低于预期", "减持", "拟减持", "清仓",
    "解禁", "质押", "冻结", "处罚", "罚款", "立案", "调查", "警示函", "监管函", "问询函", "违规", "违法",
    "诉讼", "仲裁", "商誉减值", "计提减值", "退市", "下调评级", "终止", "失败", "被查",
]
_MAJOR_RISK_KEYWORDS = [
    "case filed", "investigation", "delisting", "penalty", "violation", "illegal", "goodwill impairment", "pre-loss",
    "pledge", "freeze", "market maker", "inquiry",
    "立案", "调查", "退市", "处罚", "违规", "违法", "商誉减值", "预亏", "冻结", "警示函", "问询函", "被查",
]
_NEWS_EVENT_RULES = [
    ("regulatory", ["penalty", "fine", "case filed", "investigation", "warning letter", "regulatory letter", "violation",
                    "illegal", "inquiry", "lawsuit", "arbitration", "delisting",
                    "处罚", "罚款", "立案", "调查", "警示函", "监管函", "问询函", "违规", "违法", "诉讼", "仲裁", "退市"]),
    ("shareholder_selling", ["reduce holding", "liquidate", "unlock", "pledge",
                             "减持", "清仓", "解禁", "质押"]),
    ("buyback_holding", ["buyback", "increase holding", "回购", "增持"]),
    ("dividend", ["dividend", "ex-rights", "ex-dividend", "cash dividend",
                  "分红", "派息", "除权", "除息", "现金分红", "高送转"]),
    ("earnings", ["pre-profit increase", "pre-loss", "quarterly report", "annual report", "interim report", "performance", "net profit",
                  "turn loss to profit", "loss",
                  "预增", "预亏", "一季报", "三季报", "半年报", "中报", "年报", "业绩快报", "业绩预告", "净利润", "扭亏", "亏损"]),
    ("ma_restructuring", ["acquisition", "merger", "restructuring", "backdoor listing", "private placement", "fundraising",
                          "收购", "并购", "重组", "借壳", "定增", "募资"]),
    ("contracts_growth", ["win bid", "selected", "signed", "orders", "cooperation",
                          "capacity expansion", "price increase", "approved",
                          "中标", "入选", "签约", "签署", "订单", "合作", "扩产", "提价", "涨价", "获批"]),
]

_LIST_NEWS_TITLE_PATTERNS = (
    "一览", "名单", "盘点", "日报", "周报", "早报", "晚报", "龙虎榜",
    "融资客看好", "杠杆资金", "主力资金", "北向资金", "两融余额",
    "突破五日均线", "突破十日均线", "突破年线", "涨停复盘", "牛股",
    "top gainers", "top losers", "market roundup", "stocks to watch",
)


def _is_list_or_roundup_news(title: str, content: str) -> bool:
    """O-10: True if the article is a multi-stock market roundup / list mention."""
    import re
    t = str(title or "")
    c = str(content or "")
    tl = t.lower()
    if any(p in tl for p in _LIST_NEWS_TITLE_PATTERNS):
        return True
    if re.search(r"(?:增仓|加仓|减仓|净买入|净卖出|看好|突破|掘金|扎堆)\s*\d+\s*(?:股|只)", t):
        return True
    codes = set(re.findall(r"\b(?:00|30|60|68|92)\d{4}\b", f"{t} {c}"))
    return len(codes) >= 4


def analyze_news_sentiment(news_items: list) -> dict:
    """Deterministic news structuring (mutates items in place, returns summary).

    Per item adds: date (ISO), age_days, sentiment (positive/negative/neutral/
    mixed), event_type (list), major_risk (bool), is_list_news (bool), and
    scope ('company' | 'market_list').
    Summary aggregates a time-decayed sentiment score in [-1, 1] with a
    14-day half-life (undated items capped at weight 0.5, market-list roundup
    mentions downweighted by 0.25x so company-specific events dominate).
    """
    now = datetime.now()
    total_w = pos_w = neg_w = 0.0
    counts = {"positive": 0, "negative": 0, "neutral": 0, "mixed": 0}
    event_types = set()
    has_major_risk = False
    company_specific_count = 0
    list_news_count = 0

    for it in news_items:
        title = str(it.get("title", "") or "")
        content = str(it.get("content", "") or "")
        text = f"{title} {content}"
        is_list = _is_list_or_roundup_news(title, content)
        it["is_list_news"] = is_list
        it["scope"] = "market_list" if is_list else "company"
        if is_list:
            list_news_count += 1
        else:
            company_specific_count += 1

        iso = _parse_news_date(it.get("date"))
        if iso:
            it["date"] = iso
            age = (now - datetime.strptime(iso, "%Y-%m-%d")).total_seconds() / 86400
            it["age_days"] = round(max(age, 0.0), 1)
        else:
            it["age_days"] = None

        pos = sum(1 for k in _NEWS_POSITIVE if k in text)
        neg = sum(1 for k in _NEWS_NEGATIVE if k in text)
        if neg and not pos:
            s = "negative"
        elif pos and not neg:
            s = "positive"
        elif pos and neg:
            s = "mixed"
        else:
            s = "neutral"
        it["sentiment"] = s
        # Do not let incidental mentions in multi-stock list roundups trigger
        # company major_risk unless the risk keyword is in the headline itself.
        risk_text = title if is_list else text
        it["major_risk"] = any(k in risk_text for k in _MAJOR_RISK_KEYWORDS)
        evts = [name for name, kws in _NEWS_EVENT_RULES if any(k in text for k in kws)]
        if is_list and not evts:
            it["event_type"] = ["market_roundup"]
        else:
            it["event_type"] = evts or ["other"]
        event_types.update(evts)
        has_major_risk = has_major_risk or it["major_risk"]

        counts[s] = counts.get(s, 0) + 1
        w = 0.5 ** (it["age_days"] / 14.0) if it["age_days"] is not None else 0.5
        if is_list:
            w *= 0.25
        total_w += w
        if s == "positive":
            pos_w += w
        elif s == "negative":
            neg_w += w

    # Company-specific items first, then market-list items, ordered by recency.
    news_items.sort(key=lambda x: (
        1 if x.get("is_list_news") else 0,
        x.get("age_days") if x.get("age_days") is not None else 9999,
    ))

    sentiment_score = round((pos_w - neg_w) / total_w, 3) if total_w > 0 else 0.0
    if sentiment_score >= 0.15:
        label = "positive"
    elif sentiment_score <= -0.15:
        label = "negative"
    else:
        label = "neutral"
    return {
        "sentiment_score": sentiment_score,
        "sentiment_label": label,
        "counts": counts,
        "event_types": sorted(event_types),
        "has_major_risk": has_major_risk,
        "company_specific_count": company_specific_count,
        "list_news_count": list_news_count,
        "dated_items": sum(1 for it in news_items if it.get("age_days") is not None),
        "total_items": len(news_items),
        "stale": all(it.get("age_days") is None for it in news_items) and bool(news_items),
    }


# ============================================================
# SECTION 3: Technical Indicator Calculations
# ============================================================

def _safe_float(val) -> float:
    """Safely convert to float."""
    if val is None:
        return None
    try:
        import math
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, 4)
    except (ValueError, TypeError):
        return None


def calc_ema(data: list, period: int) -> list:
    """Calculate Exponential Moving Average."""
    if not data or len(data) < period:
        return [None] * len(data)
    result = [None] * (period - 1)
    multiplier = 2.0 / (period + 1)
    # First EMA = SMA of first 'period' values
    sma = sum(data[:period]) / period
    result.append(sma)
    for i in range(period, len(data)):
        ema = (data[i] - result[-1]) * multiplier + result[-1]
        result.append(ema)
    return result


def calc_ma(closes: list, periods: list) -> dict:
    """Calculate Simple Moving Averages."""
    result = {}
    for p in periods:
        key = f"MA{p}"
        if len(closes) >= p:
            ma_val = sum(closes[-p:]) / p
            result[key] = round(ma_val, 4)
        else:
            result[key] = None

    # MA alignment status
    ma5 = result.get("MA5")
    ma10 = result.get("MA10")
    ma20 = result.get("MA20")

    if all(v is not None for v in [ma5, ma10, ma20]):
        if ma5 > ma10 > ma20:
            result["alignment"] = "bullish"
            spread = (ma5 - ma20) / ma20 * 100 if ma20 > 0 else 0
            result["alignment_detail"] = "strong_bullish" if spread > 5 else "bullish"
        elif ma5 < ma10 < ma20:
            result["alignment"] = "bearish"
            spread = (ma20 - ma5) / ma20 * 100 if ma20 > 0 else 0
            result["alignment_detail"] = "strong_bearish" if spread > 5 else "bearish"
        elif ma5 > ma10 and ma10 <= ma20:
            result["alignment"] = "weak_bullish"
            result["alignment_detail"] = "weak_bullish"
        elif ma5 < ma10 and ma10 >= ma20:
            result["alignment"] = "weak_bearish"
            result["alignment_detail"] = "weak_bearish"
        else:
            result["alignment"] = "consolidation"
            result["alignment_detail"] = "consolidation"
    else:
        result["alignment"] = "insufficient_data"
        result["alignment_detail"] = "insufficient_data"

    return result


def calc_macd(closes: list, fast: int = 12, slow: int = 26, signal: int = 9) -> dict:
    """Calculate MACD: DIF, DEA, Histogram, and cross signals."""
    if len(closes) < slow + signal:
        return {"DIF": None, "DEA": None, "hist": None, "signal": "insufficient_data"}

    ema_fast = calc_ema(closes, fast)
    ema_slow = calc_ema(closes, slow)

    dif_list = []
    for i in range(len(closes)):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            dif_list.append(ema_fast[i] - ema_slow[i])
        else:
            dif_list.append(None)

    # DEA = EMA of DIF
    valid_dif = [d for d in dif_list if d is not None]
    if len(valid_dif) < signal:
        return {"DIF": None, "DEA": None, "hist": None, "signal": "insufficient_data"}

    dea_list = calc_ema(valid_dif, signal)

    # Current values
    curr_dif = valid_dif[-1] if valid_dif else None
    curr_dea = dea_list[-1] if dea_list else None
    prev_dif = valid_dif[-2] if len(valid_dif) >= 2 else None
    prev_dea = dea_list[-2] if len(dea_list) >= 2 else None

    hist = round((curr_dif - curr_dea) * 2, 4) if curr_dif is not None and curr_dea is not None else None

    # Cross signal detection
    macd_signal = "neutral"
    if all(v is not None for v in [curr_dif, curr_dea, prev_dif, prev_dea]):
        curr_diff = curr_dif - curr_dea
        prev_diff = prev_dif - prev_dea

        if prev_diff <= 0 and curr_diff > 0:
            macd_signal = "golden_cross_above_zero" if curr_dif > 0 else "golden_cross"
        elif prev_diff >= 0 and curr_diff < 0:
            macd_signal = "death_cross"
        elif curr_dif > 0 and curr_dea > 0:
            macd_signal = "bullish"
        elif curr_dif < 0 and curr_dea < 0:
            macd_signal = "bearish"

        # Zero axis cross
        if prev_dif is not None and curr_dif is not None:
            if prev_dif < 0 and curr_dif >= 0:
                macd_signal = "crossing_above_zero"
            elif prev_dif > 0 and curr_dif <= 0:
                macd_signal = "crossing_below_zero"

    return {
        "DIF": round(curr_dif, 4) if curr_dif is not None else None,
        "DEA": round(curr_dea, 4) if curr_dea is not None else None,
        "hist": hist,
        "signal": macd_signal,
    }


def calc_rsi(closes: list, periods: list) -> dict:
    """Calculate RSI using Wilder's method."""
    result = {}
    for period in periods:
        key = f"RSI{period}"
        if len(closes) < period + 1:
            result[key] = None
            continue

        deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [max(0, d) for d in deltas]
        losses = [max(0, -d) for d in deltas]

        # First average
        avg_gain = sum(gains[:period]) / period
        avg_loss = sum(losses[:period]) / period

        # Smoothed averages (Wilder's method)
        for i in range(period, len(deltas)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period

        if avg_loss == 0:
            rsi = 100.0
        else:
            rs = avg_gain / avg_loss
            rsi = 100 - (100 / (1 + rs))

        result[key] = round(rsi, 2)

    # RSI zone
    rsi12 = result.get("RSI12")
    if rsi12 is not None:
        if rsi12 >= 80:
            result["zone"] = "overbought"
        elif rsi12 >= 60:
            result["zone"] = "strong"
        elif rsi12 >= 40:
            result["zone"] = "neutral"
        elif rsi12 >= 20:
            result["zone"] = "weak"
        else:
            result["zone"] = "oversold"
    else:
        result["zone"] = "unknown"

    return result


def calc_pullback_context(closes: list, ma_data: dict) -> dict:
    """
    Classify where the stock sits in its medium-term structure, so that
    "low RSI / shrink pullback" is NOT blindly treated as oversold opportunity.

    Distinguishes:
    - uptrend_pullback:  pullback in uptrend (price above MA60, bullish alignment,
                         shallow decline from recent high) -> volume-contraction pullback/low RSI is credible
    - downtrend_decline: decline in downtrend (bearish alignment or price below MA60 and
                         continuously falling) -> low RSI indicates weak trend, not oversold opportunity
    - range_swing:       Range swing
    """
    if len(closes) < 25:
        return {"phase": "insufficient_data"}

    curr = closes[-1]
    window = closes[-120:] if len(closes) >= 120 else closes
    hi, lo = max(window), min(window)

    # Position within recent range: 0 = at low, 100 = at high
    range_pos_pct = round((curr - lo) / (hi - lo) * 100, 1) if hi > lo else 50.0

    # 20-day change (medium-term direction)
    base_20 = closes[-21] if len(closes) >= 21 else closes[0]
    chg_20d_pct = round((curr - base_20) / base_20 * 100, 2) if base_20 > 0 else None

    # Drawdown from the recent high (within the lookback window)
    off_high_pct = round((curr - hi) / hi * 100, 2) if hi > 0 else None

    # Distance from MA60 (medium-term trend anchor)
    ma60 = ma_data.get("MA60")
    dist_ma60_pct = round((curr - ma60) / ma60 * 100, 2) if (ma60 and ma60 > 0) else None

    alignment = ma_data.get("alignment", "consolidation")
    strong_bearish_set = {"bearish", "strong_bearish"}

    above_ma60 = dist_ma60_pct is not None and dist_ma60_pct > 0
    below_ma60 = dist_ma60_pct is not None and dist_ma60_pct < 0
    falling_20d = chg_20d_pct is not None and chg_20d_pct < -3
    shallow_pullback = off_high_pct is not None and -12 <= off_high_pct < 0

    # Downtrend dominates: clearly falling 20d, broken below MA60 while still
    # sinking, or strongly bearish MA alignment. Short MA5/MA10 crosses on a
    # 1-2 day dip are noise and must NOT alone flip the phase.
    if falling_20d or alignment in strong_bearish_set or (below_ma60 and chg_20d_pct is not None and chg_20d_pct < 0):
        phase = "downtrend_decline"
    elif above_ma60 and shallow_pullback and not falling_20d:
        phase = "uptrend_pullback"
    else:
        phase = "range_swing"

    return {
        "phase": phase,
        "range_pos_pct": range_pos_pct,
        "chg_20d_pct": chg_20d_pct,
        "off_high_pct": off_high_pct,
        "dist_ma60_pct": dist_ma60_pct,
    }


def calc_atr(bars: list, period: int = 14):
    """Wilder ATR from aligned OHLC bars. Returns None if insufficient data."""
    if len(bars) < period + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i].get("high"), bars[i].get("low"), bars[i - 1]["close"]
        if h is None or l is None or pc is None:
            continue
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < period:
        return None
    atr = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr


def calc_risk_levels(valid_bars: list, closes: list, ma_data: dict) -> dict:
    """Volatility-aware stop/target levels with R:R, so the AI cannot hallucinate prices.

    - stop: structural level (MA20/20-day low) prioritized, but use ATR to add buffer and limit within
      within [current price-3ATR, current price-1ATR] range; use current price-2ATR when no structural level
    - target: recent 60-day high (resistance level), and at least current price+3ATR
    - rr_ratio = (target-close)/(close-stop), <1.5 buy points are hard-blocked at signal layer
    """
    out = {"atr": None, "atr_pct": None, "ann_vol_pct": None,
           "stop_structural": None, "stop_suggested": None,
           "target_suggested": None, "rr_ratio": None}
    curr = closes[-1]
    if curr is None or curr <= 0:
        return out

    atr = calc_atr(valid_bars, 14)

    # Annualized volatility from last 20 daily returns
    ann_vol = None
    if len(closes) >= 22:
        rets = []
        for i in range(len(closes) - 20, len(closes)):
            p0, p1 = closes[i - 1], closes[i]
            if p0 and p1 and p0 > 0:
                rets.append(p1 / p0 - 1)
        if len(rets) >= 15:
            mean = sum(rets) / len(rets)
            var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
            ann_vol = round(var ** 0.5 * 250 ** 0.5 * 100, 2)

    out["atr"] = round(atr, 4) if atr else None
    out["atr_pct"] = round(atr / curr * 100, 2) if atr else None
    out["ann_vol_pct"] = ann_vol

    if not atr or atr <= 0:
        return out

    # Structural stop: nearest support below price among MA20 / 20-day low
    ma20 = ma_data.get("MA20")
    low20 = min((b["low"] for b in valid_bars[-20:] if b.get("low") is not None),
                default=None)
    below = [x for x in (ma20, low20) if x is not None and x < curr]
    if below:
        structural = max(below)  # nearest support below price
        out["stop_structural"] = round(structural, 4)
        stop = structural - 0.25 * atr            # quarter-ATR buffer below structure
        stop = max(min(stop, curr - atr), curr - 3 * atr)  # clamp to [1ATR, 3ATR]
    else:
        stop = curr - 2 * atr
    out["stop_suggested"] = round(stop, 4)

    # Target: 60-day high (resistance), at least curr + 3 ATR
    high60 = max((b["high"] for b in valid_bars[-60:] if b.get("high") is not None),
                 default=None)
    target = max(x for x in (high60, curr + 3 * atr) if x is not None)
    out["target_suggested"] = round(target, 4)

    if stop < curr:
        out["rr_ratio"] = round((target - curr) / (curr - stop), 2)
    return out


_BENCHMARKS = {
    "cn_a": ("sh000300", "CSI 300"),
    "cn_hk": ("hkHSI", "Hang Seng Index"),
    "us": ("SPY", "S&P 500(SPY)"),
}
_BENCH_CACHE = {}


def _benchmark_closes(market: str, days: int = 140):
    """Benchmark index closes for RS. Tencent fqkline first, yfinance fallback.

    Non-fatal by design: returns None when all sources fail, and RS scoring
    then falls back to neutral. Results cached per market within one run.
    """
    if market not in _BENCHMARKS:
        return None
    if market in _BENCH_CACHE:
        return _BENCH_CACHE[market]

    symbol, _ = _BENCHMARKS[market]
    closes = None

    # Priority 1: tencent fqkline (stdlib only, qfq param harmless for indices)
    try:
        sym = _qq_us_symbol("SPY") if market == "us" else symbol
        bars = _qq_kline(sym, days)
        cl = [b["close"] for b in bars if b.get("close") is not None]
        if len(cl) >= 61:
            closes = cl
            _log(f"[benchmark] {symbol} via tencent ({len(cl)} bars)")
    except Exception as e:
        _log(f"[benchmark] tencent {symbol} failed: {type(e).__name__}: {e}")

    # Priority 2: yfinance
    if closes is None and _check_source("yfinance"):
        try:
            import yfinance as yf
            yf_sym = {"cn_a": "000300.SS", "cn_hk": "^HSI", "us": "SPY"}[market]
            hist = yf.Ticker(yf_sym).history(period=f"{days}d", auto_adjust=True)
            cl = [float(v) for v in hist["Close"].dropna().tolist()]
            if len(cl) >= 61:
                closes = cl
                _log(f"[benchmark] {yf_sym} via yfinance ({len(cl)} bars)")
        except Exception as e:
            _log(f"[benchmark] yfinance {market} failed: {type(e).__name__}: {e}")

    _BENCH_CACHE[market] = closes
    return closes


def calc_relative_strength(market: str, closes: list, bench_closes) -> dict:
    """RS vs benchmark: stock N-day return minus benchmark N-day return."""
    label = _BENCHMARKS.get(market, (None, "unknown"))[1]
    out = {"benchmark": label, "stock_ret_20d": None, "stock_ret_60d": None,
           "bench_ret_20d": None, "bench_ret_60d": None,
           "rs_20d": None, "rs_60d": None}

    def ret(vals, n):
        if vals and len(vals) > n and vals[-n - 1] and vals[-n - 1] > 0:
            return round((vals[-1] / vals[-n - 1] - 1) * 100, 2)
        return None

    out["stock_ret_20d"] = ret(closes, 20)
    out["stock_ret_60d"] = ret(closes, 60)

    if bench_closes:
        out["bench_ret_20d"] = ret(bench_closes, 20)
        out["bench_ret_60d"] = ret(bench_closes, 60)
        if out["stock_ret_20d"] is not None and out["bench_ret_20d"] is not None:
            out["rs_20d"] = round(out["stock_ret_20d"] - out["bench_ret_20d"], 2)
        if out["stock_ret_60d"] is not None and out["bench_ret_60d"] is not None:
            out["rs_60d"] = round(out["stock_ret_60d"] - out["bench_ret_60d"], 2)
    return out


def calc_tradability(realtime: dict, code: str, name: str = "") -> dict:
    """A-share limit status and buy executability (cannot buy at limit up, cannot sell stop-loss at limit down; T+1).

    Sector thresholds: STAR Market (688/689) and ChiNext (300/301/302) 20%, BSE (43/83/87/88/92) 30%,
    ST 5%, Main Board 10%. HK/US no limit restriction -> not_applicable.
    """
    chg = realtime.get("change_pct")
    if not (isinstance(code, str) and len(code) == 6 and code.isdigit()):
        return {"limit_status": "not_applicable", "limit_threshold_pct": None,
                "change_pct": chg}
    if code.startswith(("688", "689", "300", "301", "302")):
        th = 20.0
    elif code.startswith(("43", "83", "87", "88", "92")):
        th = 30.0
    else:
        th = 5.0 if "ST" in (name or "").upper() else 10.0

    if chg is None:
        status = "unknown"
    elif chg >= th - 0.2:
        status = "limit_up"
    elif chg <= -(th - 0.2):
        status = "limit_down"
    elif chg >= 0.8 * th:
        status = "near_limit_up"
    elif chg <= -0.8 * th:
        status = "near_limit_down"
    else:
        status = "normal"
    return {"limit_status": status, "limit_threshold_pct": th, "change_pct": chg}


_LAST_UNLOCK_STATUS = {}


def fetch_upcoming_unlocks(code: str, within_days: int = 60) -> list:
    """A-share lock-up unlock upcoming events via multiple akshare sources.

    Returns list of {"date": "YYYY-MM-DD", "pct_of_float": float|None, "detail": str}
    sorted by date, only events within [today, today+within_days]. [] on any failure.
    Also records `_LAST_UNLOCK_STATUS[str(code)]` ('verified_zero' when EastMoney
    positively confirms 0 upcoming unlocks in the window, 'active' when ratio-bearing
    events exist, or 'not_enabled' when ratio could not be resolved).
    """
    code_key = str(code)
    _LAST_UNLOCK_STATUS[code_key] = "not_enabled"
    if not _check_source("akshare"):
        return []
    import akshare as ak
    today = datetime.now().date()
    horizon = today + timedelta(days=within_days)

    for fn_name in ("stock_restricted_release_queue_em",
                    "stock_restricted_release_queue_sina"):
        fn = getattr(ak, fn_name, None)
        if fn is None:
            continue
        try:
            df = fn(symbol=code)
        except Exception:
            continue
        if df is None:
            continue
        if getattr(df, "empty", True):
            if fn_name == "stock_restricted_release_queue_em":
                _LAST_UNLOCK_STATUS[code_key] = "verified_zero"
                _log(f"[{code}] unlocks via akshare/{fn_name}: 0 within {within_days}d (no lock-up batches)")
                return []
            continue
        out = []
        try:
            columns = list(df.columns)
            date_col = next((c for c in columns if str(c) in
                             ("解禁时间", "解禁日期", "FREE_DATE")), None)
            if date_col is None:
                date_col = next((c for c in columns
                                 if any(k in str(c).lower() for k in
                                        ("date", "time", "日期", "时间"))), None)
            ratio_col = next((c for c in columns if str(c) in
                              ("占流通市值比例", "FREE_RATIO", "free_ratio")), None)
            if ratio_col is None:
                ratio_col = next((c for c in columns
                                  if "ratio" in str(c).lower() or "比例" in str(c)), None)
            qty_col = next((c for c in columns if str(c) in
                            ("解禁数量", "实际解禁数量", "ABLE_FREE_SHARES",
                             "CURRENT_FREE_SHARES")), None)
            if qty_col is None:
                qty_col = next((c for c in columns
                                if "quantity" in str(c).lower() or "数量" in str(c)), None)
            if date_col is None:
                continue
            for _, r in df.iterrows():
                d = _parse_news_date(r.get(date_col))
                if not d:
                    continue
                dd = datetime.strptime(d, "%Y-%m-%d").date()
                if not (today <= dd <= horizon):
                    continue
                pct = None
                if ratio_col is not None:
                    raw_pct = r.get(ratio_col)
                    if isinstance(raw_pct, str):
                        raw_pct = raw_pct.strip().rstrip("%")
                    v = _safe_float(raw_pct)
                    if v is not None and 0 < v <= 100:
                        pct = v
                out.append({"date": d, "pct_of_float": pct,
                            "detail": str(r.get(qty_col)) if qty_col is not None else "",
                            "source": f"akshare/{fn_name}"})
        except Exception:
            continue
        if out:
            out.sort(key=lambda x: x["date"])
            if any(x.get("pct_of_float") is not None for x in out):
                _LAST_UNLOCK_STATUS[code_key] = "active"
            _log(f"[{code}] unlocks via akshare/{fn_name}: {len(out)} within {within_days}d")
            return out
        if ratio_col is not None:
            _LAST_UNLOCK_STATUS[code_key] = "verified_zero"
            _log(f"[{code}] unlocks via akshare/{fn_name}: 0 within {within_days}d (all batches outside window)")
            return []
    _log(f"[{code}] no upcoming unlock data (akshare endpoints unavailable or empty)")
    return []


def _session_elapsed_frac(market: str, now: "datetime | None" = None) -> float:
    """Fraction of the regular session elapsed for *market* right now (exchange tz).

    Returns a value in (0, 1]: 1.0 when the market is closed (before open counts
    as nothing traded but no partial bar exists then either), weekends/holidays
    fall out naturally because no same-day bar is produced. Uses zoneinfo so US
    DST is handled; unknown markets return 1.0 (never pro-rate blindly).
    """
    try:
        from zoneinfo import ZoneInfo
    except Exception:  # pragma: no cover - zoneinfo is stdlib since 3.9
        return 1.0
    tz = {"cn_a": "Asia/Shanghai", "cn_hk": "Asia/Hong_Kong",
          "us": "America/New_York"}.get(market)
    if not tz:
        return 1.0
    sessions = {"cn_a": (((9, 30), (11, 30)), ((13, 0), (15, 0))),
                "cn_hk": (((9, 30), (12, 0)), ((13, 0), (16, 0))),
                "us": (((9, 30), (16, 0)),)}[market]
    now = now or datetime.now(ZoneInfo(tz))
    if now.tzinfo is None:
        now = now.replace(tzinfo=ZoneInfo(tz))
    local = now.astimezone(ZoneInfo(tz))
    minutes = local.hour * 60 + local.minute
    total = 0
    elapsed = 0
    for (oh, om), (ch, cm) in sessions:
        start, end = oh * 60 + om, ch * 60 + cm
        total += end - start
        if minutes >= end:
            elapsed += end - start
        elif minutes > start:
            elapsed += minutes - start
    if total <= 0:
        return 1.0
    return min(1.0, max(0.05, elapsed / total))


def _last_bar_partial(market: str, last_bar_date, now: "datetime | None" = None) -> tuple:
    """Is the newest OHLCV bar still forming (today's bar, session not closed)?

    Returns (bar_partial, session_elapsed_frac). A bar from any earlier date —
    or today's bar after the close — is complete: (False, 1.0).
    """
    try:
        from zoneinfo import ZoneInfo
    except Exception:  # pragma: no cover
        return False, 1.0
    tz = {"cn_a": "Asia/Shanghai", "cn_hk": "Asia/Hong_Kong",
          "us": "America/New_York"}.get(market)
    if not tz or not last_bar_date:
        return False, 1.0
    local = now or datetime.now(ZoneInfo(tz))
    if local.tzinfo is None:
        local = local.replace(tzinfo=ZoneInfo(tz))
    local = local.astimezone(ZoneInfo(tz))
    today = local.strftime("%Y-%m-%d")
    if str(last_bar_date)[:10] != today:
        return False, 1.0
    frac = _session_elapsed_frac(market, now=local)
    return frac < 1.0, frac


def calc_volume_analysis(volumes: list, closes: list,
                         session_elapsed_frac: float = None) -> dict:
    """Analyze volume patterns. Tolerates None volumes (aligned with valid_bars).

    O-2: when the newest bar is still forming (intraday run), its raw volume is
    a *partial-day* figure and comparing it against full-day 5-day averages
    understates vol_ratio (the 14:24 华能国际 0.60 / 苏泊尔 0.16 artifacts).
    Pass `session_elapsed_frac` (from `_last_bar_partial`) to pro-rate the
    current bar to a full-day equivalent before the ratio; `vol_ratio_raw`
    keeps the unadjusted value and `bar_partial`/`session_elapsed_pct` let the
    card flag the intraday caveat. Backtest/historical calls omit the argument
    and behave exactly as before (bar_partial False, no adjustment).
    """
    partial = session_elapsed_frac is not None and session_elapsed_frac < 1.0
    out = {"bar_partial": partial}
    if partial:
        out["session_elapsed_pct"] = round(session_elapsed_frac * 100, 1)

    if len(volumes) < 6 or len(closes) < 2:
        out.update({"vol_ratio": None, "trend": "insufficient_data"})
        return out

    # 5-day average volume (excluding today); skip None/zero entries
    prev5 = [v for v in volumes[-6:-1] if v]
    curr_vol = volumes[-1]

    avg_vol_5 = (sum(prev5) / len(prev5)) if prev5 else None
    vol_ratio = (round(curr_vol / avg_vol_5, 2)
                 if (curr_vol and avg_vol_5) else None)
    if partial:
        out["vol_ratio_raw"] = vol_ratio
        if vol_ratio is not None:
            vol_ratio = round(vol_ratio / session_elapsed_frac, 2)
    out["vol_ratio"] = vol_ratio

    # Price change direction
    price_up = closes[-1] >= closes[-2]

    # Volume trend classification
    if vol_ratio is None:
        trend = "unknown"
    elif vol_ratio >= 1.5 and price_up:
        trend = "heavy_volume_up"
    elif vol_ratio >= 1.5 and not price_up:
        trend = "heavy_volume_down"
    elif vol_ratio <= 0.7 and not price_up:
        trend = "shrink_pullback"
    elif vol_ratio <= 0.7 and price_up:
        trend = "shrink_up"
    else:
        trend = "normal"

    out["trend"] = trend
    return out


def calc_bias(closes: list, ma_data: dict) -> dict:
    """Calculate bias ratio (bias ratio)."""
    if not closes:
        return {}
    curr = closes[-1]
    result = {}
    for key in ["MA5", "MA10", "MA20"]:
        ma_val = ma_data.get(key)
        if ma_val and ma_val > 0:
            bias = round((curr - ma_val) / ma_val * 100, 2)
            result[f"bias_{key.lower()}"] = bias
    return result


def calc_support(closes: list, ma_data: dict) -> dict:
    """Check if price is supported by MA lines."""
    if not closes:
        return {"support_ma5": False, "support_ma10": False}
    curr = closes[-1]
    ma5 = ma_data.get("MA5")
    ma10 = ma_data.get("MA10")

    support_ma5 = False
    support_ma10 = False

    if ma5 and curr > 0:
        # Price within 1% of MA5
        support_ma5 = abs(curr - ma5) / curr * 100 <= 1.0
    if ma10 and curr > 0:
        support_ma10 = abs(curr - ma10) / curr * 100 <= 1.5

    return {"support_ma5": support_ma5, "support_ma10": support_ma10}


# ============================================================
# SECTION 4: Composite Trend Scoring (100 points)
# ============================================================

# Default per-component point budgets (must sum to 100).
# These are the "max points" a component can contribute. When
# `weights` is passed to calc_trend_score, each component's score
# table it scaled by new_budget/default_budget, keeping total ≤ 100.
_DEFAULT_WEIGHTS = {
    "trend":              26,  # MA alignment
    "bias":              20,   # bias ratio
    "volume":             15,   # volume pattern
    "macd":               15,   # MACD signal
    "rsi":               10,  # RSI zone
    "relative_strength":  4,  # vs benchmark (CSI300/HSI/SPY)
    "support":             10,  # MA5/MA10 support proximity
}


def _scale_table(table: dict, factor: float) -> dict:
    """Scale a component score table by `factor` (1.0 = no-op), keeping 1-decimal precision."""
    if factor is None or abs(factor - 1.0) < 1e-9:
        return table
    return {k: round(v * factor, 1) for k, v in table.items()}


def calc_trend_score(ma_data: dict, macd_data: dict, rsi_data: dict,
                     vol_data: dict, bias_data: dict, support_data: dict,
                     context: dict = None, weights: dict = None) -> dict:
    """
    Composite scoring system (100 points total):
    - Trend/MA alignment: 26 pts
    - Bias (bias ratio): 20 points
    - Volume: 15 pts
    - MACD: 15 pts
    - RSI: 10 pts
    - Relative Strength (vs benchmark): 4 pts
    - Support: 10 pts

    Phase-aware: pullback context (calc_pullback_context) downgrades
    "shrink pullback / low RSI / below-MA5 bias" rewards when the stock is in
    a downtrend - those patterns are only buy signals inside an uptrend.

    Buy gates (hard): downtrend_decline phase, or risk/reward ratio < 1.5
    (context["rr_ratio"], from calc_risk_levels) — blocked from buy signals.

    weights (optional): dict of per-component point budgets used to rescale
    achieved scores by new_budget/default_budget. None/{} keeps the default
    budgets exactly, so existing callers are unaffected.
    """
    breakdown = {}
    context = context or {}
    phase = context.get("phase", "range_swing")
    in_downtrend = phase == "downtrend_decline"

# Weight calibration (optional): merge passed-in weights over defaults,
    # then each component's achieved score is scaled by new_budget/default_budget
    # at the end. When weights is None/empty, every factor is exactly 1.0,
    # so scoring ist identical to the hard-coded defaults (backward compatible).
    _w = dict(_DEFAULT_WEIGHTS)
    if weights:
        _w.update({k: v for k, v in weights.items() if v is not None and v > 0})
    _k = {comp: _w[comp] / _DEFAULT_WEIGHTS[comp] for comp in _DEFAULT_WEIGHTS}
    # 1. Trend score (26 pts)
    alignment = ma_data.get("alignment_detail", "consolidation")
    trend_scores = {
        "strong_bullish": 26, "bullish": 22, "weak_bullish": 16,
        "consolidation": 10, "weak_bearish": 7, "bearish": 3,
        "strong_bearish": 0, "insufficient_data": 10,
    }
    breakdown["trend"] = trend_scores.get(alignment, 10)

    # 2. Bias score (20 points) - prefer slightly below MA5, but only in uptrend
    bias_ma5 = bias_data.get("bias_ma5", 0)
    if in_downtrend:
        # In a downtrend, sitting below MA5 = continuing weakness, not a dip
        if bias_ma5 is None:
            breakdown["bias"] = 5
        elif -3 <= bias_ma5 < 0:
            breakdown["bias"] = 8
        elif 0 <= bias_ma5 < 2:
            breakdown["bias"] = 10
        elif 2 <= bias_ma5 < 5:
            breakdown["bias"] = 7   # dead-cat bounce overextension
        elif bias_ma5 >= 5:
            breakdown["bias"] = 2   # bounce far above MA5, likely to fail
        elif -5 <= bias_ma5 < -3:
            breakdown["bias"] = 5
        else:
            breakdown["bias"] = 2   # far below MA5 = falling knife
    else:
        if bias_ma5 is None:
            breakdown["bias"] = 10
        elif -3 <= bias_ma5 < 0:
            breakdown["bias"] = 20  # Slightly below MA5 = ideal dip
        elif 0 <= bias_ma5 < 2:
            breakdown["bias"] = 18  # Close to MA5
        elif 2 <= bias_ma5 < 5:
            breakdown["bias"] = 14  # Slightly above
        elif bias_ma5 >= 5:
            breakdown["bias"] = 4   # Too far above, don't chase
        elif -5 <= bias_ma5 < -3:
            breakdown["bias"] = 14  # Pulling back more
        else:
            breakdown["bias"] = 6   # Far below

    # 3. Volume score (15 pts) - shrink pullback only counts in an uptrend;
    #    in a downtrend, shrink price-drop is decline (bleeding), not pullback
    vol_trend = vol_data.get("trend", "normal")
    if in_downtrend:
        vol_scores = {
            "shrink_pullback": 4, "heavy_volume_up": 8, "normal": 6,
            "shrink_up": 8, "heavy_volume_down": 0, "insufficient_data": 5,
            "unknown": 5,
        }
    else:
        vol_scores = {
            "shrink_pullback": 15, "heavy_volume_up": 12, "normal": 10,
            "shrink_up": 6, "heavy_volume_down": 0, "insufficient_data": 8,
            "unknown": 8,
        }
    breakdown["volume"] = vol_scores.get(vol_trend, 8)

    # 4. MACD score (15 pts)
    macd_signal = macd_data.get("signal", "neutral")
    macd_scores = {
        "golden_cross_above_zero": 15, "crossing_above_zero": 13,
        "golden_cross": 12, "bullish": 10, "neutral": 7,
        "bearish": 3, "death_cross": 0, "crossing_below_zero": 1,
        "insufficient_data": 7,
    }
    breakdown["macd"] = macd_scores.get(macd_signal, 7)

    # 5. RSI score (10 pts) - low RSI is only "oversold opportunity" in an
    #    uptrend; in a downtrend it just means the trend is weak (falling knife)
    rsi_zone = rsi_data.get("zone", "neutral")
    if in_downtrend:
        rsi_scores = {
            "oversold": 4, "strong": 6, "neutral": 5,
            "weak": 2, "overbought": 3, "unknown": 5,
        }
    else:
        rsi_scores = {
            "oversold": 10, "strong": 8, "neutral": 5,
            "weak": 3, "overbought": 0, "unknown": 5,
        }
    breakdown["rsi"] = rsi_scores.get(rsi_zone, 5)

    # 6. Relative Strength score (4 pts) vs benchmark (CSI 300/Hang Seng Index/SPY)
    #    context["rs_60d"] = stock 60d return minus benchmark 60d return (pct)
    rs60 = context.get("rs_60d")
    if rs60 is None:
        breakdown["relative_strength"] = 2  # benchmark unavailable -> neutral
    elif rs60 >= 10:
        breakdown["relative_strength"] = 4  # strongly leading the market
    elif rs60 >= 0:
        breakdown["relative_strength"] = 3  # leading
    elif rs60 >= -5:
        breakdown["relative_strength"] = 2  # mildly lagging
    else:
        breakdown["relative_strength"] = 0  # badly lagging the market

    # 7. Support score (10 pts)
    sup_score = 0
    if support_data.get("support_ma5"):
        sup_score += 5
    if support_data.get("support_ma10"):
        sup_score += 5
    breakdown["support"] = sup_score

    # Weight calibration: scale each component's achieved score by its
    # calibrated factor (equiv. to rescaling the per-state score tables,
    # but without touching branch logic). With default weights every factor
    # is exactly 1.0, so scoring is bit-identical to before.

    for _comp in ("trend", "bias", "volume", "macd", "rsi", "relative_strength", "support"):
        if _comp in breakdown:
            breakdown[_comp] = round(breakdown[_comp] * _k[_comp], 1)
    total = sum(breakdown.values())

    # Signal generation
    alignment_val = ma_data.get("alignment", "consolidation")
    bullish_alignments = ["bullish", "strong_bullish", "weak_bullish"]

    # Hard gates: downtrend phase (pullback-like patterns are continuation),
    # poor risk/reward (rr_ratio < 1.5), limit-up (can't buy on A-shares, T+1),
    # and large upcoming unlock (>= 5% of float within 30 days).
    rr = context.get("rr_ratio")
    limit_status = context.get("limit_status") or "unknown"
    unlock_pct = context.get("unlock_pct_30d")

    buy_gates = []
    warnings = []
    if in_downtrend:
        buy_gates.append(f"phase={phase}: downtrend, pullback-like patterns are continuation")
    if rr is not None and rr < 1.5:
        buy_gates.append(f"rr_ratio={rr} < 1.5: risk/reward not justified")
    if limit_status == "limit_up":
        buy_gates.append("limit_up: limit up sealed, buy not executable today (T+1)")
    if unlock_pct is not None and unlock_pct >= 5:
        buy_gates.append(f"upcoming unlock {unlock_pct}% of float within 30d: large unlock")
    if limit_status == "limit_down":
        warnings.append("limit_down: limit down, stop-loss order may not fill today")
    elif limit_status == "near_limit_down":
        warnings.append("near_limit_down: Near limit down, watch for stop-loss slippage")
    if unlock_pct is not None and 3 <= unlock_pct < 5:
        warnings.append(f"upcoming unlock {unlock_pct}% of float within 30d")
    buy_blocked = bool(buy_gates)

    if total >= 75 and alignment_val in ["bullish", "strong_bullish"] and not buy_blocked:
        signal = "strong_buy"
    elif total >= 60 and alignment_val in bullish_alignments and not buy_blocked:
        signal = "buy"
    elif total >= 60 and alignment_val in bullish_alignments:
        signal = "hold"  # buy-grade setup but a hard gate fired: wait for repair
    elif total >= 45:
        signal = "hold"
    elif total >= 30:
        signal = "wait"
    elif alignment_val in ["bearish", "strong_bearish"]:
        signal = "strong_sell"
    else:
        signal = "sell"

    signal_cn = {
        "strong_buy": "Strong Buy", "buy": "Buy", "hold": "Hold",
        "wait": "Wait", "sell": "Sell", "strong_sell": "Strong Sell",
    }

    return {
        "total": total,
        "breakdown": breakdown,
        "signal": signal,
        "signal_cn": signal_cn.get(signal, signal),
        "buy_gates": buy_gates,
        "warnings": warnings,
    }


# ============================================================
# SECTION 4.5: Data Quality Contract (N-01)
# ============================================================
#
# Every result must state which source actually served the data, whether a
# fallback was used, what is missing, and how that moves confidence. The
# available-library list is *never* reported as the actual source.

# Field checklist with the penalty (in quality points) applied when missing.
# Weights reflect how much each field changes a technical decision: price and
# the MA60 trend anchor dominate; enrichment fields cost less.
_QUALITY_FIELD_WEIGHTS = {
    "realtime.price": 30,
    "indicators.ma.MA60": 15,
    "indicators.risk.rr_ratio": 10,
    "realtime.pe_ratio": 8,
    "realtime.pb_ratio": 8,
    "indicators.relative_strength.rs_60d": 8,
    "combo.combo_score": 7,
    "realtime.name": 4,
    "indicators.volume.vol_ratio": 4,
}

QUALITY_LEVELS = ("high", "medium", "low", "insufficient")

# Which source is the preferred (non-fallback) one per market.
_QUOTE_PRIMARY = {"cn_a": "tencent", "cn_hk": "tencent", "us": "tencent"}


def preferred_quote_source(market: str) -> str:
    """Preferred K-line/quote source for *market* (Tushare when a token is set)."""
    if market == "cn_a" and os.environ.get("TUSHARE_TOKEN"):
        return "tushare"
    return _QUOTE_PRIMARY.get(market, "tencent")


def _dig(data: dict, dotted: str):
    """Fetch a nested value by dotted path; None when any hop is missing."""
    cur = data
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
        if cur is None:
            return None
    return cur


def assess_data_quality(result: dict, market: str) -> dict:
    """Grade a single-stock result and explain what lowers confidence (N-01).

    Deterministic: walks a fixed field checklist, subtracts the documented
    penalty for each missing field, and records the actual source chain so the
    report can state whether a fallback served the data.
    """
    missing = []
    score = 100
    for path, weight in _QUALITY_FIELD_WEIGHTS.items():
        if path == "combo.combo_score":
            continue  # handled below: blocked-by-design is not a data gap
        if _dig(result, path) is None:
            missing.append(path)
            score -= weight
    # `combo.combo_score` is legitimately None when the phase gate blocks the
    # bar (by design, e.g. downtrend extreme_only or an unconfirmed momentum
    # gate). Only a missing combo *object* (module unavailable / warmup) is a
    # real data gap.
    if result.get("combo") is None:
        missing.append("combo.combo_score")
        score -= _QUALITY_FIELD_WEIGHTS["combo.combo_score"]
    score = max(0, min(100, score))

    realtime = result.get("realtime") or {}
    ohlcv_source = result.get("data_source") or "unknown"
    preferred = preferred_quote_source(market)
    ohlcv_fallback = ohlcv_source not in (preferred, "unknown")
    rt_source = realtime.get("realtime_source")
    valuation_source = realtime.get("valuation_source")
    rt_fallback = bool(rt_source and rt_source == "last_daily_bar")
    fetch_errors = list(result.get("fetch_errors") or [])

    fallback_used = bool(ohlcv_fallback or rt_fallback or valuation_source
                         or fetch_errors)
    if ohlcv_fallback:
        score -= 10

    caveats = []
    if ohlcv_fallback:
        caveats.append(
            f"K-line served by fallback source '{ohlcv_source}' "
            f"(preferred: '{preferred}')")
    if rt_fallback:
        caveats.append(
            "realtime quote unavailable from all live sources; last daily bar used")
    if valuation_source:
        caveats.append(f"P/E-P/B filled by fallback valuation source '{valuation_source}'")
    if fetch_errors:
        caveats.append(f"{len(fetch_errors)} data-source error(s) during fetch")
    if missing:
        caveats.append("missing fields: " + ", ".join(missing))
    # A-share unlock gate: "not_enabled" means no ratio could be resolved, which
    # is a coverage gap rather than a data error — reported but not penalised.
    unlock_status = _dig(result, "events.unlock_gate_status")
    if market == "cn_a" and unlock_status == "not_enabled":
        missing.append("events.unlock_pct_30d")
        caveats.append(
            "float-unlock gate not enabled (no ratio resolved): unlock risk unassessed")

    if score >= 85 and not ohlcv_fallback:
        level = "high"
    elif score >= 60:
        level = "medium"
    elif score >= 35:
        level = "low"
    else:
        level = "insufficient"

    impact = {"high": "none", "medium": "minor", "low": "moderate",
              "insufficient": "major"}[level]

    return {
        "level": level,
        "score": score,
        "missing_fields": missing,
        "caveats": caveats,
        "confidence_impact": impact,
        "fallback_used": fallback_used,
        "sources": {
            "ohlcv": ohlcv_source,
            "ohlcv_preferred": preferred,
            "ohlcv_fallback": ohlcv_fallback,
            "realtime": rt_source,
            "valuation": valuation_source,
            "errors": fetch_errors,
        },
        "as_of": result.get("as_of"),
        "adjustment": result.get("adjustment", "unknown"),
        "fetch_time": result.get("fetch_time"),
    }


# ============================================================
# SECTION 4.6: Decision Support States & Evidence (N-02 / N-10)
# ============================================================
#
# The score layer answers "how strong is the setup"; this layer answers
# "what decision state is defensible, with what evidence, and when must it be
# re-checked". It only ever *demotes* from a buy-grade setup: technical gates,
# missing fundamentals/valuation and low data quality can block a candidate,
# but nothing here fabricates an upside.

DECISION_STATES = (
    "STRONG_AVOID", "AVOID", "WATCHLIST", "BUY_CANDIDATE",
    "SMALL_POSITION_ONLY", "HOLD", "REDUCE", "SELL_OR_EXIT",
    "RECHECK_REQUIRED",
)

DECISION_DISCLAIMER = (
    "This analysis is for personal research and decision support only. It is "
    "not financial advice, does not guarantee returns, and should not be "
    "treated as a direct instruction to buy or sell. The user remains "
    "responsible for all investment decisions."
)

# N-10: explicit technical hard rules. These live in the *decision* layer, not
# in calc_trend_score, so the frozen backtest signal distribution (and every
# reports/*.json number behind DECISIONS D1-D14) stays bit-identical.
DECISION_HARD_RULES = {
    "rsi_overbought": 80.0,      # max(RSI6, RSI12) > 80 -> never BUY_CANDIDATE
    "bias_ma5_max_pct": 5.0,     # MA5 bias > 5% -> never BUY_CANDIDATE
}

DEFAULT_TECHNICAL_HORIZON = "5-20 trading days"
# Mirrors paper_trader's default portfolio width so the suggested cap uses the
# same (1/max_positions) x phase-weight sizing that was validated in P4-4.
DEFAULT_MAX_POSITIONS = 5

_BULLISH_ALIGNMENTS = ("bullish", "strong_bullish", "weak_bullish")
_BEARISH_ALIGNMENTS = ("bearish", "strong_bearish")


def _fmt_pct(v, digits=2):
    return f"{v:+.{digits}f}%" if isinstance(v, (int, float)) else "n/a"


def _max_rsi(rsi_data: dict):
    """Highest of RSI6/RSI12 (the short-term overbought reading), or None.

    calc_rsi emits the uppercase keys ``RSI6`` / ``RSI12``; the lowercase
    aliases are accepted too so callers can pass either shape.
    """
    rsi_data = rsi_data or {}
    vals = [v for v in (rsi_data.get("RSI6"), rsi_data.get("RSI12"),
                        rsi_data.get("rsi6"), rsi_data.get("rsi12"))
            if isinstance(v, (int, float))]
    return max(vals) if vals else None


def _decision_gates(market: str, score: dict, combo, indicators: dict,
                    market_rules_obj: dict) -> list:
    """Collect every gate that must be visible on the decision card.

    Superset of ``trend_score.buy_gates`` — it repeats the score-layer gates
    (so the card never hides an execution block) and adds the N-10
    overbought / overextended rules plus the combo gate state.
    """
    ctx = indicators.get("context") or {}
    risk = indicators.get("risk") or {}
    tradability = indicators.get("tradability") or {}
    events = indicators.get("events") or {}
    rsi_max = _max_rsi(indicators.get("rsi") or {})
    bias = indicators.get("bias") or {}

    gates = []
    phase = ctx.get("phase")
    if phase == "downtrend_decline":
        gates.append(f"phase={phase}: downtrend, pullback-like patterns are continuation")
    if rsi_max is not None and rsi_max > DECISION_HARD_RULES["rsi_overbought"]:
        gates.append(
            f"rsi={round(rsi_max, 2)} > {DECISION_HARD_RULES['rsi_overbought']}: "
            f"overbought, no BUY_CANDIDATE")
    bias_ma5 = bias.get("bias_ma5")
    if bias_ma5 is not None and bias_ma5 > DECISION_HARD_RULES["bias_ma5_max_pct"]:
        gates.append(
            f"bias_ma5={round(bias_ma5, 2)}% > "
            f"{DECISION_HARD_RULES['bias_ma5_max_pct']}%: overextended, "
            f"no BUY_CANDIDATE")
    rr = risk.get("rr_ratio")
    if rr is not None and rr < 1.5:
        gates.append(f"rr_ratio={rr} < 1.5: risk/reward not justified")
    limit_status = tradability.get("limit_status")
    if limit_status == "limit_up":
        gates.append("limit_up: limit up sealed, buy not executable today (T+1)")
    unlock_pct = events.get("unlock_pct_30d")
    if unlock_pct is not None and unlock_pct >= 5:
        gates.append(f"upcoming unlock {unlock_pct}% of float within 30d: large unlock")
    if combo is None:
        gates.append("combo: unavailable (phase-aware signal not computed)")
    elif combo.get("gate_blocked"):
        gate_names = ", ".join(combo.get("gates") or []) or "unspecified"
        gates.append(f"combo gate blocked ({gate_names})")
    # Keep the score-layer text verbatim too, so nothing the scorer blocked
    # can be lost by the decision layer.
    for g in (score or {}).get("buy_gates") or []:
        if g not in gates:
            gates.append(g)
    return gates


def _valuation_analysis(valuation) -> dict | None:
    """Extract the analysis dict from either {data, analysis} or a raw analysis."""
    if not isinstance(valuation, dict):
        return None
    if isinstance(valuation.get("analysis"), dict):
        return valuation["analysis"]
    if "classification" in valuation:
        return valuation
    return None


def _supporting_evidence(score: dict, combo, indicators: dict,
                         valuation: dict = None) -> list:
    ctx = indicators.get("context") or {}
    ma = indicators.get("ma") or {}
    macd = indicators.get("macd") or {}
    vol = indicators.get("volume") or {}
    rs = indicators.get("relative_strength") or {}
    out = []
    total = (score or {}).get("total")
    if total is not None:
        out.append(f"technical score {total}/100 "
                   f"({(score or {}).get('signal_cn') or (score or {}).get('signal')})")
    if combo and combo.get("combo_score") is not None:
        out.append(f"phase-aware combo score {combo['combo_score']} "
                   f"({combo.get('primary')} × weight {combo.get('weight')}, "
                   f"phase {combo.get('phase')})")
    if ma.get("alignment"):
        out.append(f"MA alignment {ma['alignment']}")
    if macd.get("signal"):
        out.append(f"MACD signal {macd['signal']}")
    if vol.get("trend"):
        out.append(f"volume pattern {vol['trend']} "
                   f"(vol_ratio {vol.get('vol_ratio')})")
    if rs.get("rs_60d") is not None:
        out.append(f"relative strength vs {rs.get('benchmark')} "
                   f"60d {_fmt_pct(rs['rs_60d'])}")
    if ctx.get("dist_ma60_pct") is not None:
        out.append(f"distance from MA60 {_fmt_pct(ctx['dist_ma60_pct'])}")
    va = _valuation_analysis(valuation)
    if va:
        cls = va.get("classification")
        if cls in ("LOW", "REASONABLE"):
            detail = ", ".join((va.get("evidence") or [])[:2])
            out.append(f"valuation {cls}" + (f" ({detail})" if detail else ""))
        mos = va.get("margin_of_safety_pct")
        if mos is not None and mos > 0:
            out.append(f"valuation margin of safety {_fmt_pct(mos)}")
    return out


def _opposing_evidence(score: dict, combo, indicators: dict, gates: list,
                       valuation: dict = None) -> list:
    ctx = indicators.get("context") or {}
    rs = indicators.get("relative_strength") or {}
    risk = indicators.get("risk") or {}
    out = list(gates)
    if ctx.get("chg_20d_pct") is not None and ctx["chg_20d_pct"] < 0:
        out.append(f"20-day change {_fmt_pct(ctx['chg_20d_pct'])} (negative drift)")
    if rs.get("rs_60d") is not None and rs["rs_60d"] < -5:
        out.append(f"lagging benchmark by {_fmt_pct(rs['rs_60d'])} (60d)")
    if risk.get("ann_vol_pct") is not None:
        out.append(f"annualized volatility {risk['ann_vol_pct']}%")
    if (score or {}).get("total") is not None and score["total"] < 45:
        out.append(f"weak composite score {score['total']}/100")
    va = _valuation_analysis(valuation)
    if va:
        cls = va.get("classification")
        if cls in ("SLIGHTLY_EXPENSIVE", "EXPENSIVE", "EXTREME"):
            detail = ", ".join((va.get("evidence") or [])[:2])
            out.append(f"valuation {cls}" + (f" ({detail})" if detail else ""))
        for mk, reason in (va.get("abnormal_metrics") or {}).items():
            out.append(f"abnormal valuation {mk.upper()} ({reason})")
        for w in (va.get("comparability") or {}).get("warnings") or []:
            if w not in out:
                out.append(w)
    return out


def _key_risks(market: str, indicators: dict, market_rules_obj: dict,
               data_quality: dict, valuation: dict = None) -> list:
    """Structured risk notes: {category, severity, evidence, impact, monitoring_indicator}.

    Categories follow the requirement's risk taxonomy; severity is derived from
    data actually present (never invented). The full nine-category model with
    fundamentals and portfolio context is N-06/N-07.
    """
    ctx = indicators.get("context") or {}
    risk = indicators.get("risk") or {}
    tradability = indicators.get("tradability") or {}
    events = indicators.get("events") or {}
    rs = indicators.get("relative_strength") or {}
    out = []

    def add(category, severity, evidence, monitor, impact):
        out.append({"category": category, "severity": severity,
                    "evidence": evidence, "impact": impact,
                    "monitoring_indicator": monitor})

    if ctx.get("phase") == "downtrend_decline":
        add("technical", "high",
            "phase=downtrend_decline: strong bearish alignment or sustained decline",
            "close vs MA60 and 20-day change",
            "pullback entries are trend continuation, not value")
    if risk.get("atr_pct") is not None and risk["atr_pct"] >= 4:
        add("market", "medium",
            f"ATR is {risk['atr_pct']}% of price (high volatility)",
            "ATR% and annualized volatility",
            "stop distance and position sizing")
    if rs.get("rs_60d") is not None and rs["rs_60d"] < -5:
        add("market", "medium",
            f"underperforming benchmark by {_fmt_pct(rs['rs_60d'])} over 60d",
            "60-day relative strength", "opportunity cost vs index")
    if tradability.get("limit_status") in ("limit_up", "limit_down",
                                           "near_limit_up", "near_limit_down"):
        add("liquidity", "medium",
            f"limit status {tradability['limit_status']} "
            f"(limit ±{tradability.get('limit_threshold_pct')}%)",
            "daily change vs limit threshold", "entries/stops may not fill")
    if events.get("upcoming_unlocks"):
        pct = events.get("unlock_pct_30d")
        add("market", "high" if (pct or 0) >= 5 else "medium",
            f"{len(events['upcoming_unlocks'])} float unlock event(s) within 60d"
            + (f", max {pct}% of float within 30d" if pct is not None else ""),
            "unlock calendar / float supply", "supply overhang can cap upside")
    if data_quality.get("level") in ("low", "insufficient"):
        add("market", "high" if data_quality["level"] == "insufficient" else "medium",
            "; ".join(data_quality.get("caveats") or []) or "degraded data quality",
            "source availability and missing-field list",
            "conclusions carry wider error bars")
    if market != "cn_a" and market_rules_obj.get("currency"):
        add("currency", "low",
            f"prices and valuation are stated in {market_rules_obj['currency']}",
            "FX rate vs your base currency",
            "base-currency return differs from local return")
    va = _valuation_analysis(valuation)
    if va:
        cls = va.get("classification")
        if cls == "EXTREME":
            add("valuation", "critical",
                "valuation classification is EXTREME: "
                + ("; ".join((va.get("evidence") or [])[:2]) or "multiples stretched"),
                "PE/PB/EV-EBITDA vs historical and peer bands",
                "high multiple-compression downside risk")
        elif cls == "EXPENSIVE":
            add("valuation", "high",
                "valuation classification is EXPENSIVE: "
                + ("; ".join((va.get("evidence") or [])[:2]) or "multiples elevated"),
                "PE/PB/EV-EBITDA and margin of safety",
                "limited margin of safety; vulnerable to earnings misses")
        elif cls == "SLIGHTLY_EXPENSIVE":
            add("valuation", "medium",
                "valuation classification is SLIGHTLY_EXPENSIVE",
                "multiples vs growth and peer median",
                "returns rely more heavily on continued growth delivery")
        elif cls == "INSUFFICIENT_DATA":
            add("valuation", "medium",
                "valuation classification is INSUFFICIENT_DATA",
                "re-fetch valuation multiples (PE/PB/PS/EV-EBITDA)",
                "entry price reasonableness cannot be verified")
        if va.get("abnormal_metrics"):
            ab_text = ", ".join(f"{k}={v}" for k, v in va["abnormal_metrics"].items())
            add("valuation", "medium",
                f"abnormal valuation multiple(s): {ab_text}",
                "quarterly earnings / book value / cash flow inflection",
                "standard multiples cannot establish a valuation floor")
    if not out:
        add("technical", "low",
            "no elevated risk signal in the available technical data",
            "phase, ATR%, relative strength",
            "none identified from technicals alone")
    return out


def _suggested_action_range(state: str, risk: dict, valuation: dict = None,
                            horizon: str = None) -> dict:
    """Explicit, non-precise action band + script-provided price levels."""
    bands = {
        "BUY_CANDIDATE": "Consider a staged entry; scale in on strength, not all at once.",
        "SMALL_POSITION_ONLY": "Exploratory small position only; add only on confirmation.",
        "HOLD": "Maintain existing exposure; no fresh entry justified by current evidence.",
        "WATCHLIST": "No position now; wait for the blocking condition to clear.",
        "RECHECK_REQUIRED": "Do not act until data gaps are re-fetched and the setup re-evaluated.",
        "AVOID": "Do not initiate; the setup is not favourable.",
        "STRONG_AVOID": "Do not initiate; multiple unfavourable conditions align.",
        "REDUCE": "Trim existing exposure toward the target weight.",
        "SELL_OR_EXIT": "Exit existing exposure; no technical case to hold.",
    }
    out = {
        "action_band": bands.get(state, "No action guidance available."),
        "price_levels_source": "indicators.risk (script output — do not fabricate)",
        "stop_suggested": risk.get("stop_suggested"),
        "target_suggested": risk.get("target_suggested"),
        "rr_ratio": risk.get("rr_ratio"),
    }
    va = _valuation_analysis(valuation)
    if va and va.get("valuation_range") is not None:
        out["valuation_range"] = va["valuation_range"]
        out["margin_of_safety_pct"] = va.get("margin_of_safety_pct")
        if horizon and "long" in str(horizon).lower():
            out["preferred_guidance"] = "valuation_range"
    return out


def _re_evaluation_triggers(state: str, indicators: dict) -> list:
    ctx = indicators.get("context") or {}
    risk = indicators.get("risk") or {}
    ma = indicators.get("ma") or {}
    out = ["new earnings / guidance release",
           "re-fetch when as_of is older than 3 trading days"]
    if ctx.get("phase") == "downtrend_decline":
        out.append("close reclaims MA60 or 20-day change turns positive (phase change)")
    else:
        out.append("close breaks below MA60 or the 20-day change turns clearly negative")
    if risk.get("stop_suggested") is not None:
        out.append(f"close at/below stop {risk['stop_suggested']} invalidates the setup")
    if risk.get("target_suggested") is not None:
        out.append(f"reaching target {risk['target_suggested']} triggers a "
                   f"re-assessment (not an automatic exit)")
    if ma.get("alignment") in _BEARISH_ALIGNMENTS:
        out.append("MA alignment turns non-bearish")
    if state in ("AVOID", "STRONG_AVOID", "WATCHLIST"):
        out.append("evidence of a mean-reversion setup confirmed with stabilization")
    return out


def _is_long_term_horizon(horizon: str) -> bool:
    """True when *horizon* denotes a multi-year / long-term investment horizon."""
    if not horizon:
        return False
    h = str(horizon).lower()
    return "long" in h or "year" in h


def _fundamentals_gate(fundamentals, horizon: str) -> str | None:
    """N-04 acceptance: a long-term BUY_CANDIDATE requires fundamental evidence.

    *fundamentals* is the analyze_stock `fundamentals` payload
    ({data, analysis}) or None. Returns the gate text to show, or None when
    no gate applies. Technical-horizon decisions are untouched — they must
    keep working with fundamentals absent (it is still only decision-support
    for trading, not a long-term conclusion).
    """
    if _is_long_term_horizon(horizon):
        if not fundamentals:
            return ("fundamentals: not fetched — a long-term BUY_CANDIDATE "
                    "requires fundamental evidence")
        analysis = fundamentals.get("analysis") or {}
        if analysis.get("overall") == "insufficient":
            return ("fundamentals: insufficient data — a long-term "
                    "BUY_CANDIDATE requires fundamental evidence")
    return None


def _valuation_gate(valuation, horizon: str) -> str | None:
    """N-05 acceptance: valuation classification can block BUY_CANDIDATE.

    - EXTREME valuation blocks fresh BUY_CANDIDATE in any horizon.
    - Long-term BUY_CANDIDATE is also blocked when valuation is EXPENSIVE or
      INSUFFICIENT_DATA (when a valuation object is supplied).
    """
    va = _valuation_analysis(valuation)
    if not va:
        return None
    cls = va.get("classification")
    if cls == "EXTREME":
        return "valuation: EXTREME — valuation stretched, blocks BUY_CANDIDATE"
    if _is_long_term_horizon(horizon):
        if cls == "INSUFFICIENT_DATA":
            return ("valuation: INSUFFICIENT_DATA — a long-term BUY_CANDIDATE "
                    "requires valuation evidence")
        if cls == "EXPENSIVE":
            return ("valuation: EXPENSIVE — long-term BUY_CANDIDATE blocked "
                    "without margin of safety")
    return None


def _compute_risk_analysis(market: str, code: str = None, indicators: dict = None,
                           score: dict = None, combo=None,
                           data_quality: dict = None,
                           market_rules_obj: dict = None,
                           fundamentals: dict = None, valuation: dict = None,
                           realtime: dict = None, news_summary: dict = None,
                           portfolio: dict = None, policy_context: dict = None,
                           currency: str = None, horizon: str = None):
    """N-06: run the 9-category stock analysis risk classifier (non-fatal)."""
    try:
        try:
            from risk_analysis import analyze_risk as _ar
        except ImportError:
            if not _ensure_reference_modules():
                return None
            from risk_analysis import analyze_risk as _ar
        return _ar(
            market=market,
            code=code,
            indicators=indicators,
            score=score,
            combo=combo,
            data_quality=data_quality,
            market_rules_obj=market_rules_obj,
            fundamentals=fundamentals,
            valuation=valuation,
            realtime=realtime,
            news_summary=news_summary,
            portfolio=portfolio,
            policy_context=policy_context,
            currency=currency,
            horizon=horizon,
        )
    except Exception as e:
        _log(f"[{code or market}] risk_analysis skipped: {e}")
        return None


def _risk_gates(risk_analysis: dict, horizon: str) -> tuple:
    """Return (gates_list, critical_fired, high_blocking_count) from N-06 risk_analysis."""
    if not isinstance(risk_analysis, dict):
        return [], False, 0
    cats = risk_analysis.get("categories") or {}
    gates = []
    critical_cats = [
        c for c, flag in cats.items()
        if isinstance(flag, dict) and flag.get("severity") == "CRITICAL"
    ]
    for c in critical_cats:
        ev = cats[c].get("evidence") or "critical risk"
        gates.append(f"risk: {c}=CRITICAL ({ev}) — blocks entry")

    high_blocking_cats = [
        c for c in ("financial", "business", "policy", "portfolio_concentration", "liquidity")
        if isinstance(cats.get(c), dict) and cats[c].get("severity") == "HIGH"
    ]
    for c in high_blocking_cats:
        ev = cats[c].get("evidence") or "high risk"
        gates.append(f"risk: {c}=HIGH ({ev}) — blocks BUY_CANDIDATE")

    return gates, bool(critical_cats), len(high_blocking_cats)


def _decision_confidence(state: str, data_quality: dict, score: dict, combo,
                         fundamentals: dict = None,
                         valuation: dict = None,
                         risk_analysis: dict = None) -> str:
    """Confidence in *the decision*, lowered by weak data and mixed signals."""
    if data_quality.get("level") == "insufficient":
        return "insufficient_data"
    rank = {"high": 3, "medium": 2, "low": 1}.get(data_quality.get("level"), 1)
    total = (score or {}).get("total")
    if total is not None:
        if total >= 75 or total < 30:
            rank = min(3, rank + 1)     # decisive readings are easier to trust
        elif 45 <= total < 60:
            rank = max(1, rank - 1)     # mid-band scores are ambiguous
    if combo is None:
        rank -= 1
    elif combo.get("combo_score") is not None and total is not None \
            and combo["combo_score"] * (total - 50) < 0:
        rank -= 1                        # combo and score disagree
    fund_impact = ((fundamentals or {}).get("analysis") or {}).get(
        "confidence_impact")
    if fund_impact in ("moderate", "major"):
        rank -= 1                        # no/weak fundamental evidence
    va = _valuation_analysis(valuation)
    if va and (va.get("confidence_impact") in ("moderate", "major")
               or va.get("classification") == "INSUFFICIENT_DATA"):
        rank -= 1                        # missing/abnormal/mismatched valuation
    if isinstance(risk_analysis, dict):
        cats = risk_analysis.get("categories") or {}
        high_blocking = sum(
            1 for c in ("financial", "business", "policy", "portfolio_concentration", "liquidity")
            if isinstance(cats.get(c), dict) and cats[c].get("severity") == "HIGH"
        )
        all_high = sum(
            1 for f in cats.values()
            if isinstance(f, dict) and f.get("severity") == "HIGH"
        )
        if risk_analysis.get("overall_risk_level") == "CRITICAL" or high_blocking >= 1 or all_high >= 2:
            rank -= 1
    return {3: "high", 2: "medium", 1: "low"}.get(max(1, rank), "low")


def _position_cap(weight, max_positions: int = DEFAULT_MAX_POSITIONS):
    """Suggested single-name cap = (1/max_positions) x phase weight, capped by RISK.

    Same sizing law as paper_trader.PaperTrader (validated in P4-4); the
    per-stock risk ceiling comes from score_config.RISK when importable so the
    value is never duplicated here.
    """
    max_per_stock = 0.20
    try:
        from score_config import RISK
        max_per_stock = float(RISK.get("max_per_stock", max_per_stock))
    except Exception:
        pass  # script copied out of the repo: fall back to the documented default
    unit = 1.0 / max(1, int(max_positions))
    return round(min(max_per_stock, unit * float(weight)), 4)


def build_decision(market: str, score: dict, combo, indicators: dict,
                   data_quality: dict, market_rules_obj: dict = None,
                   horizon: str = None, fundamentals: dict = None,
                   valuation: dict = None, portfolio: dict = None,
                   risk_analysis: dict = None, news_summary: dict = None,
                   policy_context: dict = None, code: str = None,
                   realtime: dict = None) -> dict:
    """Map technical evidence to a decision-support state (N-02).

    Only demotes: a buy-grade setup needs the score, the combo signal *and*
    clear hard gates. Every state carries supporting/opposing evidence, key
    risks, a re-evaluation trigger list and the fixed disclaimer. N-04/N-05/N-06:
    when *fundamentals*, *valuation*, or *risk_analysis* are supplied (or
    computed), their grades/classification/risk severity affect confidence and
    can block BUY_CANDIDATE.
    """
    market_rules_obj = market_rules_obj or market_rules(market)
    horizon = horizon or DEFAULT_TECHNICAL_HORIZON
    if risk_analysis is None:
        risk_analysis = _compute_risk_analysis(
            market=market,
            code=code,
            indicators=indicators,
            score=score,
            combo=combo,
            data_quality=data_quality,
            market_rules_obj=market_rules_obj,
            fundamentals=fundamentals,
            valuation=valuation,
            realtime=realtime,
            news_summary=news_summary,
            portfolio=portfolio,
            policy_context=policy_context,
            currency=market_rules_obj.get("currency"),
            horizon=horizon,
        )
    ctx = indicators.get("context") or {}
    ma = indicators.get("ma") or {}
    risk = indicators.get("risk") or {}
    tradability = indicators.get("tradability") or {}

    total = (score or {}).get("total")
    alignment = ma.get("alignment", "consolidation")
    phase = ctx.get("phase")
    limit_status = tradability.get("limit_status")
    rsi_max = _max_rsi(indicators.get("rsi") or {})
    bias_ma5 = (indicators.get("bias") or {}).get("bias_ma5")
    rr = risk.get("rr_ratio")

    gates = _decision_gates(market, score, combo, indicators, market_rules_obj)
    combo_ok = bool(combo and not combo.get("gate_blocked")
                    and combo.get("combo_score") is not None)
    bullish = alignment in _BULLISH_ALIGNMENTS
    bearish = alignment in _BEARISH_ALIGNMENTS
    downtrend = phase == "downtrend_decline"
    overbought = (rsi_max is not None
                  and rsi_max > DECISION_HARD_RULES["rsi_overbought"])
    overextended = (bias_ma5 is not None
                    and bias_ma5 > DECISION_HARD_RULES["bias_ma5_max_pct"])
    blocked_buy = downtrend or overbought or overextended or (rr is not None and rr < 1.5)

    if data_quality.get("level") == "insufficient":
        state = "RECHECK_REQUIRED"
    elif limit_status == "limit_up":
        state = "WATCHLIST"       # setup may be fine, but it cannot be executed today
    elif downtrend:
        state = "SMALL_POSITION_ONLY" if combo_ok else "AVOID"
    elif blocked_buy:
        state = "AVOID" if bearish else "WATCHLIST"
    elif total is None:
        state = "RECHECK_REQUIRED"
    elif total >= 60 and bullish and combo_ok:
        state = "BUY_CANDIDATE"
    elif total >= 60 and bullish:
        state = "SMALL_POSITION_ONLY"
    elif total >= 45:
        state = "WATCHLIST"
    elif bearish:
        state = "SELL_OR_EXIT"
    else:
        state = "AVOID"

    if state == "AVOID" and total is not None and total < 30 and bearish:
        state = "STRONG_AVOID"

    # N-04: long-term BUY_CANDIDATE needs fundamental evidence — demote only
    # the candidate state; every other state already errs conservative.
    fund_gate = _fundamentals_gate(fundamentals, horizon)
    if fund_gate:
        if fund_gate not in gates:
            gates.append(fund_gate)
        if state == "BUY_CANDIDATE":
            state = "WATCHLIST"

    # N-05: valuation classification can block BUY_CANDIDATE (EXTREME in any
    # horizon; EXPENSIVE or INSUFFICIENT_DATA in long-term mode).
    long_term = _is_long_term_horizon(horizon)
    val_gate = _valuation_gate(valuation, horizon)
    if val_gate:
        if val_gate not in gates:
            gates.append(val_gate)
        if state == "BUY_CANDIDATE":
            va = _valuation_analysis(valuation)
            state = ("AVOID" if long_term and va and va.get("classification") == "EXTREME"
                     else "WATCHLIST")

    # N-06: analytical risk classification gates (CRITICAL blocks entry;
    # HIGH in financial/business/policy/concentration/liquidity blocks BUY_CANDIDATE).
    crit_fired = False
    high_cnt = 0
    if isinstance(risk_analysis, dict):
        if risk_analysis.get("overall_risk_level") == "INSUFFICIENT_DATA":
            state = "RECHECK_REQUIRED"
            gates.append("risk: INSUFFICIENT_DATA — cannot assess risk without evidence")
        else:
            rgates, crit_fired, high_cnt = _risk_gates(risk_analysis, horizon)
            for rg in rgates:
                if rg not in gates:
                    gates.append(rg)
            if crit_fired:
                if state in ("BUY_CANDIDATE", "SMALL_POSITION_ONLY"):
                    state = "AVOID"
            elif high_cnt > 0:
                if state == "BUY_CANDIDATE":
                    state = "AVOID" if (long_term and high_cnt >= 2) else "WATCHLIST"

    # N-10 Long-Term Exception: technical weakness alone (downtrend/bearish MA/
    # low technical score) must not force AVOID/STRONG_AVOID/SELL_OR_EXIT when
    # fundamental quality and valuation support a long-term thesis without
    # critical/high non-technical risks.
    ra_cats = (risk_analysis.get("categories") or {}) if isinstance(risk_analysis, dict) else {}
    non_tech_crit = any(
        c != "technical" and isinstance(f, dict) and f.get("severity") == "CRITICAL"
        for c, f in ra_cats.items()
    )
    if long_term and state in ("AVOID", "STRONG_AVOID", "SELL_OR_EXIT") \
            and not non_tech_crit and high_cnt == 0:
        fund_overall = ((fundamentals or {}).get("analysis") or {}).get("overall")
        va = _valuation_analysis(valuation)
        val_cls = va.get("classification") if va else None
        if fund_overall in ("strong", "ok") and (
            va is None or val_cls not in ("EXPENSIVE", "EXTREME", "INSUFFICIENT_DATA")
        ):
            if fund_overall == "strong" and val_cls == "LOW" \
                    and not overbought and not overextended:
                state = "SMALL_POSITION_ONLY"
            else:
                state = "WATCHLIST"

    if state not in DECISION_STATES:  # defensive: never emit an unknown state
        state = "RECHECK_REQUIRED"

    return _decision_payload(market, state, horizon, score, combo, indicators,
                             data_quality, market_rules_obj, gates,
                             fundamentals, valuation, risk_analysis, portfolio)


def _decision_payload(market, state, horizon, score, combo, indicators,
                      data_quality, market_rules_obj, gates,
                      fundamentals=None, valuation=None,
                      risk_analysis=None, portfolio=None) -> dict:
    """Assemble the decision object (kept separate for readability)."""
    risk = indicators.get("risk") or {}
    confidence = _decision_confidence(state, data_quality, score, combo,
                                      fundamentals, valuation, risk_analysis)
    warning = None
    if data_quality.get("confidence_impact") in ("moderate", "major"):
        warning = ("data quality " + data_quality["level"] + ": "
                   + "; ".join(data_quality.get("caveats") or []))
    fund_impact = ((fundamentals or {}).get("analysis") or {}).get(
        "confidence_impact")
    if fund_impact == "major":
        warning = (warning + "; " if warning else "")
        warning += ("fundamentals unavailable: long-term conclusions are not "
                    "supported")
    va = _valuation_analysis(valuation)
    if va:
        if va.get("classification") == "INSUFFICIENT_DATA" \
                or va.get("confidence_impact") == "major":
            warning = (warning + "; " if warning else "")
            warning += ("valuation unavailable (INSUFFICIENT_DATA): valuation "
                        "conclusions are not supported")
        elif va.get("confidence_impact") == "moderate" and va.get("warnings"):
            warning = (warning + "; " if warning else "")
            warning += "valuation caveat: " + "; ".join(va["warnings"][:2])
    if isinstance(risk_analysis, dict) and risk_analysis.get("overall_risk_level") in ("CRITICAL", "INSUFFICIENT_DATA"):
        rnote = risk_analysis.get("decision_gate") or "risk assessment insufficient data"
        warning = (warning + "; " if warning else "") + rnote

    key_risks = None
    if isinstance(risk_analysis, dict):
        try:
            from risk_analysis import to_decision_key_risks
            key_risks = to_decision_key_risks(risk_analysis, valuation=valuation)
        except Exception:
            key_risks = None
    if key_risks is None:
        key_risks = _key_risks(market, indicators, market_rules_obj, data_quality, valuation)

    risk_summary = None
    if isinstance(risk_analysis, dict):
        risk_summary = {
            "overall_risk_level": risk_analysis.get("overall_risk_level"),
            "max_severity": risk_analysis.get("max_severity"),
            "weighted_score": risk_analysis.get("weighted_score"),
            "confidence_impact": risk_analysis.get("confidence_impact"),
            "insufficient_categories": list(risk_analysis.get("insufficient_categories") or []),
            "data_warnings": list(risk_analysis.get("data_warnings") or []),
            "categories": risk_analysis.get("categories") or {},
        }

    position_size = None
    if state in ("BUY_CANDIDATE", "SMALL_POSITION_ONLY"):
        weight = (combo or {}).get("weight")
        cap = _position_cap(weight) if weight else 0.10
        position_size = {
            "suggested_max_weight": cap,
            "basis": (f"(1/{DEFAULT_MAX_POSITIONS}) x combo phase weight {weight}, "
                      f"capped by score_config.RISK.max_per_stock" if weight
                      else "combo unavailable — conservative default"),
            "note": ("cap only; actual size must also respect portfolio "
                     "concentration limits"),
        }

    long_term = _is_long_term_horizon(horizon)
    intent_str = "long_term" if long_term else "technical"
    horizon_assumption = (
        f"Horizon assumed to be {horizon} (long-term investment mode: fundamental "
        f"quality, valuation, and risk dominate; technicals serve as entry timing reference)."
        if long_term else
        f"Horizon assumed to be {horizon} (technical mode)."
    )
    if isinstance(portfolio, dict):
        assumptions = [
            horizon_assumption,
            "Portfolio context supplied: concentration and exposure limits are "
            "evaluated alongside technical setup; position cap reflects portfolio ceilings.",
            "Fundamentals and full valuation are not part of this decision; a "
            "long-term investment conclusion requires them and may not be "
            "derived from this technical state alone.",
        ]
    else:
        assumptions = [
            horizon_assumption,
            "No portfolio supplied: the state is expressed from a fresh-entry "
            "perspective; holders should map AVOID/HOLD/REDUCE/SELL_OR_EXIT "
            "through the portfolio workflow.",
            "Fundamentals and full valuation are not part of this decision; a "
            "long-term investment conclusion requires them and may not be "
            "derived from this technical state alone.",
        ]

    return {
        "state": state,
        "horizon": horizon,
        "intent": intent_str,
        "confidence": confidence,
        "supporting_evidence": _supporting_evidence(score, combo, indicators, valuation),
        "opposing_evidence": _opposing_evidence(score, combo, indicators, gates, valuation),
        "key_risks": key_risks,
        "risk_analysis": risk_summary,
        "hard_gates": gates,
        "suggested_action_range": _suggested_action_range(state, risk, valuation, horizon),
        "position_size_suggestion": position_size,
        "re_evaluation_triggers": _re_evaluation_triggers(state, indicators),
        "data_quality_warning": warning,
        "assumptions": assumptions,
        "market_rules": market_rules_obj,
        "disclaimer": DECISION_DISCLAIMER,
    }


# ============================================================
# SECTION 4.7: Structured Error Contract (N-01)
# ============================================================
#
# Every failure is reported as {code, message, retryable} so a caller can
# decide whether to retry, ask the user, or continue with other tickers.

ERROR_CODES = (
    "INVALID_TICKER", "UNSUPPORTED_MARKET", "DATA_SOURCE_UNAVAILABLE",
    "DATA_NOT_FOUND", "MISSING_REQUIRED_INPUT", "INSUFFICIENT_HISTORY",
    "RATE_LIMITED", "CALCULATION_ERROR", "VALIDATION_FAILED", "TIMEOUT",
    "UNKNOWN_ERROR",
)

# (substring in the lowercased message, error code) — first match wins.
_ERROR_HINTS = (
    ("cannot classify stock code", "INVALID_TICKER"),
    ("unknown_market", "UNSUPPORTED_MARKET"),
    ("all data sources failed", "DATA_SOURCE_UNAVAILABLE"),
    ("not set", "DATA_SOURCE_UNAVAILABLE"),
    ("returned no data", "DATA_NOT_FOUND"),
    ("insufficient", "INSUFFICIENT_HISTORY"),
    ("no required input", "MISSING_REQUIRED_INPUT"),
    ("required", "MISSING_REQUIRED_INPUT"),
    ("429", "RATE_LIMITED"),
    ("rate limit", "RATE_LIMITED"),
    ("too many requests", "RATE_LIMITED"),
    ("timed out", "TIMEOUT"),
    ("timeout", "TIMEOUT"),
    ("validation", "VALIDATION_FAILED"),
    ("calculation", "CALCULATION_ERROR"),
)

# Retryability: transient conditions are retryable, bad input is not.
_RETRYABLE = {
    "INVALID_TICKER": False,
    "UNSUPPORTED_MARKET": False,
    "DATA_SOURCE_UNAVAILABLE": True,
    "DATA_NOT_FOUND": False,
    "MISSING_REQUIRED_INPUT": False,
    "INSUFFICIENT_HISTORY": False,
    "RATE_LIMITED": True,
    "CALCULATION_ERROR": False,
    "VALIDATION_FAILED": False,
    "TIMEOUT": True,
    "UNKNOWN_ERROR": True,
}


def error_payload(code, exc: Exception = None, message: str = None) -> dict:
    """Build the {code, message, retryable} error object for one failure.

    ``error``/``type`` are kept alongside for backwards compatibility with the
    pre-N-01 envelope documented in README.
    """
    exc = exc if exc is not None else Exception(message or "unknown error")
    text = message or f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    err_code = "UNKNOWN_ERROR"
    for hint, mapped in _ERROR_HINTS:
        if hint in lowered:
            err_code = mapped
            break
    if err_code == "UNKNOWN_ERROR" and isinstance(exc, TimeoutError):
        err_code = "TIMEOUT"
    if err_code == "UNKNOWN_ERROR" and isinstance(exc, ValueError):
        err_code = "VALIDATION_FAILED"
    return {
        "code": code,
        "error": text,
        "type": type(exc).__name__,
        "message": text,
        "error_code": err_code,
        "retryable": _RETRYABLE.get(err_code, True),
    }


def envelope_status(total_requested: int, total_success: int) -> tuple:
    """(success, status) for the run envelope: success / partial / failure / no_data."""
    if total_requested <= 0:
        return False, "no_data"
    if total_success == total_requested:
        return True, "success"
    if total_success > 0:
        return False, "partial"
    return False, "failure"


# ============================================================
# SECTION 5: Main Orchestrator
# ============================================================

def _has_cjk(text: str) -> bool:
    """True if the string contains CJK Unified Ideographs (i.e. looks like a Chinese name)."""
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _resolve_cn_name_akshare(name: str):
    """Resolve a Chinese company name to an A-share code via akshare's free code-name table.

    Independent of the THS key: exact match first, then a substring match only when
    it resolves to exactly one candidate (ambiguous matches are refused, not guessed).
    Returns (code, matched_name) or None. Best-effort: logs and returns None on any
    failure, never raises.
    """
    try:
        import akshare as ak
        df = ak.stock_info_a_code_name()
        if df is None or df.empty:
            _log(f"[{name}] akshare code-name table empty")
            return None
        table = {}
        for _, r in df.iterrows():
            nm = str(r.get("name", "")).strip()
            cd = str(r.get("code", "")).strip()
            if nm and cd:
                table[nm] = cd
        if name in table:
            return table[name], name
        partial = {nm: cd for nm, cd in table.items() if name in nm}
        if len(partial) == 1:
            nm, cd = next(iter(partial.items()))
            return cd, nm
        if len(partial) > 1:
            _log(f"[{name}] akshare name table ambiguous: {len(partial)} hits, refusing to guess")
        return None
    except Exception as e:
        _log(f"[{name}] akshare code-name table lookup failed: {type(e).__name__}: {e}")
        return None


def _ensure_reference_modules() -> bool:
    """Make sibling harness modules (signal_combo / mr_signal / score_config) importable
    even when this script is copied alone out of references/ (e.g. to /tmp per SKILL.md STEP 2).

    Probe order (first dir containing signal_combo.py wins, inserted at the front of
    sys.path):
      1. $SDF_REFERENCES_DIR (explicit override)
      2. directory of this script (normal in-repo case)
      3. <script_dir>/references
      4. <cwd>/references
      5. walk up from cwd checking each level's references/ (nested workspaces)
    Returns True when signal_combo.py was located and made importable.
    """
    try:
        import signal_combo  # noqa: F401
        return True  # already importable (in-repo or previously probed)
    except ImportError:
        pass
    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("SDF_REFERENCES_DIR"),
        script_dir,
        os.path.join(script_dir, "references"),
        os.path.join(os.getcwd(), "references"),
    ]
    probe = os.getcwd()
    for _ in range(4):
        candidates.append(os.path.join(probe, "references"))
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    for d in candidates:
        if d and os.path.isfile(os.path.join(d, "signal_combo.py")):
            if d not in sys.path:
                sys.path.insert(0, d)
            _log(f"harness module signal_combo.py located at {d}")
            return True
    return False


_CODE_NAME_TABLE = {"loaded": False, "by_code": None}


def _resolve_code_name_akshare(code: str):
    """Reverse of `_resolve_cn_name_akshare`: A-share code -> Chinese name.

    O-3 backfill source of last resort (after the THS ticker search): the free
    akshare code-name table, fetched once per process and cached. A failed
    fetch poisons the cache for the whole run on purpose — the table endpoint
    can hang ~35s on networks where EastMoney is unreachable, and retrying it
    per stock would multiply that; a degraded (code-like) name is cosmetically
    wrong but not fatal. Best-effort: returns None on any failure, never raises.
    """
    if not _check_source("akshare"):
        return None
    if not _CODE_NAME_TABLE["loaded"]:
        try:
            import akshare as ak
            df = ak.stock_info_a_code_name()
            table = {}
            if df is not None and not df.empty:
                for _, r in df.iterrows():
                    nm = str(r.get("name", "")).strip()
                    cd = str(r.get("code", "")).strip()
                    if nm and cd:
                        table[cd] = nm
            _CODE_NAME_TABLE["by_code"] = table or None
        except Exception as e:
            _log(f"[{code}] akshare code-name table unavailable: "
                 f"{type(e).__name__}: {str(e)[:120]}")
            _CODE_NAME_TABLE["by_code"] = None
        _CODE_NAME_TABLE["loaded"] = True
    return (_CODE_NAME_TABLE["by_code"] or {}).get(str(code or "").strip())


def _clean_cjk_name(name):
    """Collapse whitespace inside CJK display names (qt.gtimg sometimes emits '苏 泊 尔')."""
    if not name:
        return name
    n = str(name).strip()
    if any("\u4e00" <= ch <= "\u9fff" for ch in n):
        n = "".join(n.split())
    return n


def _unified_realtime_name(name, code, display, market):
    """O-3: unify record/realtime names to the resolved Chinese display name.

    Real names pass through (Chinese or English — only whitespace inside CJK is
    collapsed). A missing or code-like name ('002032', e.g. the THS price
    snapshot carries no name and its valuation supplement 429'd) is treated as
    degraded and backfilled: THS ticker search (fast, key-gated) -> akshare
    code-name table (free, cached, best-effort) -> display/code as-is.
    """
    n = _clean_cjk_name(name)
    code_s = str(code or "").strip()
    disp_s = str(display or "").strip()
    if n and n not in (code_s, disp_s) and n.upper() != code_s.upper():
        return n
    if market == "cn_a":
        if _ths_api_key():
            try:
                exact = [h for h in _search_fuyao(code_s) or []
                         if str(h.get("thscode", "")).rsplit(".", 1)[0] == code_s
                         or str(h.get("ticker", "")) == code_s]
                if exact and exact[0].get("name"):
                    cleaned = _clean_cjk_name(exact[0]["name"])
                    if cleaned:
                        return cleaned
            except Exception as e:
                _log(f"[{code_s}] THS name backfill failed: "
                     f"{type(e).__name__}: {str(e)[:120]}")
        resolved = _resolve_code_name_akshare(code_s)
        if resolved:
            return _clean_cjk_name(resolved)
    return n or disp_s or code_s


def _compute_portfolio_context(portfolio: dict, results_or_result, fx_rates: dict = None):
    """N-07: compute user_portfolio analysis (non-fatal)."""
    if not isinstance(portfolio, dict) or not portfolio:
        return None
    try:
        try:
            from portfolio_analysis import analyze_user_portfolio as _aup
        except ImportError:
            if not _ensure_reference_modules():
                return None
            from portfolio_analysis import analyze_user_portfolio as _aup
        items = results_or_result if isinstance(results_or_result, list) else [results_or_result]
        quotes = {}
        for r in items:
            if not isinstance(r, dict) or not r.get("code"):
                continue
            rt = r.get("realtime") or {}
            ind = r.get("indicators") or {}
            vm = (((r.get("valuation") or {}).get("data") or {}).get("metrics") or {})
            ra = r.get("risk_analysis") or {}
            quotes[r["code"]] = {
                "price": rt.get("price"),
                "currency": r.get("currency"),
                "dividend_yield_pct": vm.get("dividend_yield_pct"),
                "ann_vol_pct": (ind.get("risk") or {}).get("ann_vol_pct"),
                "risk_level": ra.get("overall_risk_level"),
            }
        return _aup(portfolio, quotes=quotes, fx_rates=fx_rates)
    except Exception as e:
        _log(f"portfolio_analysis skipped: {e}")
        return None


def _compute_portfolio_fit(stock_result: dict, user_portfolio_or_raw: dict,
                           fx_rates: dict = None):
    """N-07: assess single-stock fit within user portfolio (non-fatal)."""
    if not isinstance(user_portfolio_or_raw, dict) or not user_portfolio_or_raw:
        return None
    try:
        try:
            from portfolio_analysis import assess_portfolio_fit as _apf
        except ImportError:
            if not _ensure_reference_modules():
                return None
            from portfolio_analysis import assess_portfolio_fit as _apf
        return _apf(stock_result, user_portfolio_or_raw, fx_rates=fx_rates)
    except Exception as e:
        _log(f"[{stock_result.get('code', '?')}] portfolio_fit skipped: {e}")
        return None


def _compute_thesis_review(stock_result: dict, thesis: dict = None,
                           thesis_db: str = None):
    """N-08: review an investment thesis against current analysis evidence (non-fatal)."""
    if thesis is None and not thesis_db:
        return None
    try:
        try:
            from investment_thesis import review_thesis as _rt, normalize_thesis as _nt
            from store import Store as _Store
        except ImportError:
            if not _ensure_reference_modules():
                return None
            from investment_thesis import review_thesis as _rt, normalize_thesis as _nt
            from store import Store as _Store

        code = str(stock_result.get("code") or "").strip()
        canon = _Store._canonical_thesis_key(code)

        if thesis_db:
            with _Store(thesis_db) as st:
                target = None
                if isinstance(thesis, dict) and thesis:
                    cand = _nt(thesis)
                    if cand["ticker"] == canon:
                        target = st.save_thesis(cand)
                if target is None:
                    target = st.get_thesis(code) or st.get_thesis(canon)
                if target is None:
                    return None
                return _rt(target, stock_result=stock_result, store=st)

        if isinstance(thesis, dict) and thesis:
            t_in = dict(thesis)
            t_in.setdefault("ticker", code)
            cand = _nt(t_in)
            if cand["ticker"] != canon:
                return None
            return _rt(cand, stock_result=stock_result)
        return None
    except Exception as e:
        _log(f"[{stock_result.get('code', '?')}] thesis_review skipped: {e}")
        return None


def _render_report_markdown(payload: dict, lang: str = "en",
                            mode: str = "auto"):
    """N-09: render deterministic Markdown report from structured payload (non-fatal)."""
    try:
        try:
            from report_generator import render_report as _rr
        except ImportError:
            if not _ensure_reference_modules():
                return None
            from report_generator import render_report as _rr
        return _rr(payload, lang=lang, mode=mode)
    except Exception as e:
        _log(f"report_generator skipped: {e}")
        return None


def analyze_stock(code: str, days: int = 120, fetch_news: bool = False,
                  fetch_fundamentals: bool = False,
                  fetch_valuation: bool = False,
                  portfolio: dict = None,
                  fx_rates: dict = None,
                  thesis: dict = None,
                  thesis_db: str = None,
                  include_report: bool = False,
                  report_lang: str = "en") -> dict:
    """Full analysis pipeline for a single stock."""
    market, normalized, display = classify_stock(code)

    # Chinese company name parsing: prioritize THS official ticker search for disambiguation
    # (requires HITHINK_FINANCE_API_KEY). Transient 429/5xx/network errors are retried
    # inside _fuyao_get; on final failure fall back to the free akshare code-name table
    # so a plain Chinese name still resolves.
    if market == "unknown" and _ths_api_key():
        try:
            hits = _search_fuyao(code)
            a_share = [h for h in hits if h.get("market") == "A-share" or str(h.get("thscode", "")).endswith((".SH", ".SZ", ".BJ"))]
            if a_share:
                thscode = a_share[0]["thscode"]
                normalized = thscode.rsplit(".", 1)[0]
                market = "cn_a"
                display = normalized
                _log(f"[{code}] THS Official API parsed as {thscode} ({a_share[0].get('name', '')})")
        except Exception as e:
            _log(f"[{code}] THS Official API ticker search failure: {e}")

    # Fallback: resolve Chinese company names via akshare's free code-name table
    # (works even without any API key configured).
    if market == "unknown" and _has_cjk(code):
        resolved = _resolve_cn_name_akshare(code)
        if resolved:
            normalized, display = resolved
            market = "cn_a"
            _log(f"[{code}] Resolved via akshare A-share name table: {normalized} ({display})")

    if market == "unknown":
        raise ValueError(f"Cannot classify stock code: {code}")

    # Fetch data with graceful degradation
    if market == "cn_a":
        raw = fetch_cn_a(normalized, days)
    elif market == "cn_hk":
        raw = fetch_hk(normalized, days)
    else:
        raw = fetch_us(normalized, days)

    # O-3: unify record + realtime names to the resolved Chinese display name
    # (the THS price snapshot carries no name, so a failed valuation supplement
    # used to leave realtime.name as the bare code)
    unified_name = _unified_realtime_name(
        (raw.get("realtime") or {}).get("name") or raw.get("name"),
        normalized, display, market)
    raw["name"] = unified_name
    if raw.get("realtime"):
        raw["realtime"]["name"] = unified_name

    ohlcv = raw["ohlcv"]
    if not ohlcv or len(ohlcv) < 10:
        raise ValueError(f"Insufficient data for {code}: only {len(ohlcv)} bars")

    # Date alignment: closes/volumes/recent_bars must be derived from the same valid bar sequence.
    # Previously compressing close and volume separately caused indicator windows to span non-consecutive trading days,
    # and misaligned dates between indicators and recent_bars.
    valid_bars = [b for b in ohlcv if b.get("close") is not None]
    closes = [b["close"] for b in valid_bars]
    volumes = [b.get("volume") for b in valid_bars]

    if len(closes) < 10:
        raise ValueError(f"Insufficient valid close prices for {code}")

    # Calculate all indicators
    ma = calc_ma(closes, [5, 10, 20, 60])
    macd = calc_macd(closes)
    rsi = calc_rsi(closes, [6, 12, 24])
    # O-2: today's still-forming bar must be pro-rated before vol_ratio
    # (backtest path in compute_signal_from_ohlcv deliberately stays unadjusted)
    _, session_frac = _last_bar_partial(
        market, valid_bars[-1].get("date") if valid_bars else None)
    vol = calc_volume_analysis(volumes, closes,
                               session_elapsed_frac=session_frac)
    bias = calc_bias(closes, ma)
    support = calc_support(closes, ma)
    # Phase/position context: separates uptrend pullback from downtrend decline,
    # so "rallied recently then pulled back" is NOT auto-labeled oversold
    context = calc_pullback_context(closes, ma)
    # Volatility-aware stop/target with R:R (ATR-based, feeds buy gate)
    risk = calc_risk_levels(valid_bars, closes, ma)
    # A-share micro structure: limit status (affects buy executability) + upcoming unlock events (best-effort)
    tradability = calc_tradability(raw.get("realtime", {}), normalized, raw.get("name", ""))
    _LAST_UNLOCK_STATUS.pop(normalized, None)
    unlocks = fetch_upcoming_unlocks(normalized, 60) if market == "cn_a" else []
    unlock_pct_30d = None
    today_str = datetime.now().strftime("%Y-%m-%d")
    horizon30 = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    for u in unlocks:
        if today_str <= u["date"] <= horizon30 and u.get("pct_of_float") is not None:
            unlock_pct_30d = max(unlock_pct_30d or 0.0, u["pct_of_float"])
    if unlock_pct_30d is None and _LAST_UNLOCK_STATUS.get(normalized) == "verified_zero":
        unlock_pct_30d = 0.0
    unlock_gate_status = "active" if unlock_pct_30d is not None else "not_enabled"
    # Relative strength vs market benchmark (non-fatal if benchmark unavailable)
    try:
        bench = _benchmark_closes(market)
    except Exception as e:
        _log(f"[{code}] benchmark fetch failed: {e}")
        bench = None
    rs = calc_relative_strength(market, closes, bench)
    # Feed RS, R:R, tradability, unlocks into scoring context (buy gates)
    context["rs_60d"] = rs.get("rs_60d")
    context["rr_ratio"] = risk.get("rr_ratio")
    context["limit_status"] = tradability.get("limit_status")
    context["unlock_pct_30d"] = unlock_pct_30d
    context["unlock_gate_status"] = unlock_gate_status
    score = calc_trend_score(ma, macd, rsi, vol, bias, support, context)

    # P4-2: phase-aware combo signal — switches primary driver by market phase
    # (uptrend: comp_vol / range: comp_vol / downtrend: mr_score), hard gates per
    # the P4-1 division-of-labour table. Non-fatal: a combo failure never blocks
    # the rest of the analysis. Lazy import avoids a circular dependency
    # (signal_combo imports calc_ma / calc_pullback_context from this module).
    combo = None
    try:
        try:
            from signal_combo import compute_combo_signal
        except ImportError:
            # Script copied alone out of references/ (e.g. to /tmp): probe for the
            # sibling harness modules before giving up (combo degrades gracefully).
            if not _ensure_reference_modules():
                _log(f"[{code}] combo signal skipped: signal_combo not found "
                     f"(set SDF_REFERENCES_DIR to the references/ dir to enable)")
                raise
            from signal_combo import compute_combo_signal
        mom_scores = [None] * len(valid_bars)
        mom_scores[-1] = score.get("total") if score else None
        combo = compute_combo_signal(valid_bars, mom_scores=mom_scores,
                                     bench_closes=bench)
    except Exception as e:
        _log(f"[{code}] combo signal failed: {e}")

    # News search (optional) - structured: dates + time-decayed sentiment
    news = []
    news_summary = None
    if fetch_news:
        stock_name = raw.get("name", display)
        news = search_news(stock_name, display, market=market)
        news_summary = analyze_news_sentiment(news)

    # N-04: fundamentals layer — non-fatal, off by default (adds network
    # calls; callers that need long-term evidence pass fundamentals=True).
    fundamentals = None
    if fetch_fundamentals:
        try:
            try:
                from fundamentals import fetch_fundamentals as _ff, \
                    analyze_fundamentals as _fa
            except ImportError:
                if not _ensure_reference_modules():
                    raise
                from fundamentals import fetch_fundamentals as _ff, \
                    analyze_fundamentals as _fa
            fdata = _ff(market, normalized, enrich_missing=True)
            fundamentals = {"data": fdata,
                            "analysis": _fa(fdata) if fdata else None}
        except Exception as e:
            _log(f"[{code}] fundamentals skipped: {e}")
            fundamentals = None

    # N-05: full valuation workflow — always analyzes available local realtime +
    # fundamental metrics with zero extra network calls; fetch_valuation=True
    # additionally queries remote enrichment (EV/EBITDA, PS, PCF, historical).
    valuation = None
    try:
        try:
            from valuation import fetch_valuation as _fv, \
                analyze_valuation as _av
        except ImportError:
            if not _ensure_reference_modules():
                raise
            from valuation import fetch_valuation as _fv, \
                analyze_valuation as _av
        vdata = _fv(market, normalized, realtime=raw.get("realtime", {}),
                    fundamentals=fundamentals,
                    as_of=valid_bars[-1].get("date"),
                    fetch_extra=fetch_valuation)
        valuation = {"data": vdata,
                     "analysis": _av(vdata, fundamentals=fundamentals) if vdata else None}
    except Exception as e:
        _log(f"[{code}] valuation skipped: {e}")
        valuation = None

    result = {
        "code": display,
        "market": market,
        "name": raw.get("name", display),
        "currency": raw.get("currency") or market_currency(market),
        "data_source": raw.get("source", "unknown"),
        "fetch_errors": raw.get("errors", []),
        "realtime": raw.get("realtime", {}),
        "indicators": {
            "ma": ma,
            "macd": macd,
            "rsi": rsi,
            "volume": vol,
            "bias": bias,
            "support": support,
            "context": context,
            "risk": risk,
            "relative_strength": rs,
            "tradability": tradability,
        },
        "events": {"upcoming_unlocks": unlocks, "unlock_pct_30d": unlock_pct_30d,
                "unlock_gate_status": unlock_gate_status},
        "trend_score": score,
        "combo": combo,
        "fundamentals": fundamentals,
        "valuation": valuation,
        "recent_bars": valid_bars[-10:],  # same sequence as indicators input, dates strictly aligned
        "as_of": valid_bars[-1].get("date"),  # Indicator calculation cutoff date
        "adjustment": raw.get("adjustment", "unknown"),
        "total_bars": len(ohlcv),
        "fetch_time": datetime.now().isoformat(),
    }
    # N-01: data-quality contract + N-02/N-03: decision state and market rules.
    # Both are derived from the technical result only — no invented inputs.
    result["market_rules"] = raw.get("market_rules") or market_rules(market)
    result["data_quality"] = assess_data_quality(result, market)
    decision_view = dict(result["indicators"])
    decision_view["events"] = result["events"]
    decision_view["risk"] = risk

    # N-07: if user holdings are supplied, resolve weights/FX before risk & decision.
    user_pf_report = _compute_portfolio_context(portfolio, result, fx_rates=fx_rates)
    risk_portfolio_input = user_pf_report if user_pf_report is not None else portfolio

    risk_report = _compute_risk_analysis(
        market=market,
        code=display,
        indicators=decision_view,
        score=score,
        combo=combo,
        data_quality=result["data_quality"],
        market_rules_obj=result["market_rules"],
        fundamentals=fundamentals,
        valuation=valuation,
        realtime=result["realtime"],
        news_summary=news_summary,
        portfolio=risk_portfolio_input,
        currency=result["currency"],
    )
    result["risk_analysis"] = risk_report
    result["decision"] = build_decision(
        market, score, combo, decision_view, result["data_quality"],
        market_rules_obj=result["market_rules"],
        fundamentals=fundamentals,
        valuation=valuation,
        portfolio=risk_portfolio_input,
        risk_analysis=risk_report,
        news_summary=news_summary,
        code=display,
        realtime=result["realtime"])

    if user_pf_report is not None:
        result["user_portfolio"] = user_pf_report
        fit = _compute_portfolio_fit(result, user_pf_report, fx_rates=fx_rates)
        if fit is not None:
            result["portfolio_fit"] = fit
            pos_sug = result["decision"].get("position_size_suggestion")
            if isinstance(pos_sug, dict) and fit.get("suggested_max_position") is not None:
                fit_cap = float(fit["suggested_max_position"])
                if fit_cap < float(pos_sug.get("suggested_max_weight", fit_cap)):
                    pos_sug["suggested_max_weight"] = fit_cap
                    pos_sug["basis"] += f"; capped to {fit_cap:.1%} by portfolio headroom"
    else:
        result["user_portfolio"] = None
        result["portfolio_fit"] = None

    if news:
        result["news"] = news
    if news_summary is not None:
        result["news_summary"] = news_summary
    result["thesis_review"] = _compute_thesis_review(
        result, thesis=thesis, thesis_db=thesis_db)
    if include_report:
        result["report_markdown"] = _render_report_markdown(
            result, lang=report_lang, mode="stock")
    return result


# ============================================================
# SECTION 6: Backtesting Framework (P3 - Score Validation & Calibration)
# ============================================================

_MIN_BARS_FOR_INDICATORS = 61
_SCORE_BUCKETS = [(0, 30, "0-30"), (30, 45, "30-45"), (45, 60, "45-60"),
                  (60, 75, "60-75"), (75, 200, "75+")]


def _forward_return(closes: list, idx: int, n: int):
    """Forward n-bar return from index idx (pct). None if insufficient future data."""
    if idx + n >= len(closes) or not closes[idx] or closes[idx] <= 0:
        return None
    future = closes[idx + n]
    return round((future / closes[idx] - 1) * 100, 4) if future else None


def _calc_rs_simple(stock_closes: list, bench_closes: list = None) -> dict:
    """Simplified RS for backtesting — returns shape calc_trend_score expects."""
    out = {"benchmark": "none", "rs_60d": None, "rs_20d": None}
    if not bench_closes or len(bench_closes) < 61:
        return out
    def ret(vals, n):
        if len(vals) > n and vals[-n - 1] and vals[-n - 1] > 0:
            return (vals[-1] / vals[-n - 1] - 1) * 100
        return None
    sr20, sr60 = ret(stock_closes, 20), ret(stock_closes, 60)
    br20, br60 = ret(bench_closes, 20), ret(bench_closes, 60)
    if sr20 is not None and br20 is not None:
        out["rs_20d"] = round(sr20 - br20, 2)
    if sr60 is not None and br60 is not None:
        out["rs_60d"] = round(sr60 - br60, 2)
    return out


def compute_signal_from_ohlcv(bars: list, benchmark_closes: list = None,
                              weights: dict = None):
    """
    Compute signal from OHLCV bars only (no external data fetching).
    Used for backtesting where we walk through historical data.
    weights: optional per-component budgets passed to calc_trend_score
    (used for A/B testing recalibrated weights against defaults).
    Returns dict with signal info, or None if insufficient data.
    """
    valid_bars = [b for b in bars if b.get("close") is not None]
    if len(valid_bars) < _MIN_BARS_FOR_INDICATORS:
        return None

    closes = [b["close"] for b in valid_bars]
    volumes = [b.get("volume") for b in valid_bars]

    ma = calc_ma(closes, [5, 10, 20, 60])
    macd_data = calc_macd(closes)
    rsi_data = calc_rsi(closes, [6, 12, 24])
    vol_data = calc_volume_analysis(volumes, closes)
    bias_data = calc_bias(closes, ma)
    support_data = calc_support(closes, ma)
    context = calc_pullback_context(closes, ma)
    risk = calc_risk_levels(valid_bars, closes, ma)
    rs_data = _calc_rs_simple(closes, benchmark_closes)

    # Feed RS and R:R into context (same pattern as analyze_stock)
    context["rs_60d"] = rs_data.get("rs_60d")
    context["rr_ratio"] = risk.get("rr_ratio")

    score = calc_trend_score(ma, macd_data, rsi_data, vol_data, bias_data,
                             support_data, context, weights=weights)
    if score is not None:
        # Record the market regime this signal was generated in, so backtest
        # aggregation can segment ICs by phase (uptrend_pullback /
        # downtrend_decline / range_swing).
        score["phase"] = context.get("phase", "unknown")
    return score


def backtest_stock(code: str, days: int = 252, forward_days: list = None,
                   ohlcv_data: list = None, bench_closes: list = None,
                   weights: dict = None, return_signals: bool = False) -> dict:
    """
    Walk through historical data day-by-day, generate signals at each point,
    and track forward returns for calibration.

    return_signals: when True, the returned calib dict also carries the raw
    per-signal records ("signals") so research harnesses (e.g. the P0
    evidence-expansion harness) can pool/segment them beyond the built-in
    aggregations. Default False keeps the original shape.
    """
    if forward_days is None:
        forward_days = [5, 10, 20]

    if ohlcv_data is None:
        market, normalized, display = classify_stock(code)
        total_days = days + max(forward_days) + 10
        if market == "cn_a":
            raw = fetch_cn_a(normalized, total_days)
        elif market == "cn_hk":
            raw = fetch_hk(normalized, total_days)
        elif market == "us":
            raw = fetch_us(normalized, total_days)
        else:
            return {"code": code, "error": f"unknown_market: {market}"}
        ohlcv_data = raw.get("ohlcv", [])
        # Fetch benchmark for relative-strength scoring (fixes rs IC stuck
        # at 0.0 because bench_closes was never fetched in this path).
        if bench_closes is None:
            try:
                bench_closes = _benchmark_closes(market, days=min(total_days, 500))
            except Exception as e:
                _log(f"[backtest] benchmark fetch failed for {code}: {e}; "
                     f"RS will score neutral")

    if len(ohlcv_data) < _MIN_BARS_FOR_INDICATORS + max(forward_days):
        return {"code": code, "error": "insufficient_data",
                "total_bars": len(ohlcv_data)}

    start_idx = _MIN_BARS_FOR_INDICATORS
    end_idx = len(ohlcv_data) - max(forward_days)
    all_closes = [b["close"] for b in ohlcv_data]

    signals = []
    for i in range(start_idx, end_idx):
        window = ohlcv_data[:i + 1]
        score = compute_signal_from_ohlcv(window, bench_closes, weights=weights)
        if score is None:
            continue

        closes = [b["close"] for b in window if b.get("close") is not None]
        if not closes:
            continue

        fwd_returns = {}
        for fd in forward_days:
            fr = _forward_return(all_closes, i, fd)
            if fr is not None:
                fwd_returns[f"{fd}d"] = fr

        signals.append({
            "date": ohlcv_data[i].get("date", f"idx_{i}"),
            "score_total": score["total"],
            "signal": score["signal"],
            "breakdown": score["breakdown"],
            "phase": score.get("phase", "unknown"),
            "entry_price": closes[-1],
            "forward_returns": fwd_returns,
        })

    calib = _aggregate_calibration(signals, forward_days)
    calib["code"] = code
    calib["total_signals"] = len(signals)
    calib["lookback_bars"] = _MIN_BARS_FOR_INDICATORS
    calib["forward_days"] = forward_days
    if return_signals:
        calib["signals"] = signals
    return calib


def _pearson(xs, ys):
    """Pearson correlation coefficient."""
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = sum((x - mx) ** 2 for x in xs) ** 0.5
    dy = sum((y - my) ** 2 for y in ys) ** 0.5
    return round(num / (dx * dy), 4) if dx > 0 and dy > 0 else None


def _grouped_stats(signals: list, key_fn, forward_days: list) -> dict:
    """
    Aggregate signals into per-group statistics (count, forward-return
    mean/median/win_rate per horizon, and per-horizon score-return IC).
    Used for by_signal / by_bucket / by_phase segmentation.
    """
    groups = {}
    for s in signals:
        groups.setdefault(key_fn(s), []).append(s)

    stats = {}
    for gname, sigs in groups.items():
        entry = {"count": len(sigs)}
        for fd in forward_days:
            rets = [s["forward_returns"].get(f"{fd}d") for s in sigs
                    if s["forward_returns"].get(f"{fd}d") is not None]
            if rets:
                entry[f"fwd_{fd}d"] = {
                    "mean": round(sum(rets) / len(rets), 2),
                    "median": round(sorted(rets)[len(rets) // 2], 2),
                    "win_rate": round(sum(1 for r in rets if r > 0) / len(rets) * 100, 1),
                    "count": len(rets),
                }
            pairs = [(s["score_total"], s["forward_returns"][f"{fd}d"])
                     for s in sigs if s["forward_returns"].get(f"{fd}d") is not None]
            if len(pairs) >= 3:
                corr = _pearson([p[0] for p in pairs], [p[1] for p in pairs])
                if corr is not None:
                    entry[f"score_vs_{fd}d"] = corr
        stats[gname] = entry
    return stats


def _aggregate_calibration(signals: list, forward_days: list) -> dict:
    """Aggregate signals into calibration statistics."""
    if not signals:
        return {"error": "no_signals_generated"}

    # By signal type
    signal_stats = _grouped_stats(signals, lambda s: s["signal"], forward_days)

    # By score bucket
    def _bucket_of(s):
        return next((b[2] for b in _SCORE_BUCKETS if b[0] <= s["score_total"] < b[1]),
                    "unknown")
    bucket_stats = _grouped_stats(signals, _bucket_of, forward_days)

    # By market regime (phase): this is where a momentum score may work in
    # uptrends but invert in downtrends — pooled ICs hide that.
    phase_stats = _grouped_stats(signals, lambda s: s.get("phase", "unknown"),
                                 forward_days)

    # Score-return correlation
    correlations = {}
    for fd in forward_days:
        pairs = [(s["score_total"], s["forward_returns"][f"{fd}d"])
                 for s in signals if s["forward_returns"].get(f"{fd}d") is not None]
        corr = _pearson([p[0] for p in pairs], [p[1] for p in pairs])
        if corr is not None:
            correlations[f"score_vs_{fd}d"] = corr

    # Component analysis
    component_corr = _component_correlation(signals, forward_days)

    return {
        "by_signal": signal_stats,
        "by_bucket": bucket_stats,
        "by_phase": phase_stats,
        "correlations": correlations,
        "component_correlations": component_corr,
    }


def _component_correlation(signals: list, forward_days: list) -> dict:
    """Which score components predict forward returns? Drives weight calibration."""
    components = ["trend", "bias", "volume", "macd", "rsi", "relative_strength", "support"]
    result = {}

    for comp in components:
        for fd in forward_days:
            pairs = [(s["breakdown"].get(comp, 0), s["forward_returns"][f"{fd}d"])
                     for s in signals
                     if s["breakdown"].get(comp) is not None
                     and s["forward_returns"].get(f"{fd}d") is not None]
            if len(pairs) < 3:
                continue
            corr = _pearson([p[0] for p in pairs], [p[1] for p in pairs])
            if corr is not None:
                result[f"{comp}_vs_{fd}d"] = corr

    sorted_comps = sorted(
        [(k, v) for k, v in result.items() if k.endswith("_vs_20d")],
        key=lambda x: abs(x[1]), reverse=True
    )
    result["ranked_for_20d"] = [{k: v} for k, v in sorted_comps]
    return result


def recalibrate_weights(calib_results: list, horizon: str = "20d",
                        method: str = "tanh") -> dict:
    """
    Derive data-driven component weights from backtest ICs.



    Args:
        calib_results: list of dicts returned by backtest_stock (each must contain
            `component_correlations` with `{comp}_vs_{horizon}` keys and optionally
            `correlations.score_vs_{horizon}`).
        horizon: forward-return horizon used for ICs (default "20d").
        method: how IC maps to a weight multiplier:
            - "tanh": m = 1 + tanh(ic*8)*0.5 (soft, bounded [0.5,1.5] default)
)           - "linear": m = clip(1 + ic*2, 0.5, 1.5)

    Returns dict (.weights = suggested budgets summing to ≈ 100,
    delta, ics, score_vs_{horizon}, n_stocks, note).
    """
    import math

    comps = list(_DEFAULT_WEIGHTS.keys())
    key = f"_vs_{horizon}"
    ics = {}
    for comp in comps:
        vals = []
        for calib in calib_results:
            cc = calib.get("component_correlations") or {}
            v = cc.get(f"{comp}{key}")
            if v is not None:
                vals.append(v)
        ics[comp] = (sum(vals) / len(vals)) if vals else 0.0

    tot_ic = sum(abs(v) for v in ics.values())
    note = ""
    # Anti-predictive guard: if nearly all component ICs are negative, the
    # score is INVERSELY correlated with forward returns in-sample. Rescaling
    # budgets cannot fix a sign problem (it only nudges magnitudes), so refuse
    # to recalibrate and point the user at the real issue.
    neg_count = sum(1 for v in ics.values() if v < 0)
    if calib_results and tot_ic >= 0.15 and neg_count >= len(comps) - 1:
        note = (f"score is anti-predictive in-sample ({neg_count}/{len(comps)} "
                f"component ICs < 0): weight tuning cannot fix a sign problem. "
                f"Keeping default weights; investigate the regime (mean-reverting "
                f"window?), buy/sell thresholds, or scoring logic before trusting "
                f"high scores")
        return {"weights": dict(_DEFAULT_WEIGHTS), "delta": {k: 0 for k in comps},
                "ics": {k: round(v, 4) for k, v in ics.items()},
                "score_vs_20d": None, "n_stocks": len(calib_results),
                "method": method, "note": note}
    if tot_ic < 0.15 or not calib_results:
        note = ("IC signal too weak or no data); keep default weights instead of "
               "chasing noise" if not calib_results else
               f"IC signal too weak (total |ic|={tot_ic:.2f} < 0.15 across 7 components); "
               "keep default weights instead of chasing noise")
        return {"weights": dict(_DEFAULT_WEIGHTS), "delta": {k: 0 for k in comps},
                "ics":  ics, "score_vs_20d": None, "n_stocks": len(calib_results),
                "method": method, "note": note}

    mult = {}
    for comp in comps:
        ic =  ics[comp]
        if method == "linear":
            m = min(1.5, max(0.5, 1 + ic * 2))
        else:
            m =  1 + math.tanh(ic * 8) * 0.5
        mult[comp] = m

    raw = {comp: _DEFAULT_WEIGHTS[comp] * mult[comp] for comp in comps}
    s_raw = sum(raw.values())
    w = {comp: round(100 * v / s_raw) for comp, v in raw.items()}
    # Fix rounding drift so budgets sum to exactly 100.
    drift =  100 - sum(w.values())
    if drift:
        top = max(w, key=w.get)
        w[top] += drift

    delta = {comp: w[comp] - _DEFAULT_WEIGHTS[comp] for comp in comps}
    score_vs = None
    for calib in calib_results:
        sv = calib.get("correlations", {}).get(f"score_vs_{horizon}")
        if sv is not None:
            score_vs = sv if score_vs is None else round((score_vs + sv) / 2, 4)

    weights = {k: int(v) for k, v in w.items()}
    return {
        "weights": weights,
        "delta": delta,
        "ics": {k: round(v, 4) for k, v in ics.items()},
        "score_vs_20d": score_vs,
        "n_stocks": len(calib_results),
        "method": method,
        "note": note,
    }


def pooled_phase_analysis(calib_results: list) -> dict:
    """
    Cross-stock pooled IC by market regime (phase).

    A momentum-style score often works (positive IC) inside uptrend_pullback
    and inverts (negative IC) inside downtrend_decline; pooling signals across
    regimes hides exactly that. This pools each phase's per-stock stats
    (count-weighted) so regime-conditional behavior becomes visible.

    Returns {phase: {total_signals, pooled_score_vs_20d, pooled_fwd_20d_mean,
    n_stocks}}.
    """
    phases = {}
    for calib in calib_results:
        if "error" in calib:
            continue
        for ph, st in (calib.get("by_phase") or {}).items():
            n = st.get("count", 0)
            p = phases.setdefault(ph, {"count": 0, "ic": [], "mean20": [],
                                       "stocks": set()})
            p["count"] += n
            p["stocks"].add(calib.get("code", "?"))
            if st.get("score_vs_20d") is not None and n > 0:
                p["ic"].append((n, st["score_vs_20d"]))
            m20 = (st.get("fwd_20d") or {}).get("mean")
            if m20 is not None and n > 0:
                p["mean20"].append((n, m20))

    out = {}
    for ph, p in phases.items():
        def _wavg(pairs):
            tot = sum(c for c, _ in pairs)
            return round(sum(c * v for c, v in pairs) / tot, 4) if tot else None
        out[ph] = {
            "total_signals": p["count"],
            "pooled_score_vs_20d": _wavg(p["ic"]),
            "pooled_fwd_20d_mean": _wavg(p["mean20"]),
            "n_stocks": len(p["stocks"]),
        }
    return out


def _fetch_backtest_data(code: str, days: int, forward_days: list):
    """Fetch OHLCV + benchmark closes once so multiple weight sets can be
    backtested on identical data (A/B fairness). Returns (ohlcv, bench, error)."""
    market, normalized, display = classify_stock(code)
    total_days = days + max(forward_days) + 10
    if market == "cn_a":
        raw = fetch_cn_a(normalized, total_days)
    elif market == "cn_hk":
        raw = fetch_hk(normalized, total_days)
    elif market == "us":
        raw = fetch_us(normalized, total_days)
    else:
        return None, None, f"unknown_market: {market}"
    ohlcv = raw.get("ohlcv", [])
    bench = None
    try:
        bench = _benchmark_closes(market, days=min(total_days, 500))
    except Exception as e:
        _log(f"[ab] benchmark fetch failed for {code}: {e}; RS neutral")
    return ohlcv, bench, None


def ab_compare(codes: list, weight_sets: list, days: int = 252,
               forward_days: list = None) -> dict:
    """
    A/B test weight sets on identical historical data.

    weight_sets: list of (name, weights) tuples, e.g.
        [("default", None), ("suggested", {...recalibrated...})]

    For fairness each code's OHLCV and benchmark are fetched exactly once,
    then every weight set is scored over the same walk-forward windows.

    Returns per-stock and aggregate comparison (score_vs_20d, buy/sell 20d
    mean returns) so recalibrated weights can be judged against defaults.
    """
    if forward_days is None:
        forward_days = [5, 10, 20]
    h20 = "fwd_20d" if 20 in forward_days else f"fwd_{max(forward_days)}d"

    per_stock = {}
    agg = {name: {"score_vs": [], "buy20": [], "sell20": [], "n": 0}
           for name, _ in weight_sets}

    for code in codes:
        try:
            ohlcv, bench, err = _fetch_backtest_data(code, days, forward_days)
            if err:
                per_stock[code] = {"error": err}
                continue
            runs = {}
            for name, weights in weight_sets:
                calib = backtest_stock(code, days=days, forward_days=forward_days,
                                       ohlcv_data=ohlcv, bench_closes=bench,
                                       weights=weights)
                if "error" in calib:
                    runs[name] = {"error": calib["error"]}
                    continue
                sv = (calib.get("correlations") or {}).get(f"score_vs_{max(forward_days)}d")
                by_sig = calib.get("by_signal") or {}
                buy20 = (by_sig.get("buy", {}).get(h20) or {}).get("mean")
                sell20 = (by_sig.get("sell", {}).get(h20) or {}).get("mean")
                runs[name] = {"score_vs": sv, "buy_20d": buy20,
                              "sell_20d": sell20, "n_signals": calib.get("total_signals")}
                a = agg[name]
                a["n"] += 1
                if sv is not None:
                    a["score_vs"].append(sv)
                if buy20 is not None:
                    a["buy20"].append(buy20)
                if sell20 is not None:
                    a["sell20"].append(sell20)
            per_stock[code] = runs
        except Exception as e:
            per_stock[code] = {"error": f"{type(e).__name__}: {e}"}

    aggregate = {}
    for name, a in agg.items():
        aggregate[name] = {
            "avg_score_vs": round(sum(a["score_vs"]) / len(a["score_vs"]), 4) if a["score_vs"] else None,
            "avg_buy_20d": round(sum(a["buy20"]) / len(a["buy20"]), 4) if a["buy20"] else None,
            "avg_sell_20d": round(sum(a["sell20"]) / len(a["sell20"]), 4) if a["sell20"] else None,
            "n_stocks": a["n"],
        }

    return {"weight_sets": {name: w for name, w in weight_sets},
            "per_stock": per_stock, "aggregate": aggregate,
            "forward_days": forward_days}


def ab_report(ab: dict) -> str:
    """Human-readable A/B comparison table."""
    lines = ["=== Weight A/B Comparison ==="]
    for code, runs in ab.get("per_stock", {}).items():
        if "error" in runs:
            lines.append(f"{code}: ERROR {runs['error']}")
            continue
        parts = []
        for name, r in runs.items():
            if "error" in r:
                parts.append(f"{name}: ERR")
            else:
                parts.append(f"{name}: ic={r['score_vs']} buy20={r['buy_20d']}%")
        lines.append(f"{code}: " + " | ".join(parts))
    lines.append("-- aggregate --")
    for name, a in ab.get("aggregate", {}).items():
        lines.append(f"{name}: avg_ic={a['avg_score_vs']} "
                     f"avg_buy20={a['avg_buy_20d']}% avg_sell20={a['avg_sell_20d']}% "
                     f"(n={a['n_stocks']})")
    return "\n".join(lines)


def backtest_report(calib: dict) -> str:
    """Human-readable calibration report."""
    if "error" in calib:
        return f"Backtest error: {calib['error']}"

    lines = []
    lines.append(f"=== Backtest Calibration Report: {calib['code']} ===")
    lines.append(f"Total signals: {calib['total_signals']} | "
                 f"Lookback: {calib['lookback_bars']} bars | "
                 f"Forward horizons: {calib['forward_days']}d")
    lines.append("")

    lines.append("--- Score-Return Correlation ---")
    for k, v in calib["correlations"].items():
        lines.append(f"  {k}: {v}")
    lines.append("")

    lines.append("--- Forward Returns by Signal Type ---")
    for sig_type, stats in calib["by_signal"].items():
        lines.append(f"  {sig_type} (n={stats['count']}):")
        for fd in calib["forward_days"]:
            key = f"fwd_{fd}d"
            if key in stats:
                s = stats[key]
                lines.append(f"    {fd}d: mean={s['mean']}% median={s['median']}% "
                             f"win={s['win_rate']}% (n={s['count']})")
    lines.append("")

    lines.append("--- Forward Returns by Score Bucket ---")
    for bucket, stats in calib["by_bucket"].items():
        lines.append(f"  {bucket} (n={stats['count']}):")
        for fd in calib["forward_days"]:
            key = f"fwd_{fd}d"
            if key in stats:
                s = stats[key]
                lines.append(f"    {fd}d: mean={s['mean']}% median={s['median']}% "
                             f"win={s['win_rate']}% (n={s['count']})")
    lines.append("")

    if calib.get("by_phase"):
        lines.append("--- By Market Regime (Phase) ---")
        for ph, stats in calib["by_phase"].items():
            lines.append(f"  {ph} (n={stats['count']}):")
            for fd in calib["forward_days"]:
                key = f"fwd_{fd}d"
                ic = stats.get(f"score_vs_{fd}d")
                if key in stats:
                    s = stats[key]
                    ic_s = f" ic={ic}" if ic is not None else ""
                    lines.append(f"    {fd}d: mean={s['mean']}% win={s['win_rate']}%"
                                 f" (n={s['count']}){ic_s}")
        lines.append("")

    lines.append("--- Component Correlation with 20d Forward Return ---")
    for item in calib["component_correlations"].get("ranked_for_20d", []):
        for comp, corr in item.items():
            lines.append(f"  {comp}: {corr}")
    lines.append("")

    lines.append("--- Calibration Suggestions ---")
    for s in _generate_calibration_suggestions(calib):
        lines.append(f"  - {s}")

    return "\n".join(lines)


def _generate_calibration_suggestions(calib: dict) -> list:
    """Actionable suggestions based on calibration results."""
    suggestions = []
    corrs = calib.get("correlations", {})
    score_corr = corrs.get("score_vs_20d")

    if score_corr is not None:
        if score_corr < 0.1:
            suggestions.append(
                f"Score-20d correlation is weak ({score_corr}). "
                "Current scoring system has low predictive power. "
                "Consider reweighting based on component correlations.")
        elif score_corr < 0.3:
            suggestions.append(
                f"Score-20d correlation is moderate ({score_corr}). "
                "System has some predictive power but room for improvement.")
        else:
            suggestions.append(
                f"Score-20d correlation is strong ({score_corr}). "
                "Scoring system is well-calibrated.")

    # Monotonicity check
    buckets = calib.get("by_bucket", {})
    prev_mean, monotonic = None, True
    for bn in ["0-30", "30-45", "45-60", "60-75", "75+"]:
        if bn in buckets:
            m = buckets[bn].get("fwd_20d", {}).get("mean")
            if m is not None:
                if prev_mean is not None and m < prev_mean:
                    monotonic = False
                prev_mean = m
    if not monotonic:
        suggestions.append(
            "Score buckets are NOT monotonically increasing in forward returns. "
            "Thresholds may need adjustment or weights recalibrated.")

    # Component-based suggestions
    ranked = calib.get("component_correlations", {}).get("ranked_for_20d", [])
    if ranked:
        top = list(ranked[0].items())[0]
        bottom = list(ranked[-1].items())[0]
        suggestions.append(
            f"Strongest predictor: {top[0]} (corr={top[1]}) — consider increasing its weight.")
        suggestions.append(
            f"Weakest predictor: {bottom[0]} (corr={bottom[1]}) — consider decreasing its weight.")

    # Buy/sell asymmetry
    by_sig = calib.get("by_signal", {})
    buy_rets = by_sig.get("buy", {}).get("fwd_20d", {}).get("mean")
    sell_rets = by_sig.get("sell", {}).get("fwd_20d", {}).get("mean")
    if buy_rets is not None and sell_rets is not None and buy_rets < sell_rets:
        suggestions.append(
            f"Buy signals underperform sell signals ({buy_rets}% vs {sell_rets}% 20d). "
            "Buy thresholds may be too loose or buy logic flawed.")

    # Regime-conditional check: opposite-sign ICs across market phases
    ph = calib.get("by_phase") or {}
    up_ic = ph.get("uptrend_pullback", {}).get("score_vs_20d")
    dn_ic = ph.get("downtrend_decline", {}).get("score_vs_20d")
    if up_ic is not None and dn_ic is not None and up_ic > 0.05 and dn_ic < -0.05:
        suggestions.append(
            f"Score predicts positively in uptrend_pullback (ic={up_ic}) but "
            f"inverts in downtrend_decline (ic={dn_ic}). Consider gating buy "
            f"signals on regime (phase) rather than global score thresholds.")

    return suggestions


def _load_json_arg(raw_arg: str, label: str) -> dict:
    """Parse inline JSON or read JSON from a file path."""
    if os.path.isfile(raw_arg):
        with open(raw_arg, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        data = json.loads(raw_arg)
    if not isinstance(data, dict):
        raise ValueError(f"--{label} must decode to a JSON object")
    return data


def main():
    parser = argparse.ArgumentParser(description="Stock Data Fetcher")
    parser.add_argument("--stocks", required=True, help="Comma-separated stock codes")
    parser.add_argument("--days", type=int, default=120, help="History trading days")
    parser.add_argument("--news", action="store_true", help="Also search news (A-share via akshare/East Money free; HK/US needs TAVILY_API_KEY or SERPAPI_KEY)")
    parser.add_argument("--fundamentals", action="store_true", help="Also fetch fundamentals (annual report metrics + 5-dimension quality grades; adds network calls)")
    parser.add_argument("--valuation", action="store_true", help="Enrich valuation metrics remotely (EV/EBITDA, PS, PCF, dividend yield, historical series; adds network calls)")
    parser.add_argument("--portfolio", type=str, default=None, help="User portfolio holdings JSON string or path to JSON file (N-07)")
    parser.add_argument("--fx-rates", type=str, default=None, help="Explicit FX rates JSON string or file path for cross-currency portfolio conversion (e.g. '{\"USD->CNY\":7.2}')")
    parser.add_argument("--thesis", type=str, default=None, help="Investment thesis JSON string or file path to review against current evidence (N-08)")
    parser.add_argument("--thesis-db", type=str, default=None, help="SQLite DB path storing investment theses for lookup and review persistence (N-08)")
    parser.add_argument("--report", action="store_true", help="Attach deterministic Markdown report (`report_markdown`) to output JSON (N-09)")
    parser.add_argument("--report-lang", choices=["en", "zh"], default="en", help="Language for generated Markdown report (default en)")
    parser.add_argument("--report-out", type=str, default=None, help="Optional file path to write the rendered Markdown report (N-09)")
    parser.add_argument("--backtest", action="store_true", help="Run backtest calibration (walks through historical data, generates signals, tracks forward returns)")
    parser.add_argument("--backtest-days", type=int, default=252, help="Backtest lookback window in trading days (default 252)")
    parser.add_argument("--forward-days", type=str, default="5,10,20", help="Forward return horizons in trading days (comma-separated)")
    parser.add_argument("--calibrate", action="store_true", help="After backtest, derive suggested component weights from ICs and print comparison table (also saved to output JSON under 'calibration')")
    parser.add_argument("--calibrate-method", choices=["tanh", "linear"], default="tanh", help="IC -> weight multiplier mapping (default tanh)")
    parser.add_argument("--ab-test", action="store_true", help="After calibration, A/B test suggested weights vs defaults on identical data and report which predicts better")
    args = parser.parse_args()

    codes = [c.strip() for c in args.stocks.split(",") if c.strip()]
    results = []
    errors = []

    # Report available data sources
    sources_status = {}
    for lib in ["tushare", "efinance", "ths", "akshare", "yfinance"]:
        sources_status[lib] = "available" if _check_source(lib) else "not installed"
    sources_status["tencent"] = "available (stdlib)"
    sources_status["tushare_token"] = "configured" if os.environ.get("TUSHARE_TOKEN") else "not set"
    sources_status["ths_api"] = "configured" if _ths_api_key() else "not set"
    sources_status["tavily_api"] = "configured" if os.environ.get("TAVILY_API_KEY") else "not set"
    sources_status["serpapi"] = "configured" if os.environ.get("SERPAPI_KEY") else "not set"
    sources_status["news"] = (
        "akshare-em (A-shareindividual stock news, free)"
        if _check_source("akshare")
        else ("tavily" if os.environ.get("TAVILY_API_KEY")
              else ("serpapi" if os.environ.get("SERPAPI_KEY") else "none"))
    )
    _log(f"Data sources: {json.dumps(sources_status)}")

    # Backtest mode
    if args.backtest:
        forward_days = [int(x.strip()) for x in args.forward_days.split(",") if x.strip()]
        backtest_results = []
        for code in codes:
            try:
                _log(f"[backtest] Running calibration for {code}...")
                calib = backtest_stock(code, days=args.backtest_days,
                                       forward_days=forward_days)
                backtest_results.append(calib)
                # Print report to stderr for visibility
                _log(f"\n{backtest_report(calib)}")
            except Exception as e:
                errors.append(error_payload(code, e))

        output = {
            "analysis_date": datetime.now().strftime("%Y-%m-%d"),
            "mode": "backtest",
            "forward_days": forward_days,
            "stocks": backtest_results,
            "errors": errors,
            "total_requested": len(codes),
            "total_success": len(backtest_results),
        }
        output["success"], output["status"] = envelope_status(
            len(codes), len(backtest_results))
        # Regime-segmented IC: pooled by pullback phase across stocks.
        if backtest_results:
            ph_analysis = pooled_phase_analysis(backtest_results)
            output["phase_analysis"] = ph_analysis
            _log("\n=== Pooled IC by Market Regime (Phase) ===")
            for ph, st in ph_analysis.items():
                _log(f"  {ph:<20} n={st['total_signals']:>4} "
                     f"ic20={st['pooled_score_vs_20d']} "
                     f"fwd20_mean={st['pooled_fwd_20d_mean']}% "
                     f"(stocks={st['n_stocks']})")
        # Weight calibration (optional): derive suggested weights from ICs.
        if args.calibrate:
            cal = recalibrate_weights(backtest_results, method=args.calibrate_method)
            output["calibration"] = cal
            _log(f"\n=== Suggested Component Weights (method: {cal['method']}) ===")
            _log(f"\nn_stocks: {cal['n_stocks']} | score_vs_20d: {cal['score_vs_20d']}")
            if cal["note"]:
                _log(f"note: {cal['note']}")
            else:
                _log(f"{'component':<20}{'default':>8}{'suggested':>11}{'delta':>7}{'IC':>10}")
                for comp in ("trend", "bias", "volume", "macd", "rsi", "relative_strength", "support"):
                    _log(f"{comp:<20}{_DEFAULT_WEIGHTS[comp]:>8}{cal['weights'][comp]:>11}{cal['delta'][comp]:>7}{cal['ics'].get(comp, 0.0):>10}")
            # A/B: suggested weights vs defaults on identical data.
            if args.ab_test and not cal["note"]:
                _log("\n[ab] running A/B: default vs suggested weights...")
                ab = ab_compare(codes, [("default", None),
                                        ("suggested", cal["weights"])],
                                days=args.backtest_days,
                                forward_days=forward_days)
                output["ab_test"] = ab
                _log(f"\n{ab_report(ab)}")
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return

    portfolio_obj = _load_json_arg(args.portfolio, "portfolio") if args.portfolio else None
    fx_rates_obj = _load_json_arg(args.fx_rates, "fx-rates") if args.fx_rates else None
    thesis_obj = _load_json_arg(args.thesis, "thesis") if args.thesis else None

    for code in codes:
        try:
            result = analyze_stock(code, args.days, fetch_news=args.news,
                                   fetch_fundamentals=args.fundamentals,
                                   fetch_valuation=args.valuation,
                                   portfolio=portfolio_obj,
                                   fx_rates=fx_rates_obj,
                                   thesis=thesis_obj,
                                   thesis_db=args.thesis_db)
            results.append(result)
        except Exception as e:
            errors.append(error_payload(code, e))

    output = {
        "analysis_date": datetime.now().strftime("%Y-%m-%d"),
        "analysis_time": datetime.now().strftime("%H:%M:%S"),
        "data_sources": sources_status,
        "stocks": results,
        "errors": errors,
        "total_requested": len(codes),
        "total_success": len(results),
    }
    if portfolio_obj is not None:
        up_report = _compute_portfolio_context(portfolio_obj, results, fx_rates=fx_rates_obj)
        output["user_portfolio"] = up_report
        if up_report is not None:
            for r in results:
                fit = _compute_portfolio_fit(r, up_report, fx_rates=fx_rates_obj)
                if fit is not None:
                    r["portfolio_fit"] = fit
    output["success"], output["status"] = envelope_status(len(codes), len(results))

    if args.report or args.report_out:
        md = _render_report_markdown(output, lang=args.report_lang, mode="envelope")
        if args.report:
            output["report_markdown"] = md
        if args.report_out and md is not None:
            out_dir = os.path.dirname(os.path.abspath(args.report_out))
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)
            with open(args.report_out, "w", encoding="utf-8") as fh:
                fh.write(md)

    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
