"""N-08 investment thesis recording, persistence, and review tests.

Covers HANDOFF §17.3 N-08 acceptance points:
- normalized schema covering all thesis metadata fields & review schedule;
- SQLite persistence idempotency (`save_thesis`, `get_thesis`, `query_theses`,
  `due_on_or_before`, `created_at` preservation, `status_history` retention);
- all 4 review statuses (`THESIS_VALID`, `THESIS_WEAKENED`, `THESIS_BROKEN`,
  `INSUFFICIENT_DATA`);
- missing-data guard: never classifies a thesis as `THESIS_VALID` without
  fundamental evidence;
- exit condition parsing & evaluation (structured dicts + string rules);
- timestamped status-transition audit trail;
- integration with `analyze_stock(..., thesis=..., thesis_db=...)` and CLI
  `--thesis` / `--thesis-db`.
"""
import json

import numpy as np
import pytest

import investment_thesis as it
import stock_data_fetcher as sdf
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


def _sample_thesis(**over):
    base = {
        "ticker": "0700.HK",
        "company_name": "腾讯控股",
        "buy_date": "2026-06-01",
        "buy_price": 350.0,
        "position_size": 0.10,
        "buy_reason": "core gaming + cloud recovery",
        "core_thesis": "operating leverage and cash conversion drive compound growth",
        "expected_holding_period": "2-3 years",
        "expected_return_drivers": ["ads growth", "gaming recovery"],
        "main_risks": ["regulatory tightening"],
        "exit_conditions": ["ROE < 12%", "debt_ratio > 70%"],
        "follow_up_indicators": ["roe_pct", "revenue_growth_pct"],
        "review_schedule": "quarterly",
        "notes": "initial entry",
    }
    base.update(over)
    return base


def _fund_payload(overall="strong", prof="strong", growth="ok", cf="strong",
                  safety="strong", roe=20.0, rev_g=12.0, debt=35.0):
    return {
        "data": {
            "status": "partial",
            "metrics": {
                "roe_pct": roe,
                "revenue_growth_pct": rev_g,
                "debt_ratio_pct": debt,
                "cash_conversion_ratio": 1.05,
            },
        },
        "analysis": {
            "overall": overall,
            "confidence_impact": "none" if overall in ("strong", "ok") else "minor",
            "dimensions": {
                "profitability": {"level": prof},
                "growth": {"level": growth},
                "cash_flow_quality": {"level": cf},
                "financial_safety": {"level": safety},
            },
        },
    }


def _val_payload(cls="REASONABLE", abnormals=None):
    return {
        "data": {"metrics": {"pe_ttm": 18.0, "pb_ratio": 2.5}},
        "analysis": {
            "classification": cls,
            "abnormal_metrics": abnormals or {},
            "confidence_impact": "none",
        },
    }


# ============================================================
# Normalization & Persistence Idempotency
# ============================================================

def test_normalize_thesis_fields_and_schedule():
    norm = it.normalize_thesis(_sample_thesis())
    assert norm["schema_type"] == "investment_thesis"
    assert norm["ticker"] == "00700"
    assert norm["raw_ticker"] == "0700.HK"
    assert norm["market"] == "cn_hk"
    assert norm["currency"] == "HKD"
    assert norm["next_review_date"] == "2026-08-30"  # 2026-06-01 + 90d
    assert norm["review_notes"] == "initial entry"
    assert norm["status"] == "INSUFFICIENT_DATA"


def test_store_thesis_persistence_idempotent_and_due_query(tmp_path):
    db = tmp_path / "t.db"
    with Store(str(db)) as st:
        t1 = it.normalize_thesis(_sample_thesis())
        saved1 = st.save_thesis(t1)
        created_at_1 = saved1["created_at"]

        # Upsert same ticker (via HK00700 alias) with updated notes -> no duplicate row
        t2 = it.normalize_thesis(_sample_thesis(ticker="HK00700", notes="updated note"))
        saved2 = st.save_thesis(t2)
        assert saved2["ticker"] == "00700"
        assert saved2["created_at"] == created_at_1
        assert saved2["review_notes"] == "updated note"
        assert len(st.query_theses()) == 1

        # Save a second due thesis
        t3 = it.normalize_thesis(_sample_thesis(
            ticker="600519", company_name="贵州茅台",
            buy_date="2026-01-01", review_schedule="30d",
        ))
        st.save_thesis(t3)
        due = st.query_theses(due_on_or_before="2026-03-01")
        assert [r["ticker"] for r in due] == ["600519"]
        assert st.get_thesis("0700.HK")["company_name"] == "腾讯控股"


# ============================================================
# All 4 Review Statuses & Missing-Data Guard
# ============================================================

def test_review_insufficient_data_when_fundamentals_absent():
    thesis = it.normalize_thesis(_sample_thesis())
    rev = it.review_thesis(
        thesis,
        stock_result={"as_of": "2026-09-17", "realtime": {"price": 400.0}},
        valuation=_val_payload("REASONABLE"),
    )
    assert rev["status"] == "INSUFFICIENT_DATA"
    assert rev["recommended_action"] == "RECHECK_REQUIRED"
    assert any("fundamentals unavailable" in w for w in rev["warnings"])


def test_review_thesis_valid_and_audit_history():
    thesis = it.normalize_thesis(_sample_thesis())
    rev = it.review_thesis(
        thesis,
        stock_result={"as_of": "2026-09-17", "realtime": {"price": 410.0}},
        fundamentals=_fund_payload(overall="strong", roe=22.0, debt=30.0),
        valuation=_val_payload("REASONABLE"),
        review_notes="Q2 earnings beat",
    )
    assert rev["status"] == "THESIS_VALID"
    assert rev["previous_status"] == "INSUFFICIENT_DATA"
    assert rev["status_changed"] is True
    assert rev["unrealized_pnl_pct"] == pytest.approx((410.0 - 350.0) / 350.0 * 100.0, abs=0.1)
    assert rev["next_review_date"] == "2026-12-16"  # 2026-09-17 + 90d
    hist = rev["thesis"]["status_history"]
    assert len(hist) == 1
    assert hist[0]["from_status"] == "INSUFFICIENT_DATA"
    assert hist[0]["to_status"] == "THESIS_VALID"
    assert hist[0]["as_of"] == "2026-09-17"
    assert "[2026-09-17] Q2 earnings beat" in rev["thesis"]["review_notes"]


def test_review_thesis_weakened_on_weak_dimension_or_expensive_val():
    thesis = it.normalize_thesis(_sample_thesis())
    rev = it.review_thesis(
        thesis,
        fundamentals=_fund_payload(overall="ok", growth="weak", roe=16.0, rev_g=-4.0, debt=35.0),
        valuation=_val_payload("EXPENSIVE"),
        as_of="2026-09-17",
    )
    assert rev["status"] == "THESIS_WEAKENED"
    assert rev["recommended_action"] == "REDUCE_OR_TIGHTEN_REVIEW"
    assert any("growth" in e for e in rev["weakening_evidence"])


def test_review_thesis_broken_on_exit_condition_and_critical_risk():
    # String exit condition breached (ROE < 12%)
    thesis = it.normalize_thesis(_sample_thesis(
        exit_conditions=[
            "ROE < 12%",
            {"metric": "price_drop_pct", "op": ">=", "threshold": 20.0, "label": "stop loss -20%"},
        ],
    ))
    rev = it.review_thesis(
        thesis,
        stock_result={"as_of": "2026-09-17", "realtime": {"price": 270.0}},
        fundamentals=_fund_payload(overall="ok", roe=9.5, debt=35.0),
        valuation=_val_payload("REASONABLE"),
    )
    assert rev["status"] == "THESIS_BROKEN"
    assert rev["recommended_action"] == "SELL_OR_EXIT"
    assert len(rev["breached_exit_conditions"]) == 2

    # Critical risk category also triggers THESIS_BROKEN
    thesis2 = it.normalize_thesis(_sample_thesis(exit_conditions=[]))
    rev2 = it.review_thesis(
        thesis2,
        fundamentals=_fund_payload(overall="strong"),
        risk_analysis={"categories": {"policy": {"severity": "CRITICAL", "evidence": "delisting notice"}}},
        as_of="2026-09-17",
    )
    assert rev2["status"] == "THESIS_BROKEN"


# ============================================================
# Integration: Store persistence during review + analyze_stock + CLI
# ============================================================

def test_analyze_stock_and_cli_with_thesis_and_db(tmp_path, monkeypatch, capsys):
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

    import fundamentals as fnd
    def stub_fund(market, code, env=None):
        e = env if env is not None else fnd._envelope(market, code)
        e["metrics"].update({
            "roe_pct": 25.0, "net_margin_pct": 30.0,
            "revenue_growth_pct": 14.0, "profit_growth_pct": 16.0,
            "debt_ratio_pct": 25.0, "current_ratio": 3.0,
            "cash_conversion_ratio": 1.1,
        })
        e["source"] = "stub"
        e["missing"] = {}
        return fnd._fill_missing(e)

    monkeypatch.setitem(fnd._FETCHERS, "akshare", stub_fund)

    db_path = str(tmp_path / "thesis.db")
    thesis_obj = _sample_thesis(
        ticker="600519", company_name="贵州茅台", buy_price=100.0,
        exit_conditions=["ROE < 15%", "debt_ratio > 60%"],
    )
    res = sdf.analyze_stock("600519", fetch_fundamentals=True,
                            thesis=thesis_obj, thesis_db=db_path)
    assert res["thesis_review"]["schema_type"] == "investment_thesis_review"
    assert res["thesis_review"]["status"] == "THESIS_VALID"

    # Persisted to thesis_db with updated status & history
    with Store(db_path) as st:
        row = st.get_thesis("600519")
        assert row["status"] == "THESIS_VALID"
        assert len(row["status_history"]) == 1

    # CLI run reading from thesis_db without passing --thesis again
    monkeypatch.setattr(sdf.sys, "argv", [
        "stock_data_fetcher.py",
        "--stocks", "600519",
        "--fundamentals",
        "--thesis-db", db_path,
    ])
    sdf.main()
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["success"] is True
    assert cli_out["stocks"][0]["thesis_review"]["status"] == "THESIS_VALID"
    assert len(cli_out["stocks"][0]["thesis_review"]["thesis"]["status_history"]) == 2


def test_summary_text_and_demo(tmp_path):
    db = str(tmp_path / "d.db")
    it._demo(db)
    with Store(db) as st:
        saved = st.get_thesis("600519")
        assert saved["status"] == "THESIS_VALID"
        s = it.summary_text(saved)
        assert "600519" in s and "THESIS_VALID" in s
