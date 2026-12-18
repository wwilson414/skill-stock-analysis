"""N-09 structured Markdown report generation tests.

Covers HANDOFF §17.3 N-09 acceptance points:
- single-stock report contains all 16 required sections in order, preserves
  original currency (CNY/HKD/USD), surfaces fallback sources & missing fields,
  traces all conclusions to structured JSON, and includes REQUIRED_DISCLAIMER;
- Chinese mode (`lang="zh"`) outputs Chinese headings while preserving original
  currencies and the verbatim required disclaimer;
- multi-stock summary reports request/success counts, decision-state counts,
  top candidates, highest-risk names, data-quality warnings, and `errors[]`;
- portfolio report contains all 10 required sections, surfaces concentration
  breaches, rebalancing actions, missing warnings, and REQUIRED_DISCLAIMER;
- integration with `analyze_stock(..., include_report=True)` and CLI
  `--report` / `--report-lang` / `--report-out`.
"""
import json

import numpy as np
import pytest

import portfolio_analysis as pa
import report_generator as rg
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


def _sample_stock(code="HK00700", market="cn_hk", currency="HKD",
                  state="BUY_CANDIDATE", fallback=True):
    return {
        "code": code,
        "market": market,
        "name": "腾讯控股",
        "currency": currency,
        "data_source": "efinance" if fallback else "tencent",
        "as_of": "2026-09-17",
        "adjustment": "qfq",
        "fetch_time": "2026-09-17T15:30:00",
        "realtime": {"price": 398.5, "change_pct": 1.45, "pe_ratio": 16.2, "pb_ratio": 2.9},
        "indicators": {
            "ma": {"alignment": "bullish", "MA5": 395.0, "MA20": 388.0, "MA60": 376.0},
            "macd": {"signal": "bullish"},
            "rsi": {"RSI6": 56.0, "RSI12": 54.0},
            "volume": {"vol_ratio": 1.25, "trend": "normal", "bar_partial": True, "session_elapsed_pct": 75.0},
            "bias": {"bias_ma5": 0.89},
            "context": {"phase": "uptrend_pullback", "chg_20d_pct": 4.2, "dist_ma60_pct": 5.98},
            "risk": {"rr_ratio": 2.3, "stop_suggested": 378.0, "target_suggested": 445.0},
            "relative_strength": {"rs_60d": 5.1},
            "tradability": {"limit_status": "not_applicable"},
        },
        "events": {"unlock_pct_30d": None, "unlock_gate_status": "not_enabled"},
        "trend_score": {"total": 78.0, "signal": "strong_buy", "buy_gates": []},
        "combo": {"phase": "uptrend_pullback", "primary": "comp_vol", "weight": 1.0, "combo_score": 1.15, "gate_blocked": False},
        "fundamentals": {
            "data": {"source": "yfinance", "report_period": "FY2025", "period_type": "annual", "currency": "CNY", "missing": {"roic_pct": "not provided"}},
            "analysis": {"overall": "strong", "confidence_impact": "none", "dimensions": {"profitability": {"level": "strong"}, "growth": {"level": "ok"}}},
        },
        "valuation": {
            "data": {"metrics": {"pe_ttm": 16.2, "pb_ratio": 2.9, "ps_ratio": 4.1, "pcf_ratio": 12.5, "ev_ebitda": 11.8, "dividend_yield_pct": 1.1}},
            "analysis": {
                "classification": "REASONABLE", "confidence_impact": "none",
                "historical_percentile": {"pe_percentile": 34.0},
                "peer_comparison": {"verdict": "discount"},
                "market_comparison": {"verdict": "inline"},
                "growth_adjusted": {"peg": 1.08},
                "valuation_range": {"low": 360.0, "mid": 420.0, "high": 470.0, "currency": currency, "method": "peer_multiple_band"},
                "margin_of_safety_pct": 5.1,
                "comparability": {"warnings": ["quote currency (HKD) differs from financial reporting currency (CNY)"]},
            },
        },
        "risk_analysis": {
            "overall_risk_level": "MEDIUM",
            "confidence_impact": "minor",
            "weighted_score": 32.5,
            "active_flags": [{"category": "currency", "severity": "MEDIUM", "evidence": "HKD quote vs CNY financials", "impact": "FX translation", "monitoring_indicator": "HKD/CNY"}],
            "insufficient_categories": ["portfolio_concentration"],
        },
        "data_quality": {
            "level": "medium" if fallback else "high",
            "score": 82 if fallback else 98,
            "fallback_used": fallback,
            "confidence_impact": "minor" if fallback else "none",
            "sources": {"ohlcv": "efinance" if fallback else "tencent", "ohlcv_preferred": "tencent", "realtime": "tencent", "valuation": "yfinance"},
            "missing_fields": ["indicators.volume.vol_ratio"] if fallback else [],
            "caveats": ["K-line served by fallback source 'efinance' (preferred: 'tencent')"] if fallback else [],
        },
        "market_rules": {"exchange": "HKEX", "currency": currency, "t_plus_1": False, "lot_size": 100, "has_limit_up_down": False, "limit_up_pct": None, "execution_notes": "HKEX lot-size trading"},
        "decision": {
            "state": state,
            "horizon": "1-3 years",
            "intent": "long_term",
            "confidence": "medium",
            "hard_gates": [],
            "supporting_evidence": ["technical score 78.0/100", "valuation REASONABLE"],
            "opposing_evidence": ["HKD quote vs CNY financials"],
            "key_risks": [],
            "suggested_action_range": {"stop_suggested": 378.0, "target_suggested": 445.0, "rr_ratio": 2.3, "valuation_range": {"low": 360.0, "mid": 420.0, "high": 470.0, "currency": currency, "method": "peer_multiple_band"}, "action_band": "Consider staged entry."},
            "re_evaluation_triggers": ["new earnings release", "close breaks below MA60"],
            "assumptions": ["Horizon assumed to be 1-3 years."],
            "data_quality_warning": "fallback source used" if fallback else None,
        },
        "news_summary": {"sentiment_label": "positive", "sentiment_score": 0.42, "has_major_risk": False, "event_types": ["earnings"], "total_items": 1},
        "news": [{"date": "2026-09-16", "sentiment": "positive", "title": "Q2 profit beat"}],
        "portfolio_fit": {
            "recommendation": {"action": "ADD", "rationale": ["headroom available"]},
            "current_weight": 0.05,
            "suggested_max_position": 0.12,
            "concentration_risk": "LOW",
            "marginal_analysis": {"increases_concentration_risk": False},
            "missing_warnings": [],
        },
        "thesis_review": {
            "status": "THESIS_VALID",
            "previous_status": "INSUFFICIENT_DATA",
            "recommended_action": "HOLD_OR_ADD_ON_STRENGTH",
            "next_review_date": "2026-12-16",
            "thesis": {"core_thesis": "gaming + cloud cash generation"},
        },
    }


# ============================================================
# Single-stock report (EN & ZH)
# ============================================================

def test_single_stock_report_has_all_16_sections_currency_fallback_and_disclaimer():
    md = rg.render_single_stock_report(_sample_stock())

    last_pos = -1
    for sec in rg.SINGLE_STOCK_SECTIONS:
        pos = md.find(f"### {sec}")
        assert pos > last_pos, f"section '{sec}' missing or out of order"
        last_pos = pos

    # Original currency preserved; fallback & missing fields visible
    assert "398.50 HKD" in md
    assert "360.00–470.00 HKD" in md
    assert "Fallback Used: `True`" in md
    assert "ohlcv=`efinance`" in md
    assert "indicators.volume.vol_ratio" in md
    assert "roic_pct" in md
    assert "THESIS_VALID" in md
    assert rg.REQUIRED_DISCLAIMER in md


def test_single_stock_report_zh_preserves_currency_and_disclaimer():
    md = rg.render_single_stock_report(_sample_stock(code="AAPL", market="us", currency="USD"), lang="zh")

    assert "基本信息" in md
    assert "决策状态" in md
    assert "免责声明" in md
    assert "USD" in md
    assert rg.REQUIRED_DISCLAIMER in md


# ============================================================
# Multi-stock summary & envelope
# ============================================================

def test_multi_stock_envelope_report_summarizes_states_risks_and_errors():
    s1 = _sample_stock(code="600519", market="cn_a", currency="CNY", state="BUY_CANDIDATE", fallback=False)
    s2 = _sample_stock(code="BABA", market="us", currency="USD", state="AVOID", fallback=True)
    s2["risk_analysis"]["overall_risk_level"] = "CRITICAL"
    env = {
        "analysis_date": "2026-09-17",
        "total_requested": 3,
        "total_success": 2,
        "status": "partial",
        "stocks": [s1, s2],
        "errors": [{"code": "BAD", "error_code": "INVALID_TICKER", "message": "Cannot classify"}],
    }
    md = rg.render_report(env)

    assert "2/3 (status=`partial`)" in md
    assert "AVOID=1, BUY_CANDIDATE=1" in md
    assert "600519 (BUY_CANDIDATE)" in md
    assert "BABA (risk=CRITICAL, state=AVOID)" in md
    assert "BAD: INVALID_TICKER" in md
    assert rg.REQUIRED_DISCLAIMER in md


# ============================================================
# Portfolio report (10 sections)
# ============================================================

def test_portfolio_report_has_all_10_sections_breaches_and_missing_warnings():
    raw_pf = {
        "base_currency": "CNY",
        "risk_tolerance": "low",
        "cash_weight": 0.03,
        "holdings": [
            {"ticker": "600519", "industry": "liquor", "weight": 0.28, "high_risk": True},
            {"ticker": "AAPL", "market": "us", "currency": "USD", "weight": 0.20},
        ],
    }
    analyzed = pa.analyze_user_portfolio(raw_pf)
    md = rg.render_portfolio_report(analyzed)

    last_pos = -1
    for sec in rg.PORTFOLIO_REPORT_SECTIONS:
        pos = md.find(f"### {sec}")
        assert pos > last_pos, f"portfolio section '{sec}' missing or out of order"
        last_pos = pos

    assert "Concentration Level: `CRITICAL`" in md
    assert "`REDUCE` `600519`" in md
    assert "`RAISE_CASH` `cash`" in md
    assert "missing FX rate USD->CNY" in md
    assert "missing industry/sector" in md
    assert rg.REQUIRED_DISCLAIMER in md


# ============================================================
# Integration: analyze_stock() & CLI --report / --report-out
# ============================================================

def test_analyze_stock_and_cli_report_generation(tmp_path, monkeypatch, capsys):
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

    res = sdf.analyze_stock("600519", include_report=True, report_lang="en")
    assert res["report_markdown"]
    assert "### 1. Basic Info" in res["report_markdown"]
    assert rg.REQUIRED_DISCLAIMER in res["report_markdown"]

    out_md = tmp_path / "report.md"
    monkeypatch.setattr(sdf.sys, "argv", [
        "stock_data_fetcher.py",
        "--stocks", "600519",
        "--report",
        "--report-lang", "zh",
        "--report-out", str(out_md),
    ])
    sdf.main()
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["success"] is True
    assert "report_markdown" in cli_out
    assert out_md.exists()
    written = out_md.read_text(encoding="utf-8")
    assert "多股汇总" in written
    assert rg.REQUIRED_DISCLAIMER in written
