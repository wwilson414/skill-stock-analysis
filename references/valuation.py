"""N-05 valuation data layer + full valuation analysis workflow (HANDOFF §17.2).

Schema (aligned with N-01 / N-04): `fetch_valuation()` always returns the same
envelope regardless of market or data source:

    {
      "market", "code", "currency", "financial_currency",
      "source", "sources", "fetched_at", "as_of",
      "period_type": "ttm" | "annual" | "dynamic" | "forward" | "mixed" | None,
      "metric_period_types": {metric_key: period_type_or_None, ...},
      "report_period": "FY2024" | "2024-12-31" | None,
      "price": float | None,
      "market_cap": float | None,
      "metrics": {metric_key: float | None, ...},
      "missing": {metric_key_or_source: reason, ...},
      "historical": {"pe_series": [...], "pb_series": [...], "period_type": ..., "window_label": ...} | None,
      "status": "ok" | "partial" | "insufficient",
    }

`analyze_valuation()` turns that envelope (plus optional fundamentals,
historical valuation series, peer multiples, and market benchmark) into:
- strict enum `classification` in VALUATION_CLASSES
  (`LOW`, `REASONABLE`, `SLIGHTLY_EXPENSIVE`, `EXPENSIVE`, `EXTREME`,
   `INSUFFICIENT_DATA`),
- explicit abnormal-metric handling (negative/zero PE, PB, PS, PCF, EV/EBITDA
  are NEVER scored as cheap and are excluded from PEG / fair-value bands),
- cross-market currency and TTM-vs-annual comparability guards (mismatched
  comparisons are flagged `not_comparable` instead of silently mixed),
- historical valuation percentile, peer/market relative comparison,
  growth-adjusted valuation (PEG), valuation range, and margin of safety,
- `confidence_impact` (`none` / `minor` / `moderate` / `major`) that feeds
  `build_decision()`.
"""
from datetime import datetime
import math

from fundamentals import extract_yf_dividend_yield_pct

VALUATION_CLASSES = (
    "LOW",
    "REASONABLE",
    "SLIGHTLY_EXPENSIVE",
    "EXPENSIVE",
    "EXTREME",
    "INSUFFICIENT_DATA",
)

VALUATION_METRIC_KEYS = (
    "pe_ratio",
    "pe_ttm",
    "pb_ratio",
    "ps_ratio",
    "pcf_ratio",
    "ev_ebitda",
    "dividend_yield_pct",
)

PERIOD_TYPES = ("ttm", "annual", "dynamic", "forward", "mixed")

_MARKET_CURRENCY = {"cn_a": "CNY", "cn_hk": "HKD", "us": "USD"}

# Optional remote enrichment order when fetch_extra=True (cheapest / richest
# multi-metric source first; akshare supplies 3Y historical PE/PB series across
# A-share, HK, and US via Baidu Gushitong).
_VALUATION_EXTRA_CHAIN = {
    "cn_a": ("yfinance", "akshare"),
    "cn_hk": ("yfinance", "akshare"),
    "us": ("yfinance", "akshare"),
}

# Transparent absolute multiple thresholds: (low_max, reasonable_max,
# slightly_expensive_max, expensive_max). Values > expensive_max -> EXTREME.
_MULTIPLE_BANDS = {
    "pe": (12.0, 22.0, 32.0, 50.0),
    "pb": (1.2, 2.5, 4.0, 7.0),
    "ps": (1.5, 4.0, 7.0, 12.0),
    "pcf": (10.0, 18.0, 28.0, 45.0),
    "ev_ebitda": (8.0, 14.0, 20.0, 30.0),
}

# Generic reasonable valuation multiple ranges (low, mid, high) used only as a
# fallback fair-value band when neither historical nor peer multiples exist.
_GENERIC_FAIR_BANDS = {
    "pe": (12.0, 17.0, 22.0),
    "pb": (1.2, 1.85, 2.5),
}

_RANK_TO_CLASS = {
    1: "LOW",
    2: "REASONABLE",
    3: "SLIGHTLY_EXPENSIVE",
    4: "EXPENSIVE",
    5: "EXTREME",
}


def _log(msg: str) -> None:
    import sys
    print(f"[valuation] {msg}", file=sys.stderr)


def _safe_num(v):
    """Coerce scalar to finite float or None."""
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _pct(v):
    """Fraction (0.03) -> percent (3.0); passes through None."""
    return None if v is None else round(v * 100.0, 4)


def _ycode(market: str, code: str) -> str:
    """Internal id -> yfinance ticker (mirrors fundamentals._ycode)."""
    if market == "cn_hk":
        return f"{int(code):05d}.HK"
    if market == "cn_a" and str(code).isdigit() and len(str(code)) == 6:
        s = str(code)
        return f"{s}.SS" if s[0] == "6" else (
            f"{s}.BJ" if s[0] in "48" or s.startswith(("83", "87", "92"))
            else f"{s}.SZ")
    return str(code)


def _norm_currency(c):
    if not c:
        return None
    s = str(c).strip().upper()
    if s in ("RMB", "CNH"):
        return "CNY"
    return s or None


def _norm_period_type(p):
    if not p:
        return None
    s = str(p).strip().lower()
    aliases = {
        "trailing": "ttm",
        "ttm": "ttm",
        "fy": "annual",
        "annual": "annual",
        "yearly": "annual",
        "dynamic": "dynamic",
        "forward": "forward",
        "spot": "spot",
        "mixed": "mixed",
    }
    return aliases.get(s, s)


def _envelope(market: str, code: str) -> dict:
    """Empty-but-valid N-05 valuation envelope."""
    return {
        "market": market,
        "code": str(code),
        "currency": _MARKET_CURRENCY.get(market),
        "financial_currency": None,
        "source": None,
        "sources": {},
        "fetched_at": datetime.now().isoformat(),
        "as_of": None,
        "period_type": None,
        "metric_period_types": {k: None for k in VALUATION_METRIC_KEYS},
        "report_period": None,
        "price": None,
        "market_cap": None,
        "metrics": {k: None for k in VALUATION_METRIC_KEYS},
        "missing": {},
        "historical": None,
        "status": "insufficient",
    }


def _rollup_period_type(metric_period_types: dict):
    """Summarize metric-level period types into one envelope period_type."""
    flow_periods = {
        p for k, p in metric_period_types.items()
        if p and p != "spot"
    }
    if not flow_periods:
        return None
    if len(flow_periods) == 1:
        return next(iter(flow_periods))
    return "mixed"


def _finalize_envelope(env: dict) -> dict:
    """Fill missing reasons, rollup period_type, and set envelope status."""
    src_label = env.get("source") or "available inputs"
    for k in VALUATION_METRIC_KEYS:
        if env["metrics"].get(k) is None and k not in env["missing"]:
            env["missing"][k] = f"not provided by {src_label}"
    env["period_type"] = _rollup_period_type(env["metric_period_types"])
    filled = sum(1 for k in VALUATION_METRIC_KEYS if env["metrics"].get(k) is not None)
    if filled == len(VALUATION_METRIC_KEYS):
        env["status"] = "ok"
    elif filled > 0:
        env["status"] = "partial"
    else:
        env["status"] = "insufficient"
        if "source" not in env["missing"] and not env.get("source"):
            env["missing"]["source"] = "no valuation metrics available"
    return env


def _set_metric(env: dict, key: str, value, source: str,
                period_type: str = None, overwrite: bool = False) -> bool:
    """Populate *key* in *env* if valid and not yet set (unless overwrite)."""
    val = _safe_num(value)
    if val is None:
        return False
    if env["metrics"].get(key) is not None and not overwrite:
        return False
    env["metrics"][key] = round(val, 4)
    env["sources"][key] = source
    if period_type is not None:
        env["metric_period_types"][key] = _norm_period_type(period_type)
    env["missing"].pop(key, None)
    return True


def _extract_fund_data(fundamentals):
    """Accept either analyze_stock's {data, analysis} wrapper or raw envelope."""
    if not isinstance(fundamentals, dict):
        return None
    if isinstance(fundamentals.get("data"), dict):
        return fundamentals["data"]
    if "metrics" in fundamentals:
        return fundamentals
    return None


def _merge_realtime(env: dict, realtime: dict) -> None:
    if not isinstance(realtime, dict) or not realtime:
        return
    rt_src = realtime.get("realtime_source") or "realtime"
    val_src = realtime.get("valuation_source") or rt_src

    price = _safe_num(realtime.get("price"))
    if price is not None:
        env["price"] = price
    mcap = _safe_num(realtime.get("market_cap"))
    if mcap is not None:
        env["market_cap"] = mcap
    if realtime.get("as_of") and not env.get("as_of"):
        env["as_of"] = str(realtime["as_of"])
    if realtime.get("currency"):
        env["currency"] = _norm_currency(realtime["currency"])

    pe_ttm = _safe_num(realtime.get("pe_ttm"))
    pe_ratio = _safe_num(realtime.get("pe_ratio"))
    if pe_ttm is not None:
        _set_metric(env, "pe_ttm", pe_ttm, val_src, period_type="ttm")
    if pe_ratio is not None:
        # yfinance trailingPE and THS pe_ttm are TTM; Tencent/akshare quote PE
        # is dynamic unless it mirrors pe_ttm.
        pe_period = ("ttm" if (pe_ttm is not None and abs(pe_ratio - pe_ttm) < 1e-6)
                     or val_src == "yfinance" else "dynamic")
        _set_metric(env, "pe_ratio", pe_ratio, val_src, period_type=pe_period)
    elif pe_ttm is not None:
        _set_metric(env, "pe_ratio", pe_ttm, val_src, period_type="ttm")

    _set_metric(env, "pb_ratio", realtime.get("pb_ratio"), val_src, period_type="spot")
    _set_metric(env, "ps_ratio", realtime.get("ps_ratio"), val_src,
                period_type=realtime.get("ps_period_type") or "ttm")
    _set_metric(env, "pcf_ratio", realtime.get("pcf_ratio"), val_src,
                period_type=realtime.get("pcf_period_type") or "ttm")
    _set_metric(env, "ev_ebitda", realtime.get("ev_ebitda"), val_src,
                period_type=realtime.get("ev_ebitda_period_type") or "ttm")
    _set_metric(env, "dividend_yield_pct", realtime.get("dividend_yield_pct"),
                val_src, period_type="ttm")

    if env["sources"] and not env["source"]:
        env["source"] = val_src


def _merge_fundamentals(env: dict, fundamentals) -> None:
    fdata = _extract_fund_data(fundamentals)
    if not fdata:
        return
    fsrc = fdata.get("source") or "fundamentals"
    fcurr = _norm_currency(fdata.get("currency"))
    if fcurr:
        env["financial_currency"] = fcurr
    if fdata.get("report_period") and not env.get("report_period"):
        env["report_period"] = fdata["report_period"]
    fperiod = _norm_period_type(fdata.get("period_type")) or "annual"
    fm = fdata.get("metrics") or {}

    if fm.get("dividend_yield_pct") is not None:
        _set_metric(env, "dividend_yield_pct", fm["dividend_yield_pct"],
                    fsrc, period_type=fperiod)

    # Derive market-cap-based multiples ONLY when quote currency and financial
    # currency match (never silently divide HKD market cap by CNY revenue).
    mcap = env.get("market_cap")
    qcurr = _norm_currency(env.get("currency"))
    currency_mismatch = bool(qcurr and fcurr and qcurr != fcurr)
    if mcap is not None and mcap > 0:
        if currency_mismatch:
            reason = (f"not comparable: currency mismatch between quote "
                      f"({qcurr}) and financials ({fcurr})")
            for key, num_key in (("ps_ratio", "revenue"),
                                 ("pcf_ratio", "ocf"),
                                 ("pe_ratio", "net_profit")):
                if env["metrics"].get(key) is None and fm.get(num_key) is not None:
                    env["missing"][key] = reason
        else:
            rev = _safe_num(fm.get("revenue"))
            if env["metrics"].get("ps_ratio") is None and rev is not None and rev > 0:
                _set_metric(env, "ps_ratio", mcap / rev,
                            f"derived({fsrc})", period_type=fperiod)
            ocf = _safe_num(fm.get("ocf"))
            if env["metrics"].get("pcf_ratio") is None and ocf is not None and ocf != 0:
                _set_metric(env, "pcf_ratio", mcap / ocf,
                            f"derived({fsrc})", period_type=fperiod)
            np_val = _safe_num(fm.get("net_profit"))
            if env["metrics"].get("pe_ratio") is None and np_val is not None and np_val != 0:
                _set_metric(env, "pe_ratio", mcap / np_val,
                            f"derived({fsrc})", period_type=fperiod)

    if env["sources"]:
        if not env["source"]:
            env["source"] = fsrc
        elif fsrc not in env["source"] and any(
            s == fsrc or s == f"derived({fsrc})" for s in env["sources"].values()
        ):
            env["source"] = f"{env['source']}+{fsrc}"


# ------------------------------------------------------------------
# Optional remote enrichment sources (fetch_extra=True)
# ------------------------------------------------------------------

def _val_yfinance(market: str, code: str, env: dict) -> bool:
    """Enrich valuation envelope via yfinance `.info`. Returns True if any field filled."""
    import yfinance as yf
    info = yf.Ticker(_ycode(market, code)).info or {}
    if not info:
        return False

    qcurr = _norm_currency(info.get("currency"))
    fcurr = _norm_currency(info.get("financialCurrency"))
    if qcurr and not env.get("currency"):
        env["currency"] = qcurr
    if fcurr:
        env["financial_currency"] = fcurr

    price = _safe_num(info.get("currentPrice") or info.get("regularMarketPrice"))
    if price is not None and env.get("price") is None:
        env["price"] = price
    mcap = _safe_num(info.get("marketCap"))
    if mcap is not None and env.get("market_cap") is None:
        env["market_cap"] = mcap

    filled = False
    filled |= _set_metric(env, "pe_ttm", info.get("trailingPE"),
                          "yfinance", period_type="ttm")
    filled |= _set_metric(env, "pe_ratio", info.get("trailingPE"),
                          "yfinance", period_type="ttm")
    filled |= _set_metric(env, "pb_ratio", info.get("priceToBook"),
                          "yfinance", period_type="spot")
    filled |= _set_metric(env, "ps_ratio", info.get("priceToSalesTrailing12Months"),
                          "yfinance", period_type="ttm")
    filled |= _set_metric(env, "ev_ebitda", info.get("enterpriseToEbitda"),
                          "yfinance", period_type="ttm")

    dy_pct = extract_yf_dividend_yield_pct(info)
    if dy_pct is not None:
        filled |= _set_metric(env, "dividend_yield_pct", dy_pct,
                              "yfinance", period_type="ttm")

    ocf = _safe_num(info.get("operatingCashflow"))
    eff_qcurr = _norm_currency(env.get("currency"))
    eff_fcurr = _norm_currency(env.get("financial_currency"))
    if mcap is not None and mcap > 0 and ocf is not None and ocf != 0:
        if eff_qcurr and eff_fcurr and eff_qcurr != eff_fcurr:
            if env["metrics"].get("pcf_ratio") is None:
                env["missing"]["pcf_ratio"] = (
                    f"not comparable: currency mismatch between quote "
                    f"({eff_qcurr}) and financials ({eff_fcurr})")
        else:
            filled |= _set_metric(env, "pcf_ratio", mcap / ocf,
                                  "yfinance", period_type="ttm")

    if filled:
        env["source"] = (f"{env['source']}+yfinance" if env["source"]
                         and "yfinance" not in env["source"]
                         else (env["source"] or "yfinance"))
    return filled


def _val_akshare_a(market: str, code: str, env: dict) -> bool:
    """Enrich valuation (+ 3Y historical PE/PB series) via akshare across A/HK/US."""
    import akshare as ak
    if market == "cn_a":
        if hasattr(ak, "stock_a_indicator_lg"):
            return _val_akshare_lg(ak, code, env)
        if hasattr(ak, "stock_zh_valuation_baidu"):
            return _val_akshare_baidu(
                ak, code, env, fn_name="stock_zh_valuation_baidu", symbol=str(code)
            )
        raise AttributeError(
            "akshare has neither stock_a_indicator_lg nor stock_zh_valuation_baidu"
        )
    if market == "cn_hk":
        if hasattr(ak, "stock_hk_valuation_baidu"):
            sym = f"{int(code):05d}" if str(code).isdigit() else str(code)
            return _val_akshare_baidu(
                ak, code, env, fn_name="stock_hk_valuation_baidu", symbol=sym
            )
        return False
    if market == "us":
        if hasattr(ak, "stock_us_valuation_baidu"):
            return _val_akshare_baidu(
                ak, code, env, fn_name="stock_us_valuation_baidu",
                symbol=str(code).upper(),
            )
        return False
    return False


def _val_akshare_lg(ak, code: str, env: dict) -> bool:
    """Legacy Legu indicator endpoint for older akshare versions."""
    df = ak.stock_a_indicator_lg(symbol=str(code))
    if df is None or df.empty:
        return False
    last = df.iloc[-1].to_dict()
    filled = False
    filled |= _set_metric(env, "pe_ttm", last.get("pe_ttm"),
                          "akshare", period_type="ttm")
    filled |= _set_metric(env, "pe_ratio", last.get("pe") or last.get("pe_ttm"),
                          "akshare",
                          period_type=("ttm" if last.get("pe") is None else "dynamic"))
    filled |= _set_metric(env, "pb_ratio", last.get("pb"),
                          "akshare", period_type="spot")
    filled |= _set_metric(env, "ps_ratio", last.get("ps_ttm") or last.get("ps"),
                          "akshare", period_type="ttm")
    filled |= _set_metric(env, "dividend_yield_pct",
                          last.get("dv_ttm") or last.get("dv_ratio"),
                          "akshare", period_type="ttm")
    if last.get("trade_date") and not env.get("as_of"):
        env["as_of"] = str(last["trade_date"])[:10]

    # Extract positive historical PE/PB series for percentile calculation.
    pe_col = "pe_ttm" if "pe_ttm" in df.columns else ("pe" if "pe" in df.columns else None)
    pb_col = "pb" if "pb" in df.columns else None
    pe_hist = [_safe_num(v) for v in df[pe_col].tolist()] if pe_col else []
    pb_hist = [_safe_num(v) for v in df[pb_col].tolist()] if pb_col else []
    pe_hist = [v for v in pe_hist if v is not None]
    pb_hist = [v for v in pb_hist if v is not None]
    if pe_hist or pb_hist:
        env["historical"] = {
            "pe_series": pe_hist,
            "pb_series": pb_hist,
            "period_type": "ttm" if pe_col == "pe_ttm" else "dynamic",
            "window_label": f"{len(df)}d_lg",
            "source": "akshare",
        }

    if filled:
        env["source"] = (f"{env['source']}+akshare" if env["source"]
                         and "akshare" not in env["source"]
                         else (env["source"] or "akshare"))
    return filled


def _fetch_baidu_series(fn, symbol: str, indicator: str, period: str = "近三年"):
    """Fetch [(date_str, float_value), ...] from a Baidu valuation endpoint."""
    df = fn(symbol=str(symbol), indicator=indicator, period=period)
    if df is None or df.empty:
        return []
    date_col = "date" if "date" in df.columns else df.columns[0]
    val_col = "value" if "value" in df.columns else df.columns[-1]
    rows = []
    for d, v in zip(df[date_col].tolist(), df[val_col].tolist()):
        num = _safe_num(v)
        if num is not None:
            rows.append((str(d)[:10] if d is not None else None, num))
    return rows


def _val_akshare_baidu(ak, code: str, env: dict,
                       fn_name: str = "stock_zh_valuation_baidu",
                       symbol: str = None) -> bool:
    """Enrich spot multiples and 3Y historical PE/PB series via Baidu Gushitong."""
    fn = getattr(ak, fn_name)
    sym = symbol if symbol is not None else str(code)
    errors = []
    series_map = {}
    queries = [("市盈率(TTM)", "近三年"), ("市净率", "近三年")]
    pcf_blocked = "not comparable" in str(env["missing"].get("pcf_ratio") or "")
    if env["metrics"].get("pcf_ratio") is None and not pcf_blocked:
        queries.append(("市现率", "近一年"))

    for indicator, period in queries:
        try:
            series_map[indicator] = _fetch_baidu_series(fn, sym, indicator, period)
        except Exception as e:
            errors.append(e)
            series_map[indicator] = []

    pe_rows = series_map.get("市盈率(TTM)") or []
    pb_rows = series_map.get("市净率") or []
    pcf_rows = series_map.get("市现率") or []
    if not (pe_rows or pb_rows or pcf_rows):
        if errors:
            raise errors[0]
        return False

    filled = False
    if pe_rows:
        last_date, last_pe = pe_rows[-1]
        filled |= _set_metric(env, "pe_ttm", last_pe, "akshare", period_type="ttm")
        filled |= _set_metric(env, "pe_ratio", last_pe, "akshare", period_type="ttm")
        if last_date and not env.get("as_of"):
            env["as_of"] = last_date
    if pb_rows:
        last_date, last_pb = pb_rows[-1]
        filled |= _set_metric(env, "pb_ratio", last_pb, "akshare", period_type="spot")
        if last_date and not env.get("as_of"):
            env["as_of"] = last_date
    if pcf_rows and not pcf_blocked:
        filled |= _set_metric(env, "pcf_ratio", pcf_rows[-1][1],
                              "akshare", period_type="ttm")

    pe_hist = [v for _, v in pe_rows]
    pb_hist = [v for _, v in pb_rows]
    if pe_hist or pb_hist:
        env["historical"] = {
            "pe_series": pe_hist,
            "pb_series": pb_hist,
            "period_type": "ttm",
            "window_label": f"{max(len(pe_hist), len(pb_hist))}d_baidu",
            "source": "akshare",
        }

    if filled or env.get("historical"):
        env["missing"].pop("enrichment", None)
        env["source"] = (f"{env['source']}+akshare" if env["source"]
                         and "akshare" not in env["source"]
                         else (env["source"] or "akshare"))
    return bool(filled or env.get("historical"))


_EXTRA_FETCHERS = {
    "yfinance": _val_yfinance,
    "akshare": _val_akshare_a,
}


def fetch_valuation(market: str, code: str, realtime: dict = None,
                    fundamentals: dict = None, as_of: str = None,
                    fetch_extra: bool = False) -> dict:
    """Assemble the unified N-05 valuation envelope; never raises, never guesses.

    Local data (*realtime* and *fundamentals*) are merged first with zero
    network calls. When *fetch_extra* is True, additional metrics (EV/EBITDA,
    PS, PCF, dividend yield, historical series) are queried along
    `_VALUATION_EXTRA_CHAIN`; failures are logged and degraded gracefully.
    """
    env = _envelope(market, code)
    if as_of:
        env["as_of"] = str(as_of)

    _merge_realtime(env, realtime)
    _merge_fundamentals(env, fundamentals)

    if fetch_extra:
        for name in _VALUATION_EXTRA_CHAIN.get(market, ()):
            # Stop early if all core metrics AND historical are already filled.
            missing_core = [k for k in VALUATION_METRIC_KEYS
                            if env["metrics"].get(k) is None]
            if not missing_core and env.get("historical"):
                break
            try:
                _EXTRA_FETCHERS[name](market, code, env)
            except Exception as e:
                _log(f"[{market}:{code}] {name} valuation enrichment failed: "
                     f"{type(e).__name__}: {str(e)[:120]}")
                env["missing"].setdefault(
                    "enrichment", f"{name} failed: {str(e)[:140]}")

    env["fetched_at"] = datetime.now().isoformat()
    return _finalize_envelope(env)


# ------------------------------------------------------------------
# Valuation analysis helpers
# ------------------------------------------------------------------

def _band_rank(value: float, thresholds: tuple) -> int:
    """Map a positive multiple to rank 1..5 using (low, reas, sl_exp, exp)."""
    lo, reas, sl_exp, exp = thresholds
    if value < lo:
        return 1
    if value <= reas:
        return 2
    if value <= sl_exp:
        return 3
    if value <= exp:
        return 4
    return 5


def _percentile_rank(series: list, current: float):
    """Empirical percentile in [0, 100] over positive historical values."""
    pos = [x for x in (_safe_num(v) for v in (series or [])) if x is not None and x > 0]
    if len(pos) < 5 or current is None or current <= 0:
        return None
    below_or_eq = sum(1 for x in pos if x <= current)
    return round(below_or_eq / len(pos) * 100.0, 2)


def _quantile(values: list, q: float):
    """Linear-interpolated quantile over a sorted non-empty list."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _effective_pe(env: dict):
    """Return (pe_value, pe_key, pe_period_type), preferring pe_ttm over pe_ratio."""
    m = env.get("metrics") or {}
    pt = env.get("metric_period_types") or {}
    if m.get("pe_ttm") is not None:
        return m["pe_ttm"], "pe_ttm", pt.get("pe_ttm") or "ttm"
    if m.get("pe_ratio") is not None:
        return m["pe_ratio"], "pe_ratio", pt.get("pe_ratio") or env.get("period_type")
    return None, None, None


def _check_abnormals(eff_pe, metrics: dict) -> dict:
    """Flag non-positive multiples so they are never scored as cheap."""
    abnormals = {}
    if eff_pe is not None and eff_pe <= 0:
        abnormals["pe"] = ("negative_earnings" if eff_pe < 0 else "zero_pe")
    for short_key, metric_key, neg_label in (
        ("pb", "pb_ratio", "negative_or_zero_book_value"),
        ("ps", "ps_ratio", "non_positive_sales_multiple"),
        ("pcf", "pcf_ratio", "negative_or_zero_operating_cash_flow"),
        ("ev_ebitda", "ev_ebitda", "negative_or_zero_ebitda"),
    ):
        v = metrics.get(metric_key)
        if v is not None and v <= 0:
            abnormals[short_key] = neg_label
    return abnormals


def _periods_compatible(p1, p2) -> bool:
    """True unless both sides specify distinct incompatible flow periods."""
    n1, n2 = _norm_period_type(p1), _norm_period_type(p2)
    if not n1 or not n2 or n1 == "spot" or n2 == "spot":
        return True
    return n1 == n2


def _compare_reference(label: str, ref: dict, stock_multiples: dict,
                       stock_currency, stock_period_type,
                       comparability: dict) -> dict:
    """Compare stock multiples against a peer or market benchmark with guards."""
    name_key = "peer_name" if label == "peer" else "benchmark_name"
    base = {
        "status": "unavailable",
        "comparable": False,
        name_key: None,
        "currency": None,
        "period_type": None,
        "relative_diff_pct": {},
        "verdict": None,
        "reason": f"no {label} benchmark provided",
    }
    if not isinstance(ref, dict) or not ref:
        return base

    ref_curr = _norm_currency(ref.get("currency"))
    ref_period = _norm_period_type(ref.get("period_type"))
    base[name_key] = ref.get("name")
    base["currency"] = ref_curr
    base["period_type"] = ref_period

    # Guard 1: currency mismatch across markets.
    if stock_currency and ref_curr and stock_currency != ref_curr:
        reason = (f"{label} comparison not comparable: currency mismatch "
                  f"({stock_currency} vs {ref_curr})")
        base["status"] = "not_comparable"
        base["reason"] = reason
        comparability["currency_mismatch"] = True
        comparability["not_comparable_fields"].append(f"{label}_comparison")
        comparability["warnings"].append(reason)
        return base

    # Guard 2: period_type mismatch (e.g. TTM vs annual).
    if not _periods_compatible(stock_period_type, ref_period):
        reason = (f"{label} comparison not comparable: period_type mismatch "
                  f"({stock_period_type} vs {ref_period})")
        base["status"] = "not_comparable"
        base["reason"] = reason
        comparability["period_mismatch"] = True
        comparability["not_comparable_fields"].append(f"{label}_comparison")
        comparability["warnings"].append(reason)
        return base

    diffs = {}
    ref_map = (
        ("pe", ("pe_ttm", "pe_ratio", "pe")),
        ("pb", ("pb_ratio", "pb")),
        ("ps", ("ps_ratio", "ps")),
        ("ev_ebitda", ("ev_ebitda",)),
    )
    for short_k, aliases in ref_map:
        sv = stock_multiples.get(short_k)
        if sv is None or sv <= 0:
            continue
        rv = None
        for a in aliases:
            cand = _safe_num(ref.get(a))
            if cand is not None and cand > 0:
                rv = cand
                break
        if rv is not None:
            diffs[short_k] = round((sv - rv) / rv * 100.0, 2)

    if not diffs:
        base["status"] = "unavailable"
        base["reason"] = f"no overlapping positive multiples for {label} comparison"
        return base

    avg_diff = sum(diffs.values()) / len(diffs)
    if avg_diff <= -15.0:
        verdict = "discount"
    elif avg_diff >= 15.0:
        verdict = "premium"
    else:
        verdict = "inline"

    base.update({
        "status": "ok",
        "comparable": True,
        "relative_diff_pct": diffs,
        "verdict": verdict,
        "reason": None,
    })
    return base


def _analyze_historical(historical: dict, eff_pe, pe_period, pb,
                        comparability: dict) -> dict:
    """Compute historical PE/PB percentiles with period comparability check."""
    base = {
        "status": "unavailable",
        "comparable": False,
        "window_label": None,
        "period_type": None,
        "pe_percentile": None,
        "pb_percentile": None,
        "reason": "no historical valuation series provided",
    }
    if not isinstance(historical, dict) or not historical:
        return base

    h_period = _norm_period_type(historical.get("period_type"))
    base["window_label"] = historical.get("window_label")
    base["period_type"] = h_period

    if eff_pe is not None and eff_pe > 0 and historical.get("pe_series"):
        if not _periods_compatible(pe_period, h_period):
            reason = (f"historical PE percentile not comparable: period_type "
                      f"mismatch ({pe_period} vs {h_period})")
            base["status"] = "not_comparable"
            base["reason"] = reason
            comparability["period_mismatch"] = True
            comparability["not_comparable_fields"].append("historical_percentile")
            comparability["warnings"].append(reason)
            return base

    pe_pct = _percentile_rank(historical.get("pe_series"), eff_pe)
    pb_pct = _percentile_rank(historical.get("pb_series"), pb)
    if pe_pct is None and pb_pct is None:
        base["reason"] = ("insufficient positive historical observations "
                          "or non-positive current multiples")
        return base

    base.update({
        "status": "ok",
        "comparable": True,
        "pe_percentile": pe_pct,
        "pb_percentile": pb_pct,
        "reason": None,
    })
    return base


def _analyze_peg(eff_pe, pe_period, fundamentals, comparability: dict) -> dict:
    """Growth-adjusted valuation (PEG = PE / profit_growth_pct)."""
    base = {
        "status": "unavailable",
        "peg": None,
        "pe_used": eff_pe,
        "growth_pct_used": None,
        "label": None,
        "period_note": None,
        "reason": None,
    }
    if eff_pe is None:
        base["reason"] = "PE unavailable"
        return base
    if eff_pe <= 0:
        base["status"] = "not_applicable"
        base["reason"] = "PE is non-positive (negative/zero earnings)"
        return base

    fdata = _extract_fund_data(fundamentals)
    growth = _safe_num(((fdata or {}).get("metrics") or {}).get("profit_growth_pct"))
    base["growth_pct_used"] = growth
    if growth is None:
        base["reason"] = "profit growth unavailable"
        return base
    if growth <= 0:
        base["status"] = "not_applicable"
        base["reason"] = "profit growth is non-positive; PEG not meaningful"
        return base

    peg = round(eff_pe / growth, 4)
    if peg < 1.0:
        label = "attractive"
    elif peg <= 1.5:
        label = "reasonable"
    elif peg <= 2.5:
        label = "stretched"
    else:
        label = "expensive"

    f_period = _norm_period_type((fdata or {}).get("period_type"))
    period_note = None
    if pe_period and f_period and not _periods_compatible(pe_period, f_period):
        period_note = (f"approximate: combines {pe_period} PE with "
                       f"{f_period} profit growth")
        comparability["warnings"].append(f"PEG {period_note}")

    base.update({
        "status": "ok",
        "peg": peg,
        "label": label,
        "period_note": period_note,
        "reason": None,
    })
    return base


def _compute_valuation_range(price, currency, eff_pe, pb,
                             historical: dict, hist_res: dict,
                             peer: dict, peer_res: dict):
    """Derive a conservative fair-value range {low, mid, high, ...} or None.

    Priority:
      1. Historical multiple IQR (25th / 50th / 75th) when comparable.
      2. Comparable peer multiple (+/-15% band around peer-implied price).
      3. Generic reasonable PE/PB multiple bands (explicitly marked generic).
    Never fabricates a range when price or positive multiples are absent.
    """
    p = _safe_num(price)
    if p is None or p <= 0:
        return None, None

    # 1. Historical multiple band (IQR).
    if hist_res.get("comparable") and isinstance(historical, dict):
        bands = []
        basis_parts = []
        if eff_pe is not None and eff_pe > 0 and historical.get("pe_series"):
            pos = [x for x in (_safe_num(v) for v in historical["pe_series"])
                   if x is not None and x > 0]
            if len(pos) >= 5:
                eps = p / eff_pe
                q25, q50, q75 = _quantile(pos, 0.25), _quantile(pos, 0.50), _quantile(pos, 0.75)
                bands.append((eps * q25, eps * q50, eps * q75))
                basis_parts.append(f"historical PE IQR ({q25:.1f}x–{q75:.1f}x)")
        if pb is not None and pb > 0 and historical.get("pb_series"):
            pos = [x for x in (_safe_num(v) for v in historical["pb_series"])
                   if x is not None and x > 0]
            if len(pos) >= 5:
                bvps = p / pb
                q25, q50, q75 = _quantile(pos, 0.25), _quantile(pos, 0.50), _quantile(pos, 0.75)
                bands.append((bvps * q25, bvps * q50, bvps * q75))
                basis_parts.append(f"historical PB IQR ({q25:.2f}x–{q75:.2f}x)")
        if bands:
            lo = round(sum(b[0] for b in bands) / len(bands), 2)
            mid = round(sum(b[1] for b in bands) / len(bands), 2)
            hi = round(sum(b[2] for b in bands) / len(bands), 2)
            mos = round((mid - p) / mid * 100.0, 2) if mid > 0 else None
            return {
                "low": lo, "mid": mid, "high": hi,
                "currency": currency,
                "method": "historical_multiple_iqr",
                "basis": "; ".join(basis_parts),
            }, mos

    # 2. Comparable peer multiple band.
    if peer_res.get("comparable") and isinstance(peer, dict):
        mids = []
        basis_parts = []
        peer_pe = _safe_num(peer.get("pe_ttm") or peer.get("pe_ratio") or peer.get("pe"))
        if eff_pe is not None and eff_pe > 0 and peer_pe is not None and peer_pe > 0:
            mids.append(p * (peer_pe / eff_pe))
            basis_parts.append(f"peer PE {peer_pe:.1f}x")
        peer_pb = _safe_num(peer.get("pb_ratio") or peer.get("pb"))
        if pb is not None and pb > 0 and peer_pb is not None and peer_pb > 0:
            mids.append(p * (peer_pb / pb))
            basis_parts.append(f"peer PB {peer_pb:.2f}x")
        if mids:
            mid = round(sum(mids) / len(mids), 2)
            lo = round(mid * 0.85, 2)
            hi = round(mid * 1.15, 2)
            mos = round((mid - p) / mid * 100.0, 2) if mid > 0 else None
            return {
                "low": lo, "mid": mid, "high": hi,
                "currency": currency,
                "method": "peer_multiple_band",
                "basis": f"±15% around {', '.join(basis_parts)}",
            }, mos

    # 3. Generic reasonable multiple band fallback.
    bands = []
    basis_parts = []
    if eff_pe is not None and eff_pe > 0:
        eps = p / eff_pe
        b = _GENERIC_FAIR_BANDS["pe"]
        bands.append((eps * b[0], eps * b[1], eps * b[2]))
        basis_parts.append(f"generic reasonable PE {b[0]:.0f}x–{b[2]:.0f}x")
    if pb is not None and pb > 0:
        bvps = p / pb
        b = _GENERIC_FAIR_BANDS["pb"]
        bands.append((bvps * b[0], bvps * b[1], bvps * b[2]))
        basis_parts.append(f"generic reasonable PB {b[0]:.1f}x–{b[2]:.1f}x")
    if bands:
        lo = round(sum(b[0] for b in bands) / len(bands), 2)
        mid = round(sum(b[1] for b in bands) / len(bands), 2)
        hi = round(sum(b[2] for b in bands) / len(bands), 2)
        mos = round((mid - p) / mid * 100.0, 2) if mid > 0 else None
        return {
            "low": lo, "mid": mid, "high": hi,
            "currency": currency,
            "method": "generic_multiple_band",
            "basis": (f"implied from current EPS/BVPS under {', '.join(basis_parts)}; "
                      f"refine with historical/peer data"),
        }, mos

    return None, None


def analyze_valuation(val_env: dict = None, fundamentals: dict = None,
                      historical: dict = None, peer: dict = None,
                      market_benchmark: dict = None) -> dict:
    """Run full N-05 valuation workflow on a `fetch_valuation` envelope.

    Never raises; always outputs a classification strictly inside
    `VALUATION_CLASSES`. Missing or abnormal data degrade `classification`
    and `confidence_impact` rather than fabricating cheapness.
    """
    if not isinstance(val_env, dict):
        return {
            "classification": "INSUFFICIENT_DATA",
            "confidence_impact": "major",
            "metrics": {k: None for k in VALUATION_METRIC_KEYS},
            "metric_grades": {},
            "abnormal_metrics": {},
            "comparability": {
                "currency": None, "financial_currency": None,
                "period_type": None, "currency_mismatch": False,
                "period_mismatch": False, "not_comparable_fields": [],
                "warnings": ["no valuation envelope provided"],
            },
            "historical_percentile": {
                "status": "unavailable", "comparable": False,
                "window_label": None, "period_type": None,
                "pe_percentile": None, "pb_percentile": None,
                "reason": "no valuation envelope provided",
            },
            "peer_comparison": {
                "status": "unavailable", "comparable": False,
                "peer_name": None, "currency": None, "period_type": None,
                "relative_diff_pct": {}, "verdict": None,
                "reason": "no peer benchmark provided",
            },
            "market_comparison": {
                "status": "unavailable", "comparable": False,
                "benchmark_name": None, "currency": None, "period_type": None,
                "relative_diff_pct": {}, "verdict": None,
                "reason": "no market benchmark provided",
            },
            "growth_adjusted": {
                "status": "unavailable", "peg": None, "pe_used": None,
                "growth_pct_used": None, "label": None,
                "period_note": None, "reason": "PE unavailable",
            },
            "valuation_range": None,
            "margin_of_safety_pct": None,
            "evidence": [],
            "warnings": ["valuation unavailable: no valuation data provided"],
        }

    metrics = dict(val_env.get("metrics") or {})
    qcurr = _norm_currency(val_env.get("currency"))
    fdata = _extract_fund_data(fundamentals)
    fcurr = _norm_currency(val_env.get("financial_currency")
                           or (fdata or {}).get("currency"))
    eff_pe, pe_key, pe_period = _effective_pe(val_env)
    pb = _safe_num(metrics.get("pb_ratio"))
    ps = _safe_num(metrics.get("ps_ratio"))
    pcf = _safe_num(metrics.get("pcf_ratio"))
    ev_ebitda = _safe_num(metrics.get("ev_ebitda"))
    div_yield = _safe_num(metrics.get("dividend_yield_pct"))

    comparability = {
        "currency": qcurr,
        "financial_currency": fcurr,
        "period_type": val_env.get("period_type"),
        "currency_mismatch": False,
        "period_mismatch": False,
        "not_comparable_fields": [],
        "warnings": [],
    }
    if qcurr and fcurr and qcurr != fcurr:
        comparability["currency_mismatch"] = True
        comparability["warnings"].append(
            f"quote currency ({qcurr}) differs from financial reporting "
            f"currency ({fcurr}); verify FX alignment before cross-ratio use")

    abnormals = _check_abnormals(eff_pe, metrics)
    warnings = list(comparability["warnings"])
    for k, reason in abnormals.items():
        warnings.append(
            f"{k.upper()} is abnormal ({reason}): excluded from cheapness "
            f"scoring and fair-value range")

    usable_multiples = {}
    if eff_pe is not None and eff_pe > 0:
        usable_multiples["pe"] = eff_pe
    if pb is not None and pb > 0:
        usable_multiples["pb"] = pb
    if ps is not None and ps > 0:
        usable_multiples["ps"] = ps
    if pcf is not None and pcf > 0:
        usable_multiples["pcf"] = pcf
    if ev_ebitda is not None and ev_ebitda > 0:
        usable_multiples["ev_ebitda"] = ev_ebitda

    hist_input = historical if historical is not None else val_env.get("historical")
    hist_res = _analyze_historical(hist_input, eff_pe, pe_period, pb, comparability)
    peer_res = _compare_reference("peer", peer, usable_multiples,
                                  qcurr, pe_period or val_env.get("period_type"),
                                  comparability)
    mkt_res = _compare_reference("market", market_benchmark, usable_multiples,
                                 qcurr, pe_period or val_env.get("period_type"),
                                 comparability)
    peg_res = _analyze_peg(eff_pe, pe_period, fundamentals, comparability)

    # Sync any newly added comparability warnings into top-level warnings.
    for w in comparability["warnings"]:
        if w not in warnings:
            warnings.append(w)

    # Grade each usable multiple transparently.
    metric_grades = {}
    ranks = []
    evidence = []
    for short_k, val in usable_multiples.items():
        r = _band_rank(val, _MULTIPLE_BANDS[short_k])
        metric_grades[short_k] = _RANK_TO_CLASS[r]
        ranks.append(r)
        label_k = (f"{pe_key}({pe_period})" if short_k == "pe" and pe_period
                   else short_k.upper())
        evidence.append(f"{label_k} {val:.2f} -> {_RANK_TO_CLASS[r]}")

    if div_yield is not None and div_yield >= 0:
        evidence.append(f"dividend yield {div_yield:.2f}%")

    # Comparable secondary anchors contribute alongside core multiples.
    if hist_res.get("comparable"):
        hpcts = [p for p in (hist_res.get("pe_percentile"),
                             hist_res.get("pb_percentile")) if p is not None]
        if hpcts:
            avg_p = sum(hpcts) / len(hpcts)
            hr = _band_rank(avg_p, (20.0, 50.0, 75.0, 90.0))
            ranks.append(hr)
            evidence.append(
                f"historical percentile avg {avg_p:.1f}% -> {_RANK_TO_CLASS[hr]}")

    if peer_res.get("comparable") and peer_res.get("relative_diff_pct"):
        avg_diff = (sum(peer_res["relative_diff_pct"].values())
                    / len(peer_res["relative_diff_pct"]))
        pr = _band_rank(avg_diff, (-20.0, 10.0, 30.0, 60.0))
        ranks.append(pr)
        evidence.append(
            f"peer comparison {avg_diff:+.1f}% ({peer_res['verdict']}) -> "
            f"{_RANK_TO_CLASS[pr]}")

    if peg_res.get("status") == "ok" and peg_res.get("peg") is not None:
        peg_r = _band_rank(peg_res["peg"], (0.8, 1.3, 2.0, 3.0))
        ranks.append(peg_r)
        evidence.append(
            f"PEG {peg_res['peg']:.2f} ({peg_res['label']}) -> "
            f"{_RANK_TO_CLASS[peg_r]}")

    if not usable_multiples:
        classification = "INSUFFICIENT_DATA"
        confidence_impact = "major"
        if not warnings:
            warnings.append("valuation unavailable: no usable positive multiples")
    else:
        avg_rank = sum(ranks) / len(ranks)
        rounded = max(1, min(5, int(math.floor(avg_rank + 0.5))))
        classification = _RANK_TO_CLASS[rounded]
        if abnormals or comparability["currency_mismatch"] or comparability["period_mismatch"]:
            confidence_impact = "moderate"
        elif len(usable_multiples) < 2:
            confidence_impact = "minor"
        else:
            confidence_impact = "none"

    if classification not in VALUATION_CLASSES:  # defensive enum guard
        classification = "INSUFFICIENT_DATA"

    val_range, mos_pct = _compute_valuation_range(
        val_env.get("price"), qcurr, eff_pe, pb,
        hist_input, hist_res, peer, peer_res)

    return {
        "classification": classification,
        "confidence_impact": confidence_impact,
        "metrics": {k: metrics.get(k) for k in VALUATION_METRIC_KEYS},
        "metric_grades": metric_grades,
        "abnormal_metrics": abnormals,
        "comparability": comparability,
        "historical_percentile": hist_res,
        "peer_comparison": peer_res,
        "market_comparison": mkt_res,
        "growth_adjusted": peg_res,
        "valuation_range": val_range,
        "margin_of_safety_pct": mos_pct,
        "evidence": evidence,
        "warnings": warnings,
    }


def summary_text(analysis: dict) -> str:
    """One-line summary for logs and decision cards."""
    if not analysis:
        return "valuation unavailable (INSUFFICIENT_DATA)"
    cls = analysis.get("classification", "INSUFFICIENT_DATA")
    impact = analysis.get("confidence_impact", "major")
    rng = analysis.get("valuation_range")
    mos = analysis.get("margin_of_safety_pct")
    bits = [f"class={cls}", f"confidence_impact={impact}"]
    if rng:
        bits.append(f"range={rng['low']}-{rng['high']} {rng.get('currency') or ''}".strip())
    if mos is not None:
        bits.append(f"MoS={mos:+.1f}%")
    return "; ".join(bits)
