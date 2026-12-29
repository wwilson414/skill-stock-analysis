"""N-05 full valuation workflow + decision integration tests.

Covers the HANDOFF §17.2 N-05 acceptance points:
- strict enum classification in VALUATION_CLASSES;
- all fields missing -> INSUFFICIENT_DATA with major confidence_impact;
- abnormal negative/zero PE (and PB/PS/PCF/EV-EBITDA) never scored as LOW;
- cross-market currency mismatch (quote vs financials, stock vs peer/market);
- TTM vs annual period_type comparability guards;
- historical valuation percentile, peer/market comparison, PEG, valuation range
  and margin of safety;
- optional remote enrichment fallback chain (non-fatal);
- decision layer integration (confidence downgrade, gates, risks, long-term
  valuation range preference) and analyze_stock wiring.

All network sources are stubbed; nothing here hits the wire.
"""
import sys
import types

import numpy as np
import pandas as pd
import pytest

import stock_data_fetcher as sdf
import valuation as val


# ============================================================
# Shared helpers
# ============================================================

def _seg(n, a, b):
    return [float(x) for x in np.linspace(a, b, n)]


def _ohlcv(closes):
    return [{"date": f"2025-{i // 22 + 1:02d}-{i % 22 + 1:02d}",
             "open": c, "close": c, "high": c * 1.001,
             "low": c * 0.999, "volume": 1e6} for i, c in enumerate(closes)]


UP = _seg(156, 90, 110) + _seg(41, 110, 111.5) + [111.5, 111.3, 111.0]


def _raw(closes, rt=None):
    return {"ohlcv": _ohlcv(closes), "name": "TEST", "source": "tencent",
            "errors": [], "realtime": rt if rt is not None else {},
            "adjustment": "qfq"}


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": None, "rs_20d": None})
    monkeypatch.setattr(sdf, "fetch_upcoming_unlocks",
                        lambda code, within_days=60: [])
    monkeypatch.setattr(sdf, "calc_tradability",
                        lambda realtime, code, name="": {"limit_status": "normal"})


def _good_decision_input():
    score = {"total": 82.0, "signal": "strong_buy", "signal_cn": "Strong Buy",
             "buy_gates": [], "warnings": []}
    combo = {"phase": "uptrend_pullback", "primary": "comp_vol",
             "weight": 0.5, "gates": [], "gate_blocked": False,
             "combo_score": 1.2}
    indicators = {
        "ma": {"alignment": "bullish", "MA5": 100.0, "MA60": 95.0},
        "rsi": {"RSI6": 55.0, "RSI12": 58.0, "zone": "neutral"},
        "bias": {"bias_ma5": 1.0},
        "volume": {"vol_ratio": 1.2, "trend": "normal"},
        "macd": {"signal": "bullish"},
        "context": {"phase": "uptrend_pullback", "chg_20d_pct": 3.0,
                    "dist_ma60_pct": 5.0},
        "risk": {"rr_ratio": 2.5, "stop_suggested": 95.0,
                 "target_suggested": 125.0, "atr_pct": 2.0, "ann_vol_pct": 25.0},
        "tradability": {"limit_status": "normal"},
        "relative_strength": {"benchmark": "CSI 300", "rs_60d": 4.0},
        "events": {"upcoming_unlocks": [], "unlock_pct_30d": None,
                   "unlock_gate_status": "not_enabled"},
    }
    quality = {"level": "high", "score": 100, "confidence_impact": "none",
               "caveats": [], "missing_fields": []}
    return score, combo, indicators, quality


def _fund_wrap(profit_growth=None, revenue=None, ocf=None, net_profit=None,
               dividend_yield=None, currency="CNY", period_type="annual",
               overall="strong", impact="none"):
    return {
        "data": {
            "market": "cn_a", "code": "600519", "currency": currency,
            "source": "stub", "period_type": period_type,
            "report_period": "FY2024", "status": "partial",
            "metrics": {
                "revenue": revenue, "net_profit": net_profit,
                "profit_growth_pct": profit_growth, "ocf": ocf,
                "dividend_yield_pct": dividend_yield,
            },
            "missing": {},
        },
        "analysis": {
            "dimensions": {}, "overall": overall,
            "confidence_impact": impact, "warnings": [],
        },
    }


# ============================================================
# Classification enum & missing-data invariants
# ============================================================

def test_all_missing_returns_insufficient_data():
    v = val.fetch_valuation("cn_a", "600519", realtime={})
    a = val.analyze_valuation(v)

    assert v["status"] == "insufficient"
    assert a["classification"] == "INSUFFICIENT_DATA"
    assert a["confidence_impact"] == "major"
    assert a["valuation_range"] is None
    assert a["margin_of_safety_pct"] is None
    for k in val.VALUATION_METRIC_KEYS:
        assert k in v["missing"]


def test_none_envelope_returns_insufficient_data():
    a = val.analyze_valuation(None)
    assert a["classification"] == "INSUFFICIENT_DATA"
    assert a["confidence_impact"] == "major"


@pytest.mark.parametrize("pe,pb,ps,ev,expected", [
    (9.0, 0.9, 1.0, 6.0, "LOW"),
    (16.0, 1.8, 2.5, 11.0, "REASONABLE"),
    (27.0, 3.2, 5.5, 17.0, "SLIGHTLY_EXPENSIVE"),
    (40.0, 5.5, 9.5, 25.0, "EXPENSIVE"),
    (80.0, 12.0, 18.0, 45.0, "EXTREME"),
])
def test_classification_bands_across_multiples(pe, pb, ps, ev, expected):
    v = val.fetch_valuation("us", "AAPL", realtime={
        "price": 100.0, "pe_ttm": pe, "pb_ratio": pb,
        "ps_ratio": ps, "ev_ebitda": ev, "dividend_yield_pct": 1.5,
        "realtime_source": "yfinance",
    })
    a = val.analyze_valuation(v)

    assert a["classification"] in val.VALUATION_CLASSES
    assert a["classification"] == expected
    assert a["confidence_impact"] == "none"


# ============================================================
# Abnormal negative / zero multiples (never scored as cheap!)
# ============================================================

@pytest.mark.parametrize("bad_pe", [-25.0, -0.5, 0.0])
def test_negative_or_zero_pe_alone_is_insufficient_never_low(bad_pe):
    v = val.fetch_valuation("cn_a", "000001", realtime={
        "price": 20.0, "pe_ttm": bad_pe, "realtime_source": "tencent",
    })
    a = val.analyze_valuation(v)

    assert a["classification"] == "INSUFFICIENT_DATA"
    assert a["classification"] != "LOW"
    assert "pe" in a["abnormal_metrics"]
    assert a["growth_adjusted"]["status"] == "not_applicable"
    assert a["valuation_range"] is None


def test_negative_pe_with_valid_pb_flags_abnormal_and_degrades_confidence():
    v = val.fetch_valuation("cn_a", "000001", realtime={
        "price": 20.0, "pe_ttm": -12.5, "pb_ratio": 1.8,
        "realtime_source": "tencent",
    })
    a = val.analyze_valuation(v, fundamentals=_fund_wrap(profit_growth=25.0))

    assert a["classification"] == "REASONABLE"
    assert a["abnormal_metrics"]["pe"] == "negative_earnings"
    assert "pe" not in a["metric_grades"]
    assert a["metric_grades"]["pb"] == "REASONABLE"
    assert a["confidence_impact"] == "moderate"
    assert a["growth_adjusted"]["status"] == "not_applicable"
    assert any("PE is abnormal" in w for w in a["warnings"])


def test_negative_pb_and_ev_ebitda_excluded_from_scoring():
    v = val.fetch_valuation("us", "DIST", realtime={
        "price": 10.0, "pb_ratio": -2.0, "ev_ebitda": -5.0, "pcf_ratio": -8.0,
    })
    a = val.analyze_valuation(v)

    assert a["classification"] == "INSUFFICIENT_DATA"
    assert set(a["abnormal_metrics"]) == {"pb", "ev_ebitda", "pcf"}


# ============================================================
# Cross-market currency comparability
# ============================================================

def test_hk_quote_cny_financials_refuses_cross_currency_ratio_derivation():
    """HKD market_cap must NEVER be silently divided by CNY revenue/OCF."""
    fund_cny = _fund_wrap(revenue=100e9, ocf=20e9, net_profit=15e9,
                          currency="CNY", period_type="annual")
    v = val.fetch_valuation("cn_hk", "00700", realtime={
        "price": 380.0, "market_cap": 3500e9, "pe_ttm": 16.0, "pb_ratio": 2.9,
        "realtime_source": "tencent", "valuation_source": "yfinance",
    }, fundamentals=fund_cny)

    assert v["currency"] == "HKD"
    assert v["financial_currency"] == "CNY"
    assert v["metrics"]["ps_ratio"] is None
    assert v["metrics"]["pcf_ratio"] is None
    assert "currency mismatch" in v["missing"]["ps_ratio"]
    assert "currency mismatch" in v["missing"]["pcf_ratio"]

    a = val.analyze_valuation(v, fundamentals=fund_cny)
    assert a["comparability"]["currency_mismatch"] is True
    assert a["confidence_impact"] == "moderate"
    assert any("HKD" in w and "CNY" in w for w in a["comparability"]["warnings"])


def test_matching_currency_derives_ps_and_pcf_from_fundamentals():
    fund_cny = _fund_wrap(revenue=100e9, ocf=25e9, net_profit=20e9,
                          dividend_yield=2.5, currency="CNY", period_type="annual")
    v = val.fetch_valuation("cn_a", "600519", realtime={
        "price": 1500.0, "market_cap": 300e9, "pe_ratio": 15.0, "pb_ratio": 2.0,
        "realtime_source": "tencent",
    }, fundamentals=fund_cny)

    assert v["metrics"]["ps_ratio"] == pytest.approx(3.0)
    assert v["metrics"]["pcf_ratio"] == pytest.approx(12.0)
    assert v["metrics"]["dividend_yield_pct"] == pytest.approx(2.5)
    assert v["period_type"] == "mixed"  # dynamic pe_ratio + annual derived ps/pcf


def test_peer_and_market_currency_mismatch_marked_not_comparable():
    v = val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 18.0, "pb_ratio": 2.0,
        "realtime_source": "yfinance",
    })
    peer_usd = {"name": "US Peer", "currency": "USD", "period_type": "ttm",
                "pe_ttm": 25.0, "pb_ratio": 4.0}
    mkt_hkd = {"name": "HSI", "currency": "HKD", "period_type": "ttm",
               "pe_ttm": 10.0}
    a = val.analyze_valuation(v, peer=peer_usd, market_benchmark=mkt_hkd)

    assert a["peer_comparison"]["status"] == "not_comparable"
    assert a["peer_comparison"]["comparable"] is False
    assert a["market_comparison"]["status"] == "not_comparable"
    assert a["market_comparison"]["comparable"] is False
    assert "peer_comparison" in a["comparability"]["not_comparable_fields"]
    assert "market_comparison" in a["comparability"]["not_comparable_fields"]
    assert a["comparability"]["currency_mismatch"] is True
    assert a["confidence_impact"] == "moderate"


# ============================================================
# TTM vs Annual period-type comparability
# ============================================================

def test_ttm_vs_annual_peer_and_historical_flagged_not_comparable():
    v = val.fetch_valuation("us", "AAPL", realtime={
        "price": 200.0, "pe_ttm": 24.0, "pb_ratio": 3.0,
        "realtime_source": "yfinance",
    })
    peer_annual = {"name": "MSFT", "currency": "USD", "period_type": "annual",
                   "pe_ratio": 28.0}
    hist_annual = {"pe_series": [15, 18, 20, 22, 25, 28],
                   "period_type": "annual", "window_label": "6Y"}
    a = val.analyze_valuation(v, historical=hist_annual, peer=peer_annual)

    assert a["peer_comparison"]["status"] == "not_comparable"
    assert a["historical_percentile"]["status"] == "not_comparable"
    assert a["comparability"]["period_mismatch"] is True
    assert "peer_comparison" in a["comparability"]["not_comparable_fields"]
    assert "historical_percentile" in a["comparability"]["not_comparable_fields"]
    assert a["confidence_impact"] == "moderate"


def test_peg_notes_ttm_pe_with_annual_growth_and_computes_ratio():
    v = val.fetch_valuation("us", "AAPL", realtime={
        "price": 200.0, "pe_ttm": 20.0, "pb_ratio": 2.0,
        "realtime_source": "yfinance",
    })
    fund = _fund_wrap(profit_growth=25.0, currency="USD", period_type="annual")
    a = val.analyze_valuation(v, fundamentals=fund)

    assert a["growth_adjusted"]["status"] == "ok"
    assert a["growth_adjusted"]["peg"] == pytest.approx(0.8)
    assert a["growth_adjusted"]["label"] == "attractive"
    assert "ttm" in (a["growth_adjusted"]["period_note"] or "")
    assert "annual" in (a["growth_adjusted"]["period_note"] or "")


def test_peg_negative_growth_is_not_applicable():
    v = val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 15.0, "pb_ratio": 2.0,
    })
    a = val.analyze_valuation(v, fundamentals=_fund_wrap(profit_growth=-10.0))
    assert a["growth_adjusted"]["status"] == "not_applicable"
    assert a["growth_adjusted"]["peg"] is None


# ============================================================
# Historical percentile, peer comparison, valuation range & MoS
# ============================================================

def test_historical_percentile_and_iqr_valuation_range():
    v = val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 15.0, "pb_ratio": 2.0,
        "realtime_source": "yfinance",
    })
    # Include a negative outlier in history -> must be filtered out cleanly.
    hist = {
        "pe_series": [-5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0, 50.0],
        "period_type": "ttm", "window_label": "3Y",
    }
    a = val.analyze_valuation(v, historical=hist)

    assert a["historical_percentile"]["status"] == "ok"
    assert a["historical_percentile"]["comparable"] is True
    assert a["historical_percentile"]["pe_percentile"] == pytest.approx(22.22, abs=0.05)

    rng = a["valuation_range"]
    assert rng is not None
    assert rng["method"] == "historical_multiple_iqr"
    assert rng["currency"] == "CNY"
    # EPS = 100 / 15 = 6.6667; median PE of 10..50 is 30 -> mid = 200.0
    assert rng["mid"] == pytest.approx(200.0, abs=0.5)
    assert rng["low"] < rng["mid"] < rng["high"]
    # Trading at 100 vs mid 200 -> +50% margin of safety
    assert a["margin_of_safety_pct"] == pytest.approx(50.0, abs=0.5)


def test_peer_comparison_and_peer_range_when_comparable():
    v = val.fetch_valuation("us", "AAPL", realtime={
        "price": 100.0, "pe_ttm": 20.0, "pb_ratio": 2.0,
        "realtime_source": "yfinance",
    })
    peer = {"name": "Peer Median", "currency": "USD", "period_type": "ttm",
            "pe_ttm": 25.0, "pb_ratio": 2.5}
    a = val.analyze_valuation(v, peer=peer)

    assert a["peer_comparison"]["status"] == "ok"
    assert a["peer_comparison"]["verdict"] == "discount"
    assert a["peer_comparison"]["relative_diff_pct"]["pe"] == pytest.approx(-20.0)
    assert a["valuation_range"]["method"] == "peer_multiple_band"
    assert a["valuation_range"]["mid"] == pytest.approx(125.0)
    assert a["margin_of_safety_pct"] == pytest.approx(20.0)


def test_generic_valuation_range_fallback_and_negative_mos():
    v = val.fetch_valuation("us", "EXP", realtime={
        "price": 100.0, "pe_ttm": 34.0, "realtime_source": "yfinance",
    })
    a = val.analyze_valuation(v)
    rng = a["valuation_range"]
    assert rng["method"] == "generic_multiple_band"
    # Generic PE mid = 17 -> mid fair value = 50 -> MoS = -100%
    assert rng["mid"] == pytest.approx(50.0, abs=0.2)
    assert a["margin_of_safety_pct"] == pytest.approx(-100.0, abs=0.5)


# ============================================================
# Optional remote enrichment (yfinance / akshare fallback)
# ============================================================

def test_fetch_valuation_extra_yfinance_and_currency_guard(monkeypatch):
    class FakeTicker:
        info = {
            "currency": "HKD",
            "financialCurrency": "CNY",
            "currentPrice": 380.0,
            "marketCap": 3500e9,
            "trailingPE": 16.5,
            "priceToBook": 2.8,
            "priceToSalesTrailing12Months": 4.5,
            "enterpriseToEbitda": 11.2,
            "dividendYield": 0.012,
            "operatingCashflow": 250e9,
        }

    fake_yf = types.ModuleType("yfinance")
    fake_yf.Ticker = lambda sym: FakeTicker()
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)
    monkeypatch.setitem(val._EXTRA_FETCHERS, "akshare", lambda *a, **k: False)

    v = val.fetch_valuation("cn_hk", "00700", realtime={}, fetch_extra=True)
    assert v["metrics"]["pe_ttm"] == pytest.approx(16.5)
    assert v["metrics"]["pb_ratio"] == pytest.approx(2.8)
    assert v["metrics"]["ps_ratio"] == pytest.approx(4.5)
    assert v["metrics"]["ev_ebitda"] == pytest.approx(11.2)
    assert v["metrics"]["dividend_yield_pct"] == pytest.approx(1.2)
    # HKD marketCap / CNY operatingCashflow must be blocked
    assert v["metrics"]["pcf_ratio"] is None
    assert "currency mismatch" in v["missing"]["pcf_ratio"]


def test_yfinance_dividend_yield_already_percentage_not_multiplied_by_100(monkeypatch):
    def _run_with(info_dict):
        class FakeTicker:
            info = info_dict

        fake_yf = types.ModuleType("yfinance")
        fake_yf.Ticker = lambda sym: FakeTicker()
        monkeypatch.setitem(sys.modules, "yfinance", fake_yf)
        monkeypatch.setitem(val._EXTRA_FETCHERS, "akshare", lambda *a, **k: False)
        return val.fetch_valuation("cn_a", "002032", realtime={}, fetch_extra=True)

    v1 = _run_with({
        "currency": "CNY", "currentPrice": 58.11, "trailingPE": 23.06,
        "dividendYield": 4.7, "trailingAnnualDividendYield": 0.047,
    })
    assert v1["metrics"]["dividend_yield_pct"] == pytest.approx(4.7)

    v2 = _run_with({
        "currency": "CNY", "currentPrice": 58.11, "trailingPE": 23.06,
        "dividendYield": 4.7,
    })
    assert v2["metrics"]["dividend_yield_pct"] == pytest.approx(4.7)


def test_fetch_valuation_extra_akshare_baidu_fallback_when_lg_absent(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("yfinance blocked")

    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", boom)
    pe_df = pd.DataFrame({
        "date": ["2025-01-02", "2025-01-03", "2025-01-06",
                 "2025-01-07", "2025-01-08", "2025-01-09"],
        "value": [14.0, 15.0, 16.0, 17.0, 18.0, 16.5],
    })
    pb_df = pd.DataFrame({
        "date": ["2025-01-02", "2025-01-03", "2025-01-06",
                 "2025-01-07", "2025-01-08", "2025-01-09"],
        "value": [1.8, 1.9, 2.0, 2.1, 2.2, 2.0],
    })
    pcf_df = pd.DataFrame({
        "date": ["2025-01-08", "2025-01-09"],
        "value": [12.0, 13.5],
    })

    def fake_baidu(symbol, indicator, period="近一年"):
        if indicator == "市盈率(TTM)":
            return pe_df
        if indicator == "市净率":
            return pb_df
        if indicator == "市现率":
            return pcf_df
        return pd.DataFrame()

    fake_ak = types.ModuleType("akshare")
    fake_ak.stock_zh_valuation_baidu = fake_baidu
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    v = val.fetch_valuation("cn_a", "002032", realtime={"price": 58.11},
                            fetch_extra=True)
    assert v["metrics"]["pe_ttm"] == pytest.approx(16.5)
    assert v["metrics"]["pb_ratio"] == pytest.approx(2.0)
    assert v["metrics"]["pcf_ratio"] == pytest.approx(13.5)
    assert v["historical"] is not None
    assert v["historical"]["window_label"] == "6d_baidu"
    assert len(v["historical"]["pe_series"]) == 6
    assert "enrichment" not in v["missing"]

    a = val.analyze_valuation(v)
    assert a["historical_percentile"]["status"] == "ok"
    assert a["valuation_range"]["method"] == "historical_multiple_iqr"


def test_fetch_valuation_extra_hk_and_us_baidu_history(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("yfinance skipped")

    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", boom)
    seen = []

    def fake_baidu(symbol, indicator, period="近三年"):
        seen.append((symbol, indicator))
        return pd.DataFrame({
            "date": ["2025-01-02", "2025-01-03", "2025-01-06",
                     "2025-01-07", "2025-01-08", "2025-01-09"],
            "value": [14.0, 15.0, 16.0, 17.0, 18.0, 16.0],
        })

    fake_ak = types.ModuleType("akshare")
    fake_ak.stock_hk_valuation_baidu = fake_baidu
    fake_ak.stock_us_valuation_baidu = fake_baidu
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    v_hk = val.fetch_valuation("cn_hk", "700", realtime={"price": 400.0},
                               fetch_extra=True)
    assert v_hk["historical"] is not None
    assert ("00700", "市盈率(TTM)") in seen

    v_us = val.fetch_valuation("us", "aapl", realtime={"price": 200.0},
                               fetch_extra=True)
    assert v_us["historical"] is not None
    assert ("AAPL", "市盈率(TTM)") in seen


def test_fetch_valuation_extra_akshare_fallback_with_history(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("yfinance blocked")

    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", boom)
    df = pd.DataFrame({
        "trade_date": ["2025-01-02", "2025-01-03", "2025-01-06",
                       "2025-01-07", "2025-01-08", "2025-01-09"],
        "pe_ttm": [14.0, 15.0, 16.0, 17.0, 18.0, 16.5],
        "pb": [1.8, 1.9, 2.0, 2.1, 2.2, 2.0],
        "ps_ttm": [2.0, 2.1, 2.2, 2.3, 2.4, 2.2],
        "dv_ttm": [2.5, 2.5, 2.4, 2.4, 2.3, 2.4],
    })
    fake_ak = types.ModuleType("akshare")
    fake_ak.stock_a_indicator_lg = lambda symbol: df
    monkeypatch.setitem(sys.modules, "akshare", fake_ak)

    v = val.fetch_valuation("cn_a", "600519", realtime={"price": 1500.0},
                            fetch_extra=True)
    assert v["metrics"]["pe_ttm"] == pytest.approx(16.5)
    assert v["metrics"]["dividend_yield_pct"] == pytest.approx(2.4)
    assert v["historical"] is not None
    assert len(v["historical"]["pe_series"]) == 6

    a = val.analyze_valuation(v)
    assert a["historical_percentile"]["status"] == "ok"
    assert a["classification"] == "REASONABLE"


def test_fetch_valuation_extra_total_failure_is_non_fatal(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("all down")

    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", boom)
    monkeypatch.setitem(val._EXTRA_FETCHERS, "akshare", boom)

    v = val.fetch_valuation("cn_a", "600519", realtime={}, fetch_extra=True)
    assert v["status"] == "insufficient"
    assert "enrichment" in v["missing"]


# ============================================================
# Decision integration + analyze_stock wiring
# ============================================================

def test_decision_confidence_downgraded_by_insufficient_valuation():
    score, combo, indicators, quality = _good_decision_input()
    v_insuff = {"data": val.fetch_valuation("cn_a", "600519", realtime={}),
                "analysis": val.analyze_valuation(val.fetch_valuation("cn_a", "600519", realtime={}))}
    d = sdf.build_decision("cn_a", score, combo, indicators, quality,
                           valuation=v_insuff)

    assert d["confidence"] == "medium"
    assert "INSUFFICIENT_DATA" in (d["data_quality_warning"] or "")
    assert any(r["category"] == "valuation" for r in d["key_risks"])


def test_decision_long_term_blocked_on_insufficient_or_expensive_valuation():
    score, combo, indicators, quality = _good_decision_input()
    fund_ok = _fund_wrap(overall="strong", impact="none")

    v_insuff = val.analyze_valuation(val.fetch_valuation("cn_a", "600519", realtime={}))
    d_insuff = sdf.build_decision("cn_a", score, combo, indicators, quality,
                                  horizon="long_term", fundamentals=fund_ok,
                                  valuation=v_insuff)
    assert d_insuff["state"] == "WATCHLIST"
    assert any("INSUFFICIENT_DATA" in g for g in d_insuff["hard_gates"])

    v_exp = val.analyze_valuation(val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 42.0, "pb_ratio": 5.5, "realtime_source": "yfinance",
    }))
    d_exp = sdf.build_decision("cn_a", score, combo, indicators, quality,
                               horizon="long_term", fundamentals=fund_ok,
                               valuation=v_exp)
    assert d_exp["state"] == "WATCHLIST"
    assert any(r["category"] == "valuation" and r["severity"] == "high"
               for r in d_exp["key_risks"])

    v_ext = val.analyze_valuation(val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 90.0, "pb_ratio": 12.0, "realtime_source": "yfinance",
    }))
    d_ext = sdf.build_decision("cn_a", score, combo, indicators, quality,
                               horizon="long_term", fundamentals=fund_ok,
                               valuation=v_ext)
    assert d_ext["state"] == "AVOID"
    assert any(r["category"] == "valuation" and r["severity"] == "critical"
               for r in d_ext["key_risks"])


def test_decision_extreme_valuation_blocks_technical_buy_candidate():
    score, combo, indicators, quality = _good_decision_input()
    v_ext = val.analyze_valuation(val.fetch_valuation("us", "BUB", realtime={
        "price": 100.0, "pe_ttm": 120.0, "pb_ratio": 15.0, "realtime_source": "yfinance",
    }))
    d = sdf.build_decision("us", score, combo, indicators, quality,
                           horizon="technical", valuation=v_ext)
    assert d["state"] != "BUY_CANDIDATE"
    assert any("EXTREME" in g for g in d["hard_gates"])


def test_decision_long_term_prefers_valuation_range_over_target_price():
    score, combo, indicators, quality = _good_decision_input()
    fund_ok = _fund_wrap(overall="strong", impact="none")
    v_low = val.analyze_valuation(val.fetch_valuation("cn_a", "600519", realtime={
        "price": 100.0, "pe_ttm": 10.0, "pb_ratio": 1.1, "realtime_source": "yfinance",
    }))
    d = sdf.build_decision("cn_a", score, combo, indicators, quality,
                           horizon="long_term", fundamentals=fund_ok,
                           valuation=v_low)

    assert d["state"] == "BUY_CANDIDATE"
    assert d["confidence"] == "high"
    action = d["suggested_action_range"]
    assert action["valuation_range"] is not None
    assert action["preferred_guidance"] == "valuation_range"
    assert any("valuation LOW" in e for e in d["supporting_evidence"])


def test_analyze_stock_attaches_valuation_locally_and_survives_extra_failure(env, monkeypatch):
    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: _raw(UP, {
        "price": 111.0, "pe_ratio": 15.0, "pb_ratio": 2.0,
        "realtime_source": "tencent",
    }))
    out = sdf.analyze_stock("600519")
    assert out["valuation"] is not None
    assert out["valuation"]["analysis"]["classification"] == "REASONABLE"
    assert out["valuation"]["analysis"]["valuation_range"] is not None

    # Now make remote extra enrichment fail -> analyze_stock must still succeed.
    def boom(*a, **k):
        raise RuntimeError("remote down")

    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", boom)
    monkeypatch.setitem(val._EXTRA_FETCHERS, "akshare", boom)
    out2 = sdf.analyze_stock("600519", fetch_valuation=True)
    assert out2["valuation"]["analysis"]["classification"] == "REASONABLE"
    assert "trend_score" in out2


def test_summary_text_formats_cleanly():
    v = val.fetch_valuation("us", "AAPL", realtime={
        "price": 100.0, "pe_ttm": 15.0, "pb_ratio": 2.0,
    })
    s = val.summary_text(val.analyze_valuation(v))
    assert "class=REASONABLE" in s
    assert "range=" in s
    assert "MoS=" in s
