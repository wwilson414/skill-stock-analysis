"""N-06 stock analysis risk classification + decision integration tests.

Covers HANDOFF §17.2 N-06 acceptance points:
- 9 risk categories (`financial`, `business`, `valuation`, `technical`,
  `market`, `liquidity`, `policy`, `currency`, `portfolio_concentration`);
- 4 graded severity levels (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`) plus
  `INSUFFICIENT_DATA` when evidence is absent;
- Consistent flag schema (`category`, `category_label`, `severity`, `status`,
  `evidence`, `impact`, `monitoring_indicator`);
- Never fabricates risk facts when evidence is missing (returns
  `INSUFFICIENT_DATA` + `data_warnings`);
- Strict separation from paper-trading execution `RiskMonitor`;
- Decision integration: `CRITICAL` / `HIGH` risk flags block `BUY_CANDIDATE`
  and degrade confidence; `analyze_stock()` attaches `risk_analysis`.
"""
import numpy as np
import pytest

import risk_analysis as ra
import risk_monitor as rm
import stock_data_fetcher as sdf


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
        "tradability": {"limit_status": "normal", "limit_threshold_pct": 10.0},
        "relative_strength": {"benchmark": "CSI 300", "rs_60d": 4.0},
        "events": {"upcoming_unlocks": [], "unlock_pct_30d": None,
                   "unlock_gate_status": "active"},
    }
    quality = {"level": "high", "score": 100, "confidence_impact": "none",
               "caveats": [], "missing_fields": []}
    return score, combo, indicators, quality


def _fund_payload(**metrics):
    base = {
        "roe_pct": 20.0, "net_margin_pct": 22.0, "gross_margin_pct": 45.0,
        "revenue_growth_pct": 15.0, "profit_growth_pct": 18.0,
        "debt_ratio_pct": 35.0, "current_ratio": 2.2,
        "ocf": 100.0, "fcf": 80.0, "cash_conversion_ratio": 1.1,
        "net_profit": 90.0,
    }
    base.update(metrics)
    return {
        "data": {"market": "cn_a", "code": "600519", "currency": "CNY",
                 "status": "ok", "metrics": base, "missing": {}},
        "analysis": {"dimensions": {
            "profitability": {"level": "strong", "evidence": []},
            "growth": {"level": "strong", "evidence": []},
            "cash_flow_quality": {"level": "strong", "evidence": []},
            "financial_safety": {"level": "strong", "evidence": []},
            "competitive_position": {"level": "insufficient", "evidence": []},
        }, "overall": "strong", "confidence_impact": "none", "warnings": []},
    }


def _val_payload(classification="REASONABLE", abnormals=None, currency="CNY",
                 financial_currency="CNY", currency_mismatch=False,
                 period_mismatch=False, mos=10.0):
    return {
        "data": {"market": "cn_a", "code": "600519", "currency": currency,
                 "financial_currency": financial_currency, "status": "partial",
                 "metrics": {"pe_ttm": 16.0, "pb_ratio": 2.0}},
        "analysis": {
            "classification": classification,
            "confidence_impact": "none",
            "abnormal_metrics": abnormals or {},
            "comparability": {
                "currency": currency,
                "financial_currency": financial_currency,
                "currency_mismatch": currency_mismatch,
                "period_mismatch": period_mismatch,
                "warnings": [],
            },
            "margin_of_safety_pct": mos,
            "evidence": [f"classification={classification}"],
            "warnings": [],
        },
    }


# ============================================================
# Schema & missing-data invariants
# ============================================================

def test_nine_categories_and_schema_consistent():
    _, combo, indicators, quality = _good_decision_input()
    rep = ra.analyze_risk(
        market="cn_a", code="600519", indicators=indicators,
        score={"total": 82.0}, combo=combo, data_quality=quality,
        market_rules_obj=sdf.market_rules("cn_a"),
        fundamentals=_fund_payload(),
        valuation=_val_payload("REASONABLE"),
        portfolio={"single_stock_weight": 0.08, "industry_weight": 0.15,
                   "high_risk_weight": 0.05},
    )

    assert tuple(rep["categories"]) == ra.RISK_CATEGORIES
    assert len(rep["flags"]) == 9
    assert rep["overall_risk_level"] == "LOW"
    assert rep["insufficient_categories"] == []
    assert rep["data_warnings"] == []
    assert rep["confidence_impact"] == "none"

    for flag in rep["flags"]:
        assert {"category", "category_label", "severity", "status",
                "evidence", "evidence_items", "impact",
                "monitoring_indicator"} <= set(flag)
        assert flag["category"] in ra.RISK_CATEGORIES
        assert flag["severity"] in ra.RISK_LEVELS
        assert flag["status"] == "assessed"
        assert flag["evidence"]
        assert flag["impact"]
        assert flag["monitoring_indicator"]


def test_missing_evidence_returns_insufficient_data_never_fabricates_low():
    rep = ra.analyze_risk()

    assert rep["overall_risk_level"] == "INSUFFICIENT_DATA"
    assert rep["max_severity"] == "INSUFFICIENT_DATA"
    assert rep["confidence_impact"] == "major"
    assert set(rep["insufficient_categories"]) == set(ra.RISK_CATEGORIES)
    assert len(rep["data_warnings"]) == 9
    for cat, flag in rep["categories"].items():
        assert flag["severity"] == "INSUFFICIENT_DATA", cat
        assert flag["status"] == "INSUFFICIENT_DATA", cat
        assert flag["evidence"]


# ============================================================
# All 9 categories x 4 severity levels (LOW/MEDIUM/HIGH/CRITICAL)
# ============================================================

@pytest.mark.parametrize("level,kwargs", [
    ("LOW", dict(fundamentals=_fund_payload(debt_ratio_pct=30.0, current_ratio=2.2, ocf=100.0, fcf=80.0, cash_conversion_ratio=1.1))),
    ("MEDIUM", dict(fundamentals=_fund_payload(debt_ratio_pct=58.0, current_ratio=1.3, ocf=50.0, fcf=-10.0, cash_conversion_ratio=0.7))),
    ("HIGH", dict(fundamentals=_fund_payload(debt_ratio_pct=75.0, current_ratio=1.2, ocf=10.0, fcf=-10.0, cash_conversion_ratio=0.2))),
    ("CRITICAL", dict(fundamentals=_fund_payload(debt_ratio_pct=88.0, current_ratio=0.6, ocf=-50.0, fcf=-80.0, net_profit=-40.0))),
])
def test_financial_risk_all_levels(level, kwargs):
    rep = ra.analyze_risk(market="cn_a", **kwargs)
    assert rep["categories"]["financial"]["severity"] == level


@pytest.mark.parametrize("level,kwargs", [
    ("LOW", dict(fundamentals=_fund_payload(roe_pct=20.0, net_margin_pct=20.0, revenue_growth_pct=15.0, profit_growth_pct=18.0))),
    ("MEDIUM", dict(fundamentals=_fund_payload(roe_pct=6.5, net_margin_pct=4.0, revenue_growth_pct=-3.0, profit_growth_pct=-5.0))),
    ("HIGH", dict(fundamentals=_fund_payload(roe_pct=-4.0, net_margin_pct=-3.0, revenue_growth_pct=-18.0, profit_growth_pct=-35.0))),
    ("CRITICAL", dict(fundamentals=_fund_payload(roe_pct=-20.0, net_margin_pct=-22.0, revenue_growth_pct=-30.0, profit_growth_pct=-60.0))),
])
def test_business_risk_all_levels(level, kwargs):
    rep = ra.analyze_risk(market="cn_a", **kwargs)
    assert rep["categories"]["business"]["severity"] == level


@pytest.mark.parametrize("level,val_obj", [
    ("LOW", _val_payload("LOW", mos=25.0)),
    ("MEDIUM", _val_payload("SLIGHTLY_EXPENSIVE", mos=-12.0)),
    ("HIGH", _val_payload("EXPENSIVE", mos=-30.0)),
    ("CRITICAL", _val_payload("EXTREME", mos=-60.0)),
])
def test_valuation_risk_all_levels(level, val_obj):
    rep = ra.analyze_risk(market="cn_a", valuation=val_obj)
    assert rep["categories"]["valuation"]["severity"] == level


@pytest.mark.parametrize("level,ind_over,score_over,combo_over", [
    ("LOW", {}, {"total": 82.0}, {"gate_blocked": False}),
    ("MEDIUM", {"bias": {"bias_ma5": 5.5}, "risk": {"rr_ratio": 1.3}}, {"total": 62.0}, {"gate_blocked": True}),
    ("HIGH", {"rsi": {"RSI6": 84.0, "RSI12": 81.0}}, {"total": 70.0}, {"gate_blocked": False}),
    ("CRITICAL", {"context": {"phase": "downtrend_decline", "chg_20d_pct": -18.0}, "ma": {"alignment": "strong_bearish"}, "risk": {"rr_ratio": 0.6}}, {"total": 18.0}, {"gate_blocked": True}),
])
def test_technical_risk_all_levels(level, ind_over, score_over, combo_over):
    _, _, base_ind, _ = _good_decision_input()
    for k, v in ind_over.items():
        base_ind[k].update(v)
    rep = ra.analyze_risk(market="cn_a", indicators=base_ind, score=score_over, combo=combo_over)
    assert rep["categories"]["technical"]["severity"] == level


@pytest.mark.parametrize("level,ind_over,dq_level", [
    ("LOW", {"risk": {"atr_pct": 1.8, "ann_vol_pct": 22.0}, "relative_strength": {"rs_60d": 3.0}, "events": {"upcoming_unlocks": [], "unlock_pct_30d": None}}, "high"),
    ("MEDIUM", {"risk": {"atr_pct": 4.2, "ann_vol_pct": 36.0}, "relative_strength": {"rs_60d": -7.0}, "events": {"upcoming_unlocks": [], "unlock_pct_30d": None}}, "medium"),
    ("HIGH", {"risk": {"atr_pct": 5.2, "ann_vol_pct": 48.0}, "relative_strength": {"rs_60d": -16.0}, "events": {"upcoming_unlocks": [{"date": "2026-10-01"}], "unlock_pct_30d": 6.0}}, "medium"),
    ("CRITICAL", {"risk": {"atr_pct": 7.5, "ann_vol_pct": 70.0}, "relative_strength": {"rs_60d": -25.0}, "events": {"upcoming_unlocks": [{"date": "2026-10-01"}], "unlock_pct_30d": 20.0}}, "high"),
])
def test_market_risk_all_levels(level, ind_over, dq_level):
    _, _, base_ind, _ = _good_decision_input()
    for k, v in ind_over.items():
        base_ind[k].update(v)
    rep = ra.analyze_risk(market="cn_a", indicators=base_ind, data_quality={"level": dq_level})
    assert rep["categories"]["market"]["severity"] == level


@pytest.mark.parametrize("level,ind_over,rt_over", [
    ("LOW", {"tradability": {"limit_status": "normal", "limit_threshold_pct": 10.0}, "volume": {"vol_ratio": 1.2}}, {"turnover_rate": 1.5}),
    ("MEDIUM", {"tradability": {"limit_status": "near_limit_up", "limit_threshold_pct": 10.0}, "volume": {"vol_ratio": 0.45}}, {"turnover_rate": 0.6}),
    ("HIGH", {"tradability": {"limit_status": "limit_up", "limit_threshold_pct": 10.0}, "volume": {"vol_ratio": 0.2}}, {"turnover_rate": 0.1}),
    ("CRITICAL", {"tradability": {"limit_status": "limit_down", "limit_threshold_pct": 10.0}, "volume": {"vol_ratio": 0.1}}, {"turnover_rate": 0.05}),
])
def test_liquidity_risk_all_levels(level, ind_over, rt_over):
    _, _, base_ind, _ = _good_decision_input()
    for k, v in ind_over.items():
        base_ind[k].update(v)
    rep = ra.analyze_risk(
        market="cn_a", indicators=base_ind, realtime=rt_over,
        market_rules_obj=sdf.market_rules("cn_a"),
    )
    assert rep["categories"]["liquidity"]["severity"] == level


@pytest.mark.parametrize("level,ind_over,news_over,policy_over", [
    ("LOW", {"tradability": {"limit_status": "normal", "limit_threshold_pct": 10.0}}, None, None),
    ("MEDIUM", {"tradability": {"limit_status": "normal", "limit_threshold_pct": 20.0}}, {"event_types": ["regulatory"], "has_major_risk": False}, {"sector_policy_risk": True}),
    ("HIGH", {"tradability": {"limit_status": "normal", "limit_threshold_pct": 5.0, "is_st": True}}, None, None),
    ("CRITICAL", {"tradability": {"limit_status": "normal", "limit_threshold_pct": 5.0, "is_st": True}}, {"event_types": ["regulatory"], "has_major_risk": True}, {"delisting_risk": True}),
])
def test_policy_risk_all_levels(level, ind_over, news_over, policy_over):
    _, _, base_ind, _ = _good_decision_input()
    base_ind["tradability"].update(ind_over["tradability"])
    rep = ra.analyze_risk(
        market="cn_a", indicators=base_ind,
        market_rules_obj=sdf.market_rules("cn_a"),
        news_summary=news_over, policy_context=policy_over,
    )
    assert rep["categories"]["policy"]["severity"] == level


@pytest.mark.parametrize("level,market,val_obj,pf_obj", [
    ("LOW", "cn_a", _val_payload(currency="CNY", financial_currency="CNY"), None),
    ("MEDIUM", "cn_hk", _val_payload(currency="HKD", financial_currency="CNY", currency_mismatch=True), None),
    ("HIGH", "us", _val_payload(currency="USD", financial_currency="USD"), {"base_currency": "CNY", "non_base_currency_weight": 0.65}),
    ("CRITICAL", "us", _val_payload(currency="USD", financial_currency="CNY", currency_mismatch=True), {"base_currency": "CNY", "fx_unhedged_pct": 90.0, "fx_volatility_pct": 18.0}),
])
def test_currency_risk_all_levels(level, market, val_obj, pf_obj):
    rep = ra.analyze_risk(
        market=market,
        market_rules_obj=sdf.market_rules(market),
        valuation=val_obj,
        portfolio=pf_obj,
    )
    assert rep["categories"]["currency"]["severity"] == level


@pytest.mark.parametrize("level,pf_obj", [
    ("LOW", {"single_stock_weight": 0.06, "industry_weight": 0.15, "high_risk_weight": 0.05}),
    ("MEDIUM", {"single_stock_weight": 0.13, "industry_weight": 0.25, "high_risk_weight": 0.10}),
    ("HIGH", {"single_stock_weight": 0.18, "industry_weight": 0.35, "high_risk_weight": 0.15}),
    ("CRITICAL", {"single_stock_weight": 0.30, "industry_weight": 0.55, "high_risk_weight": 0.40}),
])
def test_portfolio_concentration_risk_all_levels(level, pf_obj):
    rep = ra.analyze_risk(market="cn_a", code="600519", portfolio=pf_obj)
    assert rep["categories"]["portfolio_concentration"]["severity"] == level


def test_portfolio_concentration_from_holdings_list():
    pf = {
        "max_single_stock_weight": 0.15,
        "max_industry_weight": 0.30,
        "holdings": [
            {"ticker": "600519", "weight": 0.18, "industry": "liquor"},
            {"ticker": "000858", "weight": 0.15, "industry": "liquor", "high_risk": True},
        ],
    }
    rep = ra.analyze_risk(market="cn_a", code="600519", portfolio=pf)
    flag = rep["categories"]["portfolio_concentration"]
    assert flag["severity"] == "HIGH"
    assert "single-stock weight 18.0%" in flag["evidence"]
    assert "industry weight 33.0%" in flag["evidence"]


# ============================================================
# Separation from execution RiskMonitor
# ============================================================

def test_analytical_risk_separated_from_execution_risk_monitor():
    mon = rm.RiskMonitor()
    # Execution RiskMonitor keeps its own paper-trading API; analytical
    # risk_analysis lives independently in risk_analysis.py.
    assert hasattr(mon, "can_enter") and hasattr(mon, "eod_report")
    assert not hasattr(mon, "analyze_risk")
    assert hasattr(ra, "analyze_risk") and hasattr(ra, "RISK_CATEGORIES")


# ============================================================
# Decision integration & analyze_stock wiring
# ============================================================

def test_critical_risk_blocks_buy_candidate_and_lowers_confidence():
    score, combo, indicators, quality = _good_decision_input()
    bad_fund = _fund_payload(debt_ratio_pct=88.0, current_ratio=0.6, ocf=-50.0, fcf=-80.0, net_profit=-40.0)
    d = sdf.build_decision("cn_a", score, combo, indicators, quality,
                           fundamentals=bad_fund)

    assert d["state"] == "AVOID"
    assert d["confidence"] == "medium"  # downgraded from high
    assert any("financial=CRITICAL" in g for g in d["hard_gates"])
    assert d["risk_analysis"]["overall_risk_level"] == "CRITICAL"


def test_high_concentration_or_policy_risk_blocks_buy_candidate():
    score, combo, indicators, quality = _good_decision_input()
    d = sdf.build_decision(
        "cn_a", score, combo, indicators, quality,
        portfolio={"single_stock_weight": 0.20, "max_single_stock_weight": 0.15},
    )

    assert d["state"] == "WATCHLIST"
    assert d["confidence"] == "medium"
    assert any("portfolio_concentration=HIGH" in g for g in d["hard_gates"])


def test_analyze_stock_attaches_risk_analysis_and_feeds_decision(monkeypatch):
    monkeypatch.setattr(sdf, "_benchmark_closes", lambda market, days=140: None)
    monkeypatch.setattr(sdf, "calc_relative_strength",
                        lambda market, closes, bench: {"rs_60d": 2.0, "rs_20d": 1.0})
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

    out = sdf.analyze_stock("600519")
    assert "risk_analysis" in out and out["risk_analysis"] is not None
    assert tuple(out["risk_analysis"]["categories"]) == ra.RISK_CATEGORIES
    assert out["decision"]["risk_analysis"] is not None
    assert out["risk_analysis"]["categories"]["portfolio_concentration"]["severity"] == "INSUFFICIENT_DATA"


def test_summary_text_formats_cleanly():
    rep = ra.analyze_risk(market="cn_a", fundamentals=_fund_payload(debt_ratio_pct=88.0, current_ratio=0.6))
    s = ra.summary_text(rep)
    assert "overall=CRITICAL" in s
    assert "financial=CRITICAL" in s
    assert "insufficient_categories=" in s
