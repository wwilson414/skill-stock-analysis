#!/usr/bin/env python3
"""N-08 investment thesis recording, persistence, and review workflow (HANDOFF §17.3).

Allows investors to record structured investment theses (ticker, market,
company, buy date/price/size/currency, buy reason, core thesis, holding period,
return drivers, main risks, exit conditions, follow-up indicators, review
schedule, review notes) and periodically review them against current
fundamental, valuation, price, and analytical risk evidence.

Review statuses (strict enum):
- `THESIS_VALID`
- `THESIS_WEAKENED`
- `THESIS_BROKEN`
- `INSUFFICIENT_DATA`

Rules:
- Missing evidence NEVER validates a thesis: without fundamental evidence
  (or when explicit exit conditions cannot be verified because fundamentals are
  absent), the review degrades to `INSUFFICIENT_DATA`.
- Status transitions record timestamped audit entries in `status_history`.
- Persistence delegates to `Store` (`investment_theses` table in `store.py`).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
import math
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

THESIS_STATUSES = (
    "THESIS_VALID",
    "THESIS_WEAKENED",
    "THESIS_BROKEN",
    "INSUFFICIENT_DATA",
)
THESIS_SCHEMA_TYPE = "investment_thesis"
THESIS_REVIEW_SCHEMA_TYPE = "investment_thesis_review"

SCHEDULE_DAYS = {
    "daily": 1,
    "weekly": 7,
    "monthly": 30,
    "quarterly": 90,
    "semiannual": 180,
    "semi-annual": 180,
    "annual": 365,
    "yearly": 365,
}

_MARKET_CURRENCY = {"cn_a": "CNY", "cn_hk": "HKD", "us": "USD"}

_METRIC_ALIASES = {
    "roe": "roe_pct",
    "roe_pct": "roe_pct",
    "roic": "roic_pct",
    "roic_pct": "roic_pct",
    "gross_margin": "gross_margin_pct",
    "gross_margin_pct": "gross_margin_pct",
    "net_margin": "net_margin_pct",
    "net_margin_pct": "net_margin_pct",
    "revenue_growth": "revenue_growth_pct",
    "revenue_growth_pct": "revenue_growth_pct",
    "profit_growth": "profit_growth_pct",
    "profit_growth_pct": "profit_growth_pct",
    "debt_ratio": "debt_ratio_pct",
    "debt_ratio_pct": "debt_ratio_pct",
    "debt_to_assets": "debt_ratio_pct",
    "current_ratio": "current_ratio",
    "cash_conversion": "cash_conversion_ratio",
    "cash_conversion_ratio": "cash_conversion_ratio",
    "ocf": "ocf",
    "fcf": "fcf",
    "pe": "pe_ttm",
    "pe_ttm": "pe_ttm",
    "pe_ratio": "pe_ratio",
    "pb": "pb_ratio",
    "pb_ratio": "pb_ratio",
    "ps": "ps_ratio",
    "ps_ratio": "ps_ratio",
    "ev_ebitda": "ev_ebitda",
    "dividend_yield": "dividend_yield_pct",
    "dividend_yield_pct": "dividend_yield_pct",
    "price": "price",
    "current_price": "price",
    "price_drop_pct": "price_drop_pct",
    "drawdown_from_buy_pct": "price_drop_pct",
}

_EXIT_RULE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(<=|>=|<|>|==|=)\s*(-?\d+(?:\.\d+)?)\s*%?\s*$"
)


def _safe_num(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _normalize_ticker(raw_ticker: str) -> tuple[str, str]:
    s = str(raw_ticker or "").strip().upper()
    if not s:
        return "", "unknown"
    if s.endswith(".HK") and s[:-3].isdigit():
        return s[:-3].zfill(5), "cn_hk"
    if s.startswith("HK") and s[2:].isdigit():
        return s[2:].zfill(5), "cn_hk"
    if s.isdigit() and len(s) == 6:
        return s, "cn_a"
    if "." in s:
        base, suf = s.rsplit(".", 1)
        if suf in ("SH", "SZ", "SS", "BJ") and base.isdigit():
            return base, "cn_a"
    if s[:2] in ("SH", "SZ", "BJ") and s[2:].isdigit():
        return s[2:], "cn_a"
    if s.isalpha() and s.isascii() and 1 <= len(s) <= 5:
        return s, "us"
    return s, "unknown"


def _norm_market(market_raw, ticker: str) -> str:
    if market_raw:
        m = str(market_raw).strip().lower()
        aliases = {
            "cn_a": "cn_a", "a": "cn_a", "a-share": "cn_a", "ashare": "cn_a", "cn": "cn_a",
            "cn_hk": "cn_hk", "hk": "cn_hk", "hongkong": "cn_hk", "hkex": "cn_hk",
            "us": "us", "usa": "us", "nasdaq": "us", "nyse": "us",
        }
        if m in aliases:
            return aliases[m]
    _, inferred = _normalize_ticker(ticker)
    return inferred


def _norm_list(val) -> list:
    if val is None:
        return []
    if isinstance(val, list):
        return [v for v in val if v not in (None, "")]
    if isinstance(val, str):
        return [val] if val.strip() else []
    return [val]


def compute_next_review_date(review_schedule: str | None,
                             anchor_date: str | None = None) -> str | None:
    """Compute YYYY-MM-DD next review date from schedule string and anchor date."""
    sched = str(review_schedule or "").strip()
    if not sched:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", sched):
        return sched

    anchor_dt = None
    if anchor_date:
        try:
            anchor_dt = datetime.strptime(str(anchor_date)[:10], "%Y-%m-%d")
        except ValueError:
            anchor_dt = None
    if anchor_dt is None:
        anchor_dt = datetime.now()

    low = sched.lower()
    days = SCHEDULE_DAYS.get(low)
    if days is None:
        m = re.match(r"^(\d+)\s*d(?:ays?)?$", low)
        if m:
            days = int(m.group(1))
    if days is None:
        return None
    return (anchor_dt + timedelta(days=days)).strftime("%Y-%m-%d")


def normalize_thesis(raw: dict, now_iso: str = None) -> dict:
    """Normalize a user/stored investment thesis payload into the N-08 contract."""
    r = dict(raw or {})
    raw_tkr = str(r.get("raw_ticker") or r.get("ticker") or r.get("code") or "").strip()
    norm_tkr, inferred_mkt = _normalize_ticker(raw_tkr)
    if not norm_tkr:
        raise ValueError("thesis requires a non-empty 'ticker'")

    market = _norm_market(r.get("market"), raw_tkr)
    if market == "unknown":
        market = inferred_mkt

    currency = str(r.get("currency") or _MARKET_CURRENCY.get(market) or "").strip().upper() or None
    now_str = now_iso or datetime.now().isoformat()
    today_str = now_str[:10]

    buy_date = str(r.get("buy_date") or today_str)[:10]
    last_reviewed = r.get("last_reviewed_at")
    anchor = str(last_reviewed)[:10] if last_reviewed else buy_date
    sched = str(r.get("review_schedule") or "quarterly").strip()
    next_rev = r.get("next_review_date") or compute_next_review_date(sched, anchor)

    status = str(r.get("status") or "INSUFFICIENT_DATA").strip().upper()
    if status not in THESIS_STATUSES:
        status = "INSUFFICIENT_DATA"

    notes = r.get("review_notes") if r.get("review_notes") is not None else r.get("notes")

    return {
        "schema_type": THESIS_SCHEMA_TYPE,
        "ticker": norm_tkr,
        "raw_ticker": raw_tkr or norm_tkr,
        "market": market,
        "company_name": r.get("company_name") or r.get("name") or "",
        "buy_date": buy_date,
        "buy_price": _safe_num(r.get("buy_price")),
        "position_size": _safe_num(r.get("position_size")),
        "currency": currency,
        "buy_reason": r.get("buy_reason") or "",
        "core_thesis": r.get("core_thesis") or "",
        "expected_holding_period": r.get("expected_holding_period") or "",
        "expected_return_drivers": _norm_list(r.get("expected_return_drivers")),
        "main_risks": _norm_list(r.get("main_risks")),
        "exit_conditions": _norm_list(r.get("exit_conditions")),
        "follow_up_indicators": _norm_list(r.get("follow_up_indicators")),
        "review_schedule": sched,
        "next_review_date": next_rev,
        "review_notes": notes or "",
        "status": status,
        "status_history": list(r.get("status_history") or []),
        "last_reviewed_at": last_reviewed,
        "created_at": r.get("created_at") or now_str,
        "updated_at": r.get("updated_at") or now_str,
    }


def _collect_metrics(thesis: dict, stock_result: dict | None,
                     fundamentals: dict | None, valuation: dict | None,
                     risk_analysis: dict | None) -> tuple[dict, dict, dict, dict]:
    """Assemble current metric snapshot and extracted component analyses."""
    sr = stock_result if isinstance(stock_result, dict) else {}
    f_obj = fundamentals if fundamentals is not None else sr.get("fundamentals")
    v_obj = valuation if valuation is not None else sr.get("valuation")
    ra_obj = risk_analysis if risk_analysis is not None else sr.get("risk_analysis")
    rt = sr.get("realtime") or {}

    f_data = (f_obj.get("data") if isinstance(f_obj, dict) and isinstance(f_obj.get("data"), dict) else f_obj) or {}
    f_ana = (f_obj.get("analysis") if isinstance(f_obj, dict) and isinstance(f_obj.get("analysis"), dict) else (
        f_obj if isinstance(f_obj, dict) and "dimensions" in f_obj else {}
    )) or {}

    v_data = (v_obj.get("data") if isinstance(v_obj, dict) and isinstance(v_obj.get("data"), dict) else v_obj) or {}
    v_ana = (v_obj.get("analysis") if isinstance(v_obj, dict) and isinstance(v_obj.get("analysis"), dict) else (
        v_obj if isinstance(v_obj, dict) and "classification" in v_obj else {}
    )) or {}

    metrics: dict[str, float | None] = {}
    for src in (f_data.get("metrics") or {}, v_data.get("metrics") or {}):
        for k, val in src.items():
            num = _safe_num(val)
            if num is not None:
                metrics[k] = num

    if metrics.get("pe_ttm") is None and metrics.get("pe_ratio") is not None:
        metrics["pe_ttm"] = metrics["pe_ratio"]
    if metrics.get("pe_ratio") is None and metrics.get("pe_ttm") is not None:
        metrics["pe_ratio"] = metrics["pe_ttm"]

    price = _safe_num(rt.get("price") or v_data.get("price"))
    if price is None and sr.get("recent_bars"):
        bars = sr["recent_bars"]
        if isinstance(bars, list) and bars:
            price = _safe_num(bars[-1].get("close"))
    if price is not None:
        metrics["price"] = price

    buy_price = _safe_num(thesis.get("buy_price"))
    if price is not None and buy_price is not None and buy_price > 0:
        pnl_pct = (price - buy_price) / buy_price * 100.0
        metrics["unrealized_pnl_pct"] = round(pnl_pct, 2)
        metrics["price_drop_pct"] = round(max(0.0, -pnl_pct), 2)

    return metrics, f_ana, v_ana, (ra_obj if isinstance(ra_obj, dict) else {})


def _compare(val: float, op: str, threshold: float) -> bool:
    if op == "<":
        return val < threshold
    if op == "<=":
        return val <= threshold
    if op == ">":
        return val > threshold
    if op == ">=":
        return val >= threshold
    if op in ("==", "="):
        return abs(val - threshold) < 1e-9
    return False


def _evaluate_exit_conditions(exit_conditions: list, metrics: dict,
                              risk_analysis: dict, stock_result: dict | None):
    """Evaluate structured or string exit conditions without guessing missing data."""
    breached: list[dict] = []
    passed: list[dict] = []
    unverified: list[dict] = []

    cats = (risk_analysis or {}).get("categories") or {}
    policy_ev = str((cats.get("policy") or {}).get("evidence") or "").lower()
    news_ev = str((stock_result or {}).get("news_summary") or "").lower()

    for cond in exit_conditions or []:
        if isinstance(cond, dict):
            raw_key = str(cond.get("metric") or "").strip().lower()
            metric_key = _METRIC_ALIASES.get(raw_key, raw_key)
            op = str(cond.get("op") or "<").strip()
            thresh = _safe_num(cond.get("threshold"))
            label = cond.get("label") or f"{metric_key} {op} {thresh}"
            if not metric_key or thresh is None:
                unverified.append({"condition": label, "reason": "unrecognized structured rule"})
                continue
            cur = _safe_num(metrics.get(metric_key))
            if cur is None:
                unverified.append({"condition": label, "metric": metric_key, "reason": f"metric '{metric_key}' unavailable"})
            elif _compare(cur, op, thresh):
                breached.append({"condition": label, "metric": metric_key, "actual": cur, "threshold": thresh})
            else:
                passed.append({"condition": label, "metric": metric_key, "actual": cur, "threshold": thresh})
            continue

        text = str(cond or "").strip()
        if not text:
            continue
        low = text.lower()
        if "delist" in low:
            if "delisting" in policy_ev or "delisting" in news_ev:
                breached.append({"condition": text, "metric": "delisting", "actual": True, "threshold": True})
            elif cats.get("policy", {}).get("severity") not in (None, "INSUFFICIENT_DATA"):
                passed.append({"condition": text, "metric": "delisting", "actual": False, "threshold": True})
            else:
                unverified.append({"condition": text, "metric": "delisting", "reason": "policy status unavailable"})
            continue

        m = _EXIT_RULE_RE.match(text)
        if m:
            raw_key, op, thresh_s = m.group(1).lower(), m.group(2), m.group(3)
            metric_key = _METRIC_ALIASES.get(raw_key, raw_key)
            thresh = float(thresh_s)
            cur = _safe_num(metrics.get(metric_key))
            if cur is None:
                unverified.append({"condition": text, "metric": metric_key, "reason": f"metric '{metric_key}' unavailable"})
            elif _compare(cur, op, thresh):
                breached.append({"condition": text, "metric": metric_key, "actual": cur, "threshold": thresh})
            else:
                passed.append({"condition": text, "metric": metric_key, "actual": cur, "threshold": thresh})
        else:
            unverified.append({"condition": text, "reason": "qualitative or manual exit condition"})

    return breached, passed, unverified


def review_thesis(
    thesis: dict,
    stock_result: dict = None,
    fundamentals: dict = None,
    valuation: dict = None,
    risk_analysis: dict = None,
    as_of: str = None,
    review_notes: str = None,
    store=None,
) -> dict:
    """Compare original investment thesis against current evidence (N-08).

    Returns `{schema_type, ticker, status, previous_status, status_changed,
    reviewed_at, as_of, next_review_date, unrealized_pnl_pct, checks,
    breached_exit_conditions, unverified_exit_conditions, supporting_evidence,
    weakening_evidence, warnings, recommended_action, thesis}`.
    """
    norm = normalize_thesis(thesis)
    prev_status = norm["status"]
    now_iso = datetime.now().isoformat()
    eff_as_of = str(
        as_of
        or (stock_result or {}).get("as_of")
        or now_iso[:10]
    )[:10]

    metrics, f_ana, v_ana, ra_obj = _collect_metrics(
        norm, stock_result, fundamentals, valuation, risk_analysis
    )
    breached, passed, unverified = _evaluate_exit_conditions(
        norm["exit_conditions"], metrics, ra_obj, stock_result
    )

    dims = f_ana.get("dimensions") or {}
    core_dim_names = ("profitability", "growth", "cash_flow_quality", "financial_safety")
    weak_dims = [d for d in core_dim_names if (dims.get(d) or {}).get("level") == "weak"]
    graded_dims = [
        d for d in core_dim_names
        if (dims.get(d) or {}).get("level") in ("strong", "ok", "weak")
    ]
    fund_overall = f_ana.get("overall")
    has_fund_evidence = bool(graded_dims) or (fund_overall in ("strong", "ok", "weak"))

    val_cls = v_ana.get("classification")
    val_abnormals = v_ana.get("abnormal_metrics") or {}
    ra_cats = ra_obj.get("categories") or {}
    crit_cats = [
        c for c in ("financial", "business", "policy", "valuation")
        if (ra_cats.get(c) or {}).get("severity") == "CRITICAL"
    ]
    high_cats = [
        c for c in ("financial", "business", "policy", "valuation")
        if (ra_cats.get(c) or {}).get("severity") == "HIGH"
    ]

    price_drop_pct = _safe_num(metrics.get("price_drop_pct"))
    pnl_pct = _safe_num(metrics.get("unrealized_pnl_pct"))
    phase = (((stock_result or {}).get("indicators") or {}).get("context") or {}).get("phase")

    supporting: list[str] = []
    weakening: list[str] = []
    warnings: list[str] = []

    if has_fund_evidence:
        supporting.append(f"fundamentals overall={fund_overall}")
    for d in graded_dims:
        lvl = dims[d]["level"]
        if lvl in ("strong", "ok"):
            supporting.append(f"{d}={lvl}")
    for p in passed:
        supporting.append(f"exit check passed: {p['condition']} (actual={p['actual']})")
    if val_cls in ("LOW", "REASONABLE"):
        supporting.append(f"valuation={val_cls}")

    for b in breached:
        weakening.append(f"exit condition breached: {b['condition']} (actual={b['actual']})")
    for d in weak_dims:
        weakening.append(f"fundamental dimension weak: {d}")
    if crit_cats:
        weakening.append("critical risk(s): " + ", ".join(crit_cats))
    if high_cats:
        weakening.append("high risk(s): " + ", ".join(high_cats))
    if val_cls in ("EXPENSIVE", "EXTREME"):
        weakening.append(f"valuation stretched ({val_cls})")
    if val_abnormals:
        weakening.append("abnormal valuation multiple(s): " + ", ".join(val_abnormals))
    if price_drop_pct is not None and price_drop_pct >= 15.0 and phase == "downtrend_decline":
        weakening.append(f"price down {price_drop_pct:.1f}% from buy_price in downtrend_decline")

    for u in unverified:
        warnings.append(f"unverified exit condition '{u['condition']}': {u['reason']}")
    if not has_fund_evidence:
        warnings.append("fundamentals unavailable or insufficient: cannot validate thesis without fundamental evidence")

    # Deterministic classification (A -> B -> C -> D)
    quant_unverified = [u for u in unverified if "metric" in u]
    if (
        breached
        or crit_cats
        or (fund_overall == "weak" and len(weak_dims) >= 2)
        or "pb" in val_abnormals
    ):
        status = "THESIS_BROKEN"
        reason = weakening[0] if weakening else "exit condition or critical fundamental/risk breach"
    elif (not has_fund_evidence) or (
        quant_unverified and not passed and not graded_dims
    ):
        status = "INSUFFICIENT_DATA"
        reason = "insufficient fundamental/metric evidence to validate original thesis"
    elif (
        weak_dims
        or val_cls in ("EXPENSIVE", "EXTREME")
        or "pe" in val_abnormals
        or high_cats
        or (price_drop_pct is not None and price_drop_pct >= 15.0 and phase == "downtrend_decline")
    ):
        status = "THESIS_WEAKENED"
        reason = weakening[0] if weakening else "weakening fundamental, valuation, or risk signal"
    else:
        status = "THESIS_VALID"
        reason = "fundamentals supportive, no exit conditions breached, and no elevated fundamental/policy risks"

    rec_map = {
        "THESIS_VALID": "HOLD_OR_ADD_ON_STRENGTH",
        "THESIS_WEAKENED": "REDUCE_OR_TIGHTEN_REVIEW",
        "THESIS_BROKEN": "SELL_OR_EXIT",
        "INSUFFICIENT_DATA": "RECHECK_REQUIRED",
    }

    status_changed = status != prev_status
    next_rev = compute_next_review_date(norm["review_schedule"], eff_as_of) or norm["next_review_date"]

    history = list(norm.get("status_history") or [])
    history.append({
        "timestamp": now_iso,
        "as_of": eff_as_of,
        "from_status": prev_status,
        "to_status": status,
        "status_changed": status_changed,
        "reason": reason,
        "evidence": (weakening if status in ("THESIS_BROKEN", "THESIS_WEAKENED") else supporting)[:4],
    })

    norm["status"] = status
    norm["status_history"] = history
    norm["last_reviewed_at"] = now_iso
    norm["next_review_date"] = next_rev
    norm["updated_at"] = now_iso
    if review_notes:
        norm["review_notes"] = (
            f"{norm['review_notes']}\n[{eff_as_of}] {review_notes}".strip()
            if norm.get("review_notes")
            else f"[{eff_as_of}] {review_notes}"
        )

    if store is not None:
        norm = store.save_thesis(norm)
        norm["schema_type"] = THESIS_SCHEMA_TYPE

    return {
        "schema_type": THESIS_REVIEW_SCHEMA_TYPE,
        "ticker": norm["ticker"],
        "market": norm["market"],
        "company_name": norm["company_name"],
        "status": status,
        "previous_status": prev_status,
        "status_changed": status_changed,
        "reviewed_at": now_iso,
        "as_of": eff_as_of,
        "next_review_date": next_rev,
        "buy_price": norm["buy_price"],
        "current_price": metrics.get("price"),
        "currency": norm["currency"],
        "unrealized_pnl_pct": pnl_pct,
        "checks": {
            "passed_exit_conditions": passed,
            "breached_exit_conditions": breached,
            "unverified_exit_conditions": unverified,
            "fundamentals_overall": fund_overall,
            "weak_fundamental_dimensions": weak_dims,
            "valuation_classification": val_cls,
            "critical_risk_categories": crit_cats,
            "high_risk_categories": high_cats,
        },
        "breached_exit_conditions": breached,
        "unverified_exit_conditions": unverified,
        "supporting_evidence": supporting,
        "weakening_evidence": weakening,
        "warnings": warnings,
        "recommended_action": rec_map[status],
        "thesis": norm,
    }


def summary_text(review_or_thesis: dict) -> str:
    """One-line summary for logs and reports."""
    if not isinstance(review_or_thesis, dict):
        return "no investment thesis"
    if review_or_thesis.get("schema_type") == THESIS_REVIEW_SCHEMA_TYPE:
        return (
            f"thesis {review_or_thesis.get('ticker')}: status={review_or_thesis.get('status')} "
            f"(prev={review_or_thesis.get('previous_status')}), "
            f"breached_exits={len(review_or_thesis.get('breached_exit_conditions') or [])}, "
            f"next_review={review_or_thesis.get('next_review_date')}"
        )
    return (
        f"thesis {review_or_thesis.get('ticker')}: status={review_or_thesis.get('status')}, "
        f"schedule={review_or_thesis.get('review_schedule')}, "
        f"next_review={review_or_thesis.get('next_review_date')}"
    )


def _demo(db_path: str):
    from store import Store
    with Store(db_path) as st:
        thesis = normalize_thesis({
            "ticker": "600519",
            "company_name": "贵州茅台",
            "buy_date": "2026-01-15",
            "buy_price": 1500.0,
            "position_size": 0.10,
            "buy_reason": "wide moat consumer franchise",
            "core_thesis": "ROE > 20% and high cash conversion compound value",
            "expected_holding_period": "3-5 years",
            "expected_return_drivers": ["steady volume/price mix", "dividend payout"],
            "main_risks": ["macro consumption slowdown"],
            "exit_conditions": ["ROE < 15%", "debt_ratio > 60%"],
            "follow_up_indicators": ["roe_pct", "cash_conversion_ratio"],
            "review_schedule": "quarterly",
        })
        st.save_thesis(thesis)
        rev = review_thesis(
            st.get_thesis("600519"),
            fundamentals={
                "data": {"metrics": {"roe_pct": 24.0, "debt_ratio_pct": 22.0, "cash_conversion_ratio": 1.1}},
                "analysis": {
                    "overall": "strong",
                    "dimensions": {
                        "profitability": {"level": "strong"},
                        "growth": {"level": "ok"},
                        "cash_flow_quality": {"level": "strong"},
                        "financial_safety": {"level": "strong"},
                    },
                },
            },
            as_of="2026-09-17",
            store=st,
        )
        print(f"[thesis] demo OK -> {db_path}")
        print(f"[thesis] {summary_text(rev)}")


def main():
    from store import Store

    ap = argparse.ArgumentParser(description="N-08 investment thesis manager & reviewer")
    ap.add_argument("--db", default="reports/signals.db", help="SQLite database path")
    ap.add_argument("--save", type=str, default=None, help="JSON string or file path of thesis to save/upsert")
    ap.add_argument("--get", type=str, default=None, help="Fetch thesis by ticker")
    ap.add_argument("--list", action="store_true", help="List all saved theses")
    ap.add_argument("--due", nargs="?", const=datetime.now().strftime("%Y-%m-%d"),
                    default=None, help="List theses due for review on or before YYYY-MM-DD")
    ap.add_argument("--review", type=str, default=None, help="Review saved thesis for ticker")
    ap.add_argument("--fundamentals", type=str, default=None, help="Optional JSON string/file for review fundamentals")
    ap.add_argument("--demo", action="store_true", help="Run hermetic demo in temp db")
    args = ap.parse_args()

    if args.demo:
        db = os.path.join(tempfile.gettempdir(), "thesis_demo.db")
        if os.path.exists(db):
            os.remove(db)
        _demo(db)
        return

    def _load_json(val):
        if os.path.isfile(val):
            with open(val, "r", encoding="utf-8") as fh:
                return json.load(fh)
        return json.loads(val)

    with Store(args.db) as st:
        if args.save:
            saved = st.save_thesis(normalize_thesis(_load_json(args.save)))
            print(json.dumps(saved, ensure_ascii=False, indent=2))
        elif args.get:
            item = st.get_thesis(args.get)
            print(json.dumps(item, ensure_ascii=False, indent=2))
        elif args.due is not None:
            rows = st.query_theses(due_on_or_before=args.due)
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        elif args.review:
            item = st.get_thesis(args.review)
            if not item:
                raise SystemExit(f"No thesis found for {args.review}")
            f_obj = _load_json(args.fundamentals) if args.fundamentals else None
            rev = review_thesis(item, fundamentals=f_obj, store=st)
            print(json.dumps(rev, ensure_ascii=False, indent=2))
        elif args.list:
            rows = st.query_theses()
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            ap.print_help()


if __name__ == "__main__":
    main()
