"""N-10 hard gates, long-term exception, and cross-market end-to-end contract tests.

Covers HANDOFF §17.3 N-10 acceptance points:
- RSI > 80 and MA5 bias > 5% can NEVER yield `BUY_CANDIDATE` across scores,
  alignments, phases, and horizons (technical or long-term);
- Long-term exception: weak technicals (`downtrend_decline` / `strong_bearish`)
  yield `STRONG_AVOID` in technical mode, but `WATCHLIST` / `SMALL_POSITION_ONLY`
  in long-term mode when fundamentals and valuation are supportive (while still
  reverting to `AVOID`/`STRONG_AVOID` when fundamentals are weak or valuation
  is `EXTREME`);
- Cross-market end-to-end CLI contract (`600519.SH,0700.HK,AAPL`) with
  `--fundamentals`, `--valuation`, `--portfolio`, `--fx-rates`, `--thesis-db`,
  and `--report`: verifies unified JSON envelope, currencies, market_rules,
  data_quality, fundamentals, valuation, 9-category risk_analysis,
  user_portfolio, portfolio_fit, thesis_review, report_markdown, disclaimer;
- Partial failure & degraded data end-to-end CLI contract (`600519,0700.HK,INVALID_999`):
  verifies `success=False`, `status="partial"`, structured `errors[]`, and
  fallback/missing-field propagation into `data_quality` and `report_markdown`.
"""
import json
import sys
import types

import numpy as np
import pytest

import fundamentals as fnd
import investment_thesis as it
import risk_analysis as ra
import stock_data_fetcher as sdf
import valuation as val
from store import Store


# ============================================================
# Helpers
# ============================================================

def _seg(n, a, b):
    return [float(x) for x in np.linspace(a, b, n)]


def _ohlcv(closes):
    return [{"date": f"2025-{i // 22 + 1:02d}-{i % 22 + 1:02d}",
             "open": c, "close": c, "high": c * 1.001,
             "low": c * 0.999, "volume": 1e6} for i, c in enumerate(closes)]


UP = _seg(156, 90, 110) + _seg(41, 110, 111.5) + [111.5, 111.3, 111.0]


def _indicators(**over):
    base = {
        "ma": {"alignment": "strong_bullish", "MA5": 100.0, "MA60": 95.0},
        "rsi": {"RSI6": 55.0, "RSI12": 58.0, "zone": "neutral"},
        "bias": {"bias_ma5": 1.0},
        "volume": {"vol_ratio": 1.2, "trend": "normal"},
        "macd": {"signal": "bullish"},
        "context": {"phase": "uptrend_pullback", "chg_20d_pct": 3.0,
                    "dist_ma60_pct": 5.0},
        "risk": {"rr_ratio": 2.5, "stop_suggested": 95.0,
                 "target_suggested": 125.0, "atr_pct": 2.0, "ann_vol_pct": 25.0},
        "tradability": {"limit_status": "normal", "limit_threshold_pct": 10.0},
        "relative_strength": {"benchmark": "CSI 300", "rs_60d": 4.0},
        "events": {"upcoming_unlocks": [], "unlock_pct_30d": None,
                   "unlock_gate_status": "active"},
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            base[k].update(v)
        else:
            base[k] = val if False else v
    return base


def _quality(level="high", impact="none"):
    return {"level": level, "score": 100, "confidence_impact": impact,
            "caveats": [], "missing_fields": []}


def _combo():
    return {"phase": "uptrend_pullback", "primary": "comp_vol",
            "weight": 1.0, "gates": [], "gate_blocked": False,
            "combo_score": 1.5}


def _fund_wrap(overall="strong", prof="strong", growth="strong", cf="strong",
               safety="strong", roe=22.0, net_margin=24.0, rev_g=15.0,
               debt=30.0, curr_ratio=2.2, ocf=120.0, fcf=90.0):
    return {
        "data": {
            "market": "cn_a", "code": "600519", "currency": "CNY",
            "status": "partial", "period_type": "annual", "report_period": "FY2025",
            "metrics": {
                "roe_pct": roe, "net_margin_pct": net_margin,
                "revenue_growth_pct": rev_g, "profit_growth_pct": rev_g,
                "debt_ratio_pct": debt, "current_ratio": curr_ratio,
                "ocf": ocf, "fcf": fcf, "cash_conversion_ratio": 1.1,
            },
            "missing": {},
        },
        "analysis": {
            "overall": overall,
            "confidence_impact": "none" if overall in ("strong", "ok") else "minor",
            "dimensions": {
                "profitability": {"level": prof},
                "growth": {"level": growth},
                "cash_flow_quality": {"level": cf},
                "financial_safety": {"level": safety},
                "competitive_position": {"level": "insufficient"},
            },
            "warnings": [],
        },
    }


def _val_wrap(cls="REASONABLE", mos=10.0):
    return {
        "data": {"market": "cn_a", "code": "600519", "currency": "CNY",
                 "financial_currency": "CNY", "status": "partial",
                 "metrics": {"pe_ttm": 15.0, "pb_ratio": 1.8}},
        "analysis": {
            "classification": cls,
            "confidence_impact": "none",
            "abnormal_metrics": {},
            "comparability": {"currency": "CNY", "financial_currency": "CNY",
                              "currency_mismatch": False, "period_mismatch": False,
                              "warnings": []},
            "margin_of_safety_pct": mos,
            "evidence": [f"classification={cls}"],
            "warnings": [],
        },
    }


# ============================================================
# Hard Gates Invariant (RSI > 80 / MA5 bias > 5%)
# ============================================================

@pytest.mark.parametrize("horizon", ["5-20 trading days", "long_term"])
@pytest.mark.parametrize("total", [60.0, 80.0, 99.0])
@pytest.mark.parametrize("alignment", ["bullish", "strong_bullish"])
@pytest.mark.parametrize("phase", ["uptrend_pullback", "range_swing"])
def test_rsi_and_bias_hard_gates_never_produce_buy_candidate(horizon, total, alignment, phase):
    score = {"total": total, "signal": "strong_buy", "signal_cn": "Strong Buy",
             "buy_gates": [], "warnings": []}
    fund = _fund_wrap(overall="strong")
    val_ok = _val_wrap("LOW", mos=30.0)

    d_rsi = sdf.build_decision(
        "cn_a", score, _combo(),
        _indicators(ma={"alignment": alignment}, context={"phase": phase},
                    rsi={"RSI6": 85.0, "RSI12": 82.0}),
        _quality(), horizon=horizon, fundamentals=fund, valuation=val_ok,
    )
    assert d_rsi["state"] != "BUY_CANDIDATE"
    assert any("overbought" in g for g in d_rsi["hard_gates"])

    d_bias = sdf.build_decision(
        "cn_a", score, _combo(),
        _indicators(ma={"alignment": alignment}, context={"phase": phase},
                    bias={"bias_ma5": 6.2}),
        _quality(), horizon=horizon, fundamentals=fund, valuation=val_ok,
    )
    assert d_bias["state"] != "BUY_CANDIDATE"
    assert any("overextended" in g for g in d_bias["hard_gates"])


# ============================================================
# Technical vs Long-Term Exception
# ============================================================

def test_long_term_exception_separates_weak_technicals_from_strong_business():
    score = {"total": 20.0, "signal": "strong_sell", "signal_cn": "Strong Sell",
             "buy_gates": [], "warnings": []}
    weak_tech = _indicators(
        ma={"alignment": "strong_bearish"},
        context={"phase": "downtrend_decline", "chg_20d_pct": -10.0},
        risk={"rr_ratio": 1.2, "atr_pct": 2.5, "ann_vol_pct": 25.0},
    )
    fund_strong = _fund_wrap(overall="strong")
    val_reasonable = _val_wrap("REASONABLE", mos=12.0)
    val_low = _val_wrap("LOW", mos=35.0)

    # Identical weak technicals in technical mode -> STRONG_AVOID
    d_tech = sdf.build_decision(
        "cn_a", score, None, weak_tech, _quality(),
        horizon="5-20 trading days", fundamentals=fund_strong, valuation=val_reasonable,
    )
    assert d_tech["intent"] == "technical"
    assert d_tech["state"] == "STRONG_AVOID"

    # Long-term mode with strong fundamentals + REASONABLE valuation -> WATCHLIST
    d_lt_watch = sdf.build_decision(
        "cn_a", score, None, weak_tech, _quality(),
        horizon="long_term", fundamentals=fund_strong, valuation=val_reasonable,
    )
    assert d_lt_watch["intent"] == "long_term"
    assert d_lt_watch["state"] == "WATCHLIST"
    assert "long-term investment mode" in d_lt_watch["assumptions"][0]

    # Long-term mode with strong fundamentals + LOW valuation -> SMALL_POSITION_ONLY
    d_lt_small = sdf.build_decision(
        "cn_a", score, None, weak_tech, _quality(),
        horizon="1-3 years", fundamentals=fund_strong, valuation=val_low,
    )
    assert d_lt_small["intent"] == "long_term"
    assert d_lt_small["state"] == "SMALL_POSITION_ONLY"

    # Long-term mode with weak fundamentals or EXTREME valuation -> remains AVOID / STRONG_AVOID
    fund_weak = _fund_wrap(overall="weak", prof="weak", growth="weak", roe=2.0, net_margin=-5.0, rev_g=-20.0)
    d_lt_weak = sdf.build_decision(
        "cn_a", score, None, weak_tech, _quality(),
        horizon="long_term", fundamentals=fund_weak, valuation=val_low,
    )
    assert d_lt_weak["state"] in ("AVOID", "STRONG_AVOID")

    d_lt_ext = sdf.build_decision(
        "cn_a", score, None, weak_tech, _quality(),
        horizon="long_term", fundamentals=fund_strong, valuation=_val_wrap("EXTREME", mos=-60.0),
    )
    assert d_lt_ext["state"] in ("AVOID", "STRONG_AVOID")


# ============================================================
# Cross-Market End-to-End CLI Contract (Success & Partial)
# ============================================================

def test_cross_market_end_to_end_cli_contract(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": 3.5, "rs_20d": 1.2})
    monkeypatch.setattr(sdf, "fetch_upcoming_unlocks", lambda code, within_days=60: [])

    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: {
        "ohlcv": _ohlcv(UP), "name": "贵州茅台", "source": "tencent", "errors": [],
        "realtime": {"price": 1500.0, "name": "贵州茅台", "pe_ratio": 18.0, "pb_ratio": 3.0, "realtime_source": "tencent"},
        "currency": "CNY", "market_rules": sdf.market_rules("cn_a"), "adjustment": "qfq",
    })
    monkeypatch.setattr(sdf, "fetch_hk", lambda code, days: {
        "ohlcv": _ohlcv(UP), "name": "腾讯控股", "source": "tencent", "errors": [],
        "realtime": {"price": 400.0, "name": "腾讯控股", "pe_ratio": 16.0, "pb_ratio": 2.8, "realtime_source": "tencent", "valuation_source": "yfinance"},
        "currency": "HKD", "market_rules": sdf.market_rules("cn_hk"), "adjustment": "qfq",
    })
    monkeypatch.setattr(sdf, "fetch_us", lambda code, days: {
        "ohlcv": _ohlcv(UP), "name": "Apple Inc", "source": "tencent", "errors": [],
        "realtime": {"price": 200.0, "name": "Apple Inc", "pe_ratio": 24.0, "pb_ratio": 8.0, "realtime_source": "tencent"},
        "currency": "USD", "market_rules": sdf.market_rules("us"), "adjustment": "qfq",
    })

    def stub_fund(market, code, env=None):
        e = env if env is not None else fnd._envelope(market, code)
        e["metrics"].update({
            "roe_pct": 22.0, "net_margin_pct": 25.0, "revenue_growth_pct": 12.0,
            "profit_growth_pct": 14.0, "debt_ratio_pct": 35.0, "current_ratio": 2.0,
            "ocf": 100.0, "fcf": 80.0, "cash_conversion_ratio": 1.0,
        })
        e["source"] = "stub_fund"
        e["missing"] = {}
        return fnd._fill_missing(e)

    monkeypatch.setitem(fnd._FETCHERS, "akshare", stub_fund)
    monkeypatch.setitem(fnd._FETCHERS, "yfinance", stub_fund)

    class FakeTicker:
        info = {"currency": "USD", "financialCurrency": "USD", "trailingPE": 20.0,
                "priceToBook": 2.5, "priceToSalesTrailing12Months": 3.5,
                "enterpriseToEbitda": 12.0, "dividendYield": 0.015, "operatingCashflow": 1e10}

    fake_yf = types.ModuleType("yfinance")
    fake_yf.Ticker = lambda sym: FakeTicker()
    monkeypatch.setitem(sys.modules, "yfinance", fake_yf)
    monkeypatch.setitem(val._EXTRA_FETCHERS, "yfinance", lambda m, c, env: val._val_yfinance(m, c, env))
    monkeypatch.setitem(val._EXTRA_FETCHERS, "akshare", lambda m, c, env: False)

    db_path = str(tmp_path / "e2e_thesis.db")
    with Store(db_path) as st:
        st.save_thesis(it.normalize_thesis({
            "ticker": "0700.HK", "company_name": "腾讯控股",
            "buy_price": 350.0, "exit_conditions": ["ROE < 12%"],
        }))

    pf = {
        "base_currency": "CNY",
        "risk_tolerance": "high",
        "max_single_stock_weight": 0.45,
        "max_industry_weight": 0.70,
        "cash": 100000.0,
        "holdings": [
            {"ticker": "600519", "market": "cn_a", "industry": "consumer", "shares": 100, "cost_price": 1400.0},
            {"ticker": "0700.HK", "market": "cn_hk", "industry": "tech", "shares": 200, "cost_price": 350.0},
            {"ticker": "AAPL", "market": "us", "industry": "tech", "shares": 50, "cost_price": 180.0},
        ],
    }

    monkeypatch.setattr(sdf.sys, "argv", [
        "stock_data_fetcher.py",
        "--stocks", "600519.SH,0700.HK,AAPL",
        "--fundamentals", "--valuation",
        "--portfolio", json.dumps(pf),
        "--fx-rates", json.dumps({"HKD->CNY": 0.90, "USD->CNY": 7.20}),
        "--thesis-db", db_path,
        "--report",
    ])
    sdf.main()
    out = json.loads(capsys.readouterr().out)

    assert out["success"] is True
    assert out["status"] == "success"
    assert out["total_requested"] == 3 and out["total_success"] == 3
    assert out["user_portfolio"]["schema_type"] == "user_portfolio_analysis"
    assert [s["currency"] for s in out["stocks"]] == ["CNY", "HKD", "USD"]

    for s in out["stocks"]:
        assert s["decision"]["state"] in sdf.DECISION_STATES
        assert s["decision"]["disclaimer"] == sdf.DECISION_DISCLAIMER
        assert tuple(s["risk_analysis"]["categories"]) == ra.RISK_CATEGORIES
        assert s["fundamentals"]["analysis"]["overall"] == "strong"
        assert s["valuation"]["analysis"]["classification"] in val.VALUATION_CLASSES
        assert s["portfolio_fit"]["schema_type"] == "user_portfolio_fit"

    hk_stock = out["stocks"][1]
    assert hk_stock["thesis_review"]["status"] == "THESIS_VALID"
    assert "Multi-stock Summary" in out["report_markdown"]
    assert "User Portfolio Analysis Report" in out["report_markdown"]
    assert sdf.DECISION_DISCLAIMER in out["report_markdown"]


def test_partial_failure_and_degraded_fallback_end_to_end_cli(monkeypatch, capsys):
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": None, "rs_20d": None})
    monkeypatch.setattr(sdf, "fetch_upcoming_unlocks", lambda code, within_days=60: [])
    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: {
        "ohlcv": _ohlcv(UP), "name": "贵州茅台", "source": "akshare",  # fallback source
        "errors": ["tencent timed out"],
        "realtime": {"price": 1500.0, "name": "贵州茅台", "pe_ratio": None, "pb_ratio": None, "realtime_source": "last_daily_bar"},
        "currency": "CNY", "market_rules": sdf.market_rules("cn_a"), "adjustment": "qfq",
    })
    monkeypatch.setattr(sdf, "fetch_hk", lambda code, days: {
        "ohlcv": _ohlcv(UP), "name": "腾讯控股", "source": "tencent", "errors": [],
        "realtime": {"price": 400.0, "name": "腾讯控股", "pe_ratio": 16.0, "pb_ratio": 2.8, "realtime_source": "tencent"},
        "currency": "HKD", "market_rules": sdf.market_rules("cn_hk"), "adjustment": "qfq",
    })

    monkeypatch.setattr(sdf.sys, "argv", [
        "stock_data_fetcher.py",
        "--stocks", "600519,0700.HK,INVALID_999",
        "--report",
    ])
    sdf.main()
    out = json.loads(capsys.readouterr().out)

    assert out["success"] is False
    assert out["status"] == "partial"
    assert out["total_requested"] == 3 and out["total_success"] == 2
    assert len(out["errors"]) == 1
    assert out["errors"][0]["code"] == "INVALID_999"
    assert out["errors"][0]["error_code"] == "INVALID_TICKER"
    assert out["errors"][0]["retryable"] is False

    cn = out["stocks"][0]
    assert cn["data_quality"]["fallback_used"] is True
    assert "realtime.pe_ratio" in cn["data_quality"]["missing_fields"]
    assert "Fallback Used: `True`" in out["report_markdown"]
    assert "INVALID_999: INVALID_TICKER" in out["report_markdown"]
