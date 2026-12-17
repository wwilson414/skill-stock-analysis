"""N-07 user portfolio & portfolio-fit analysis tests.

Covers HANDOFF §17.3 N-07 acceptance points:
- strict schema/naming isolation from paper-trading `store.py` `portfolio`;
- explicit weight basis (`base_currency_market_value` vs `declared_weights`) and
  explicit FX conversion (`CNY`/`HKD`/`USD`), never inventing missing rates;
- per-item warnings when `industry`, `cost_price`, `current_price`, or FX rate
  are missing;
- full exposure breakdown (single-stock, industry, market, currency, high-risk,
  cash), unrealized P&L, dividend yield contribution, volatility & drawdown;
- configurable concentration limits (`risk_tolerance` + overrides), grading,
  and rebalancing suggestions;
- single-stock `assess_portfolio_fit()` marginal risk, `suggested_max_position`,
  and explainable `ADD`/`HOLD`/`REDUCE`/`DO_NOT_ADD` recommendations;
- integration with `analyze_stock()`, `build_decision()`, `risk_analysis`, and
  CLI `--portfolio` / `--fx-rates`.
"""
import json

import numpy as np
import pytest

import portfolio_analysis as pa
import stock_data_fetcher as sdf
import store as p4_store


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


def _sample_market_value_portfolio():
    # Total CNY value:
    # 600519: 100 * 1500 = 150,000 CNY
    # HK00700: 500 * 400 HKD * 0.90 = 180,000 CNY
    # AAPL: 200 * 200 USD * 7.20 = 288,000 CNY
    # Cash: 82,000 CNY
    # Grand total = 700,000 CNY
    return {
        "base_currency": "CNY",
        "risk_tolerance": "high",
        "max_single_stock_weight": 0.45,
        "max_industry_weight": 0.70,
        "max_high_risk_weight": 0.30,
        "min_cash_weight": 0.05,
        "cash": 82000.0,
        "holdings": [
            {
                "ticker": "600519", "market": "cn_a", "currency": "CNY",
                "industry": "consumer", "shares": 100, "cost_price": 1400.0,
                "current_price": 1500.0, "dividend_yield_pct": 2.0,
                "ann_vol_pct": 20.0, "max_drawdown_pct": 12.0,
            },
            {
                "ticker": "0700.HK", "market": "cn_hk", "currency": "HKD",
                "industry": "tech", "shares": 500, "cost_price": 350.0,
                "current_price": 400.0, "dividend_yield_pct": 1.0,
                "ann_vol_pct": 30.0, "max_drawdown_pct": 20.0,
            },
            {
                "ticker": "AAPL", "market": "us", "currency": "USD",
                "industry": "tech", "shares": 200, "cost_price": 180.0,
                "current_price": 200.0, "dividend_yield_pct": 0.5,
                "ann_vol_pct": 25.0, "max_drawdown_pct": 15.0, "high_risk": True,
            },
        ],
    }


def _fx():
    return {"HKD->CNY": 0.90, "USD->CNY": 7.20}


# ============================================================
# Schema isolation & FX / Weight conventions
# ============================================================

def test_schema_names_isolated_from_paper_trading_store():
    rep = pa.analyze_user_portfolio(_sample_market_value_portfolio(), fx_rates=_fx())
    assert rep["schema_type"] == "user_portfolio_analysis"
    assert pa.PORTFOLIO_FIT_SCHEMA_TYPE == "user_portfolio_fit"
    # store.py's paper-trading portfolio schema remains completely distinct
    with p4_store.Store(":memory:") as st:
        st.save_portfolio_snapshot("2026-09-01", 50000.0, 2, 100000.0, 0.01)
        row = st.get_portfolio_series()[0]
        assert set(row) == {"date", "cash", "positions", "total_value", "daily_return"}
        assert "schema_type" not in row


def test_market_value_fx_exposures_pnl_dividends_and_risk():
    rep = pa.analyze_user_portfolio(_sample_market_value_portfolio(), fx_rates=_fx())

    assert rep["weight_basis"] == "base_currency_market_value"
    assert rep["base_currency"] == "CNY"
    assert rep["total_portfolio_value"] == pytest.approx(700000.0)
    assert rep["cash_weight"] == pytest.approx(82000.0 / 700000.0, abs=1e-4)

    # Single-stock weights
    assert rep["single_stock_exposure"]["600519"] == pytest.approx(150000.0 / 700000.0, abs=1e-4)
    assert rep["single_stock_exposure"]["00700"] == pytest.approx(180000.0 / 700000.0, abs=1e-4)
    assert rep["single_stock_exposure"]["AAPL"] == pytest.approx(288000.0 / 700000.0, abs=1e-4)

    # Industry, market, currency, high-risk exposures
    assert rep["industry_exposure"]["tech"] == pytest.approx((180000.0 + 288000.0) / 700000.0, abs=1e-3)
    assert rep["market_exposure"]["cn_hk"] == pytest.approx(180000.0 / 700000.0, abs=1e-4)
    assert rep["currency_exposure"]["USD"] == pytest.approx(288000.0 / 700000.0, abs=1e-4)
    assert rep["high_risk_exposure"]["tickers"] == ["AAPL"]
    assert rep["high_risk_exposure"]["total_weight"] == pytest.approx(288000.0 / 700000.0, abs=1e-4)
    assert rep["high_risk_exposure"]["breached"] is True  # 41.1% > 30%

    # Unrealized P&L in CNY:
    # 600519: (1500-1400)*100 = +10,000
    # 00700:  (400-350)*500*0.9 = +22,500
    # AAPL:   (200-180)*200*7.2 = +28,800 -> total +61,300
    assert rep["unrealized_pnl"]["total_pnl_base"] == pytest.approx(61300.0)
    assert rep["unrealized_pnl"]["total_return_pct"] > 0

    # Dividends & risk metrics
    assert rep["dividend_summary"]["portfolio_dividend_yield_pct"] > 0
    assert rep["risk_metrics"]["estimated_annual_vol_pct"] > 0
    assert rep["risk_metrics"]["weighted_max_drawdown_pct"] > 0
    assert rep["missing_warnings"] == []


def test_missing_industry_cost_price_and_fx_rate_emit_explicit_warnings():
    pf = {
        "base_currency": "CNY",
        "holdings": [
            {"ticker": "AAPL", "market": "us", "shares": 100, "weight": 0.30},
            {"ticker": "600519", "market": "cn_a", "weight": 0.20, "industry": "liquor", "cost_price": 1400.0, "current_price": 1500.0},
        ],
    }
    rep = pa.analyze_user_portfolio(pf)

    # Without USD->CNY FX rate and AAPL shares price, falls back cleanly to declared_weights
    assert rep["weight_basis"] == "declared_weights"
    assert rep["cash_weight"] == pytest.approx(0.50)
    warnings_text = "\n".join(rep["missing_warnings"])
    assert "missing industry/sector" in warnings_text
    assert "missing cost_price" in warnings_text
    assert "missing current_price" in warnings_text
    assert "missing FX rate USD->CNY" in warnings_text
    assert "AAPL" in rep["unrealized_pnl"]["positions_missing_cost"]
    assert rep["industry_exposure"]["unclassified"] == pytest.approx(0.30)


def test_resolve_fx_rate_supports_direct_and_inverse_and_refuses_guessing():
    assert pa.resolve_fx_rate("CNY", "CNY") == (1.0, "identity")
    rate, _ = pa.resolve_fx_rate("USD", "CNY", {"USD->CNY": 7.2})
    assert rate == pytest.approx(7.2)
    inv, _ = pa.resolve_fx_rate("USD", "CNY", {"CNY->USD": 0.125})
    assert inv == pytest.approx(8.0)
    none_rate, reason = pa.resolve_fx_rate("HKD", "CNY", {"USD->CNY": 7.2})
    assert none_rate is None and "HKD->CNY" in reason


# ============================================================
# Concentration limits & rebalancing suggestions
# ============================================================

def test_concentration_breaches_and_rebalancing_suggestions():
    pf = {
        "base_currency": "CNY",
        "risk_tolerance": "low",  # max_stock=8%, max_industry=20%, max_high_risk=15%, min_cash=10%
        "cash_weight": 0.04,
        "holdings": [
            {"ticker": "600519", "industry": "liquor", "weight": 0.28, "high_risk": True},
            {"ticker": "000858", "industry": "liquor", "weight": 0.22},
        ],
    }
    rep = pa.analyze_user_portfolio(pf)

    assert rep["limits"]["max_single_stock_weight"] == 0.08
    assert rep["concentration_risk"]["level"] == "CRITICAL"
    breach_types = {b["type"] for b in rep["concentration_risk"]["breaches"]}
    assert breach_types == {"single_stock", "industry", "high_risk", "cash_buffer"}

    actions = {(r["subject"], r["action"]) for r in rep["rebalancing_suggestions"]}
    assert ("600519", "REDUCE") in actions
    assert ("industry:liquor", "REDUCE") in actions
    assert ("high_risk_bucket", "REDUCE") in actions
    assert ("cash", "RAISE_CASH") in actions


# ============================================================
# Single-stock portfolio fit & marginal risk
# ============================================================

def test_portfolio_fit_add_when_headroom_and_buy_candidate():
    pf = {
        "base_currency": "CNY",
        "risk_tolerance": "high",  # max_stock=15%, max_ind=30%, min_cash=2%
        "cash_weight": 0.40,
        "holdings": [
            {"ticker": "000858", "industry": "liquor", "weight": 0.10},
        ],
    }
    stock_res = {
        "code": "600519",
        "market": "cn_a",
        "currency": "CNY",
        "industry": "liquor",
        "realtime": {"price": 1500.0},
        "indicators": {"risk": {"ann_vol_pct": 22.0}},
        "risk_analysis": {"overall_risk_level": "LOW"},
        "decision": {
            "state": "BUY_CANDIDATE",
            "position_size_suggestion": {"suggested_max_weight": 0.12},
        },
    }
    fit = pa.assess_portfolio_fit(stock_res, pf)
    assert fit["schema_type"] == "user_portfolio_fit"
    assert fit["current_weight"] == 0.0
    assert fit["suggested_max_position"] == pytest.approx(0.12)
    assert fit["marginal_analysis"]["new_breaches"] == []
    assert fit["recommendation"]["action"] == "ADD"


def test_portfolio_fit_do_not_add_when_industry_ceiling_would_breach():
    pf = {
        "base_currency": "CNY",
        "risk_tolerance": "medium",  # max_ind=25%
        "cash_weight": 0.30,
        "holdings": [
            {"ticker": "000858", "industry": "liquor", "weight": 0.24},
        ],
    }
    stock_res = {
        "code": "600519",
        "market": "cn_a",
        "currency": "CNY",
        "industry": "liquor",
        "decision": {"state": "BUY_CANDIDATE"},
    }
    fit = pa.assess_portfolio_fit(stock_res, pf, proposed_weight=0.05)
    assert fit["suggested_max_position"] == pytest.approx(0.01)
    assert fit["marginal_analysis"]["increases_concentration_risk"] is True
    assert any("industry" in b for b in fit["marginal_analysis"]["new_breaches"])
    assert fit["recommendation"]["action"] == "DO_NOT_ADD"


def test_portfolio_fit_reduce_and_hold_paths():
    pf = {
        "base_currency": "CNY",
        "max_single_stock_weight": 0.10,
        "cash_weight": 0.50,
        "holdings": [
            {"ticker": "600519", "industry": "liquor", "weight": 0.14},
            {"ticker": "000001", "industry": "bank", "weight": 0.10},
        ],
    }
    reduce_fit = pa.assess_portfolio_fit(
        {"code": "600519", "market": "cn_a", "industry": "liquor",
         "decision": {"state": "BUY_CANDIDATE"}},
        pf,
    )
    assert reduce_fit["recommendation"]["action"] == "REDUCE"

    hold_fit = pa.assess_portfolio_fit(
        {"code": "000001", "market": "cn_a", "industry": "bank",
         "decision": {"state": "HOLD"}},
        pf,
    )
    assert hold_fit["recommendation"]["action"] == "HOLD"


# ============================================================
# Integration: analyze_stock() & CLI --portfolio / --fx-rates
# ============================================================

def test_analyze_stock_and_cli_with_portfolio_and_fx_rates(monkeypatch, capsys):
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": 3.0, "rs_20d": 1.5})
    monkeypatch.setattr(sdf, "fetch_upcoming_unlocks", lambda code, within_days=60: [])
    monkeypatch.setattr(sdf, "fetch_cn_a", lambda code, days: {
        "ohlcv": _ohlcv(UP),
        "name": "贵州茅台",
        "source": "tencent",
        "errors": [],
        "realtime": {"price": 111.0, "name": "贵州茅台", "pe_ratio": 16.0,
                     "pb_ratio": 2.0, "realtime_source": "tencent"},
        "currency": "CNY",
        "market_rules": sdf.market_rules("cn_a"),
        "adjustment": "qfq",
    })

    pf = {
        "base_currency": "CNY",
        "risk_tolerance": "high",
        "max_single_stock_weight": 0.15,
        "cash": 80000.0,
        "holdings": [
            {"ticker": "600519", "market": "cn_a", "industry": "liquor",
             "shares": 100, "cost_price": 100.0},
            {"ticker": "AAPL", "market": "us", "currency": "USD",
             "industry": "tech", "shares": 10, "cost_price": 150.0, "current_price": 160.0},
        ],
    }

    res = sdf.analyze_stock("600519", portfolio=pf, fx_rates={"USD->CNY": 7.0})
    assert res["user_portfolio"]["schema_type"] == "user_portfolio_analysis"
    assert res["portfolio_fit"]["schema_type"] == "user_portfolio_fit"
    assert res["portfolio_fit"]["current_weight"] > 0
    assert "Portfolio context supplied" in res["decision"]["assumptions"][1]

    # CLI execution with inline JSON --portfolio and --fx-rates
    monkeypatch.setattr(sdf.sys, "argv", [
        "stock_data_fetcher.py",
        "--stocks", "600519",
        "--portfolio", json.dumps(pf),
        "--fx-rates", json.dumps({"USD->CNY": 7.0}),
    ])
    sdf.main()
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["success"] is True
    assert cli_out["user_portfolio"]["schema_type"] == "user_portfolio_analysis"
    assert cli_out["stocks"][0]["portfolio_fit"]["schema_type"] == "user_portfolio_fit"


def test_summary_text_formats_portfolio_and_fit():
    rep = pa.analyze_user_portfolio(_sample_market_value_portfolio(), fx_rates=_fx())
    s1 = pa.summary_text(rep)
    assert "concentration=" in s1 and "base=CNY" in s1

    fit = pa.assess_portfolio_fit(
        {"code": "000858", "market": "cn_a", "industry": "liquor",
         "decision": {"state": "BUY_CANDIDATE"}},
        rep,
    )
    s2 = pa.summary_text(fit)
    assert "fit 000858:" in s2 and "action=" in s2
