"""N-06 stock analysis risk classification model (HANDOFF §17.2).

Strict separation of responsibilities:
- `references/risk_monitor.py` (`RiskMonitor`) handles paper-trading execution
  risk controls (per-stock / per-phase caps, stop-loss, circuit breaker, EOD).
- This module (`risk_analysis.py`) classifies analytical investment risks across
  9 categories x 4 graded severity levels (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`)
  plus `INSUFFICIENT_DATA` when evidence is absent.

Rules:
- Never fabricate risk facts when evidence is missing: unassessed categories
  emit `severity="INSUFFICIENT_DATA"`, `status="INSUFFICIENT_DATA"`, and surface
  explicit `data_warnings`.
- Every risk flag conforms to:
  `{category, category_label, severity, status, evidence, evidence_items, impact, monitoring_indicator}`.
- Feeds `build_decision()` in `stock_data_fetcher.py` so `HIGH` / `CRITICAL`
  risks can block `BUY_CANDIDATE` and degrade confidence.
"""
from __future__ import annotations

import math

RISK_CATEGORIES = (
    "financial",
    "business",
    "valuation",
    "technical",
    "market",
    "liquidity",
    "policy",
    "currency",
    "portfolio_concentration",
)

RISK_CATEGORY_LABELS = {
    "financial": "Financial risk",
    "business": "Business risk",
    "valuation": "Valuation risk",
    "technical": "Technical risk",
    "market": "Market risk",
    "liquidity": "Liquidity risk",
    "policy": "Policy/regulatory risk",
    "currency": "Currency risk",
    "portfolio_concentration": "Portfolio concentration risk",
}

RISK_LEVELS = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
RISK_SEVERITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL", "INSUFFICIENT_DATA")

# Weighting for overall risk score across the 5 core risk-review categories
# documented in docs/SKILL.md §9.3.
RISK_REVIEW_WEIGHTS = {
    "financial": 0.30,
    "business": 0.25,
    "valuation": 0.20,
    "market": 0.15,
    "technical": 0.10,
}

_SEVERITY_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
_RANK_TO_SEVERITY = {v: k for k, v in _SEVERITY_RANK.items()}
_SEVERITY_SCORE = {"LOW": 20.0, "MEDIUM": 50.0, "HIGH": 80.0, "CRITICAL": 100.0}

_MARKET_CURRENCY = {"cn_a": "CNY", "cn_hk": "HKD", "us": "USD"}


def _safe_num(v):
    """Coerce scalar to finite float or None."""
    try:
        if v is None or isinstance(v, bool):
            return None
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except (TypeError, ValueError):
        return None


def _norm_currency(c):
    if not c:
        return None
    s = str(c).strip().upper()
    if s in ("RMB", "CNH"):
        return "CNY"
    return s or None


def _norm_weight(val) -> float | None:
    """Normalize weight whether expressed as fraction (0.15) or percent (15.0)."""
    f = _safe_num(val)
    if f is None or f < 0:
        return None
    if f > 1.0:
        return f / 100.0
    return f


def _make_flag(category: str, severity: str, evidence_items: list[str],
               impact: str, monitoring_indicator: str) -> dict:
    """Build a contract-compliant risk flag object."""
    if category not in RISK_CATEGORIES:
        raise ValueError(f"Unknown risk category: {category}")
    if severity not in RISK_SEVERITIES:
        raise ValueError(f"Invalid risk severity: {severity}")
    clean_items = [str(x).strip() for x in (evidence_items or []) if str(x).strip()]
    if not clean_items:
        clean_items = [f"no {category} evidence available"]
    return {
        "category": category,
        "category_label": RISK_CATEGORY_LABELS[category],
        "severity": severity,
        "status": "INSUFFICIENT_DATA" if severity == "INSUFFICIENT_DATA" else "assessed",
        "evidence": "; ".join(clean_items),
        "evidence_items": clean_items,
        "impact": str(impact),
        "monitoring_indicator": str(monitoring_indicator),
    }


def _extract_fundamentals(fundamentals):
    """Return (metrics_dict, analysis_dict, envelope_dict) from fundamentals payload."""
    if not isinstance(fundamentals, dict) or not fundamentals:
        return {}, {}, {}
    if isinstance(fundamentals.get("data"), dict) or isinstance(fundamentals.get("analysis"), dict):
        data = fundamentals.get("data") or {}
        analysis = fundamentals.get("analysis") or {}
    elif "metrics" in fundamentals:
        data = fundamentals
        analysis = {}
    elif "dimensions" in fundamentals or "overall" in fundamentals:
        data = {}
        analysis = fundamentals
    else:
        data, analysis = {}, {}
    metrics = data.get("metrics") or {}
    return metrics, analysis, data


def _extract_valuation_bundle(valuation):
    """Return (analysis_dict, envelope_dict) from valuation payload."""
    if not isinstance(valuation, dict) or not valuation:
        return None, {}
    if isinstance(valuation.get("analysis"), dict) or isinstance(valuation.get("data"), dict):
        return valuation.get("analysis"), (valuation.get("data") or {})
    if "classification" in valuation:
        return valuation, {}
    if "metrics" in valuation:
        return None, valuation
    return None, {}


def _max_rsi(rsi_data: dict):
    rsi_data = rsi_data or {}
    vals = [
        v for v in (
            _safe_num(rsi_data.get("RSI6")),
            _safe_num(rsi_data.get("RSI12")),
            _safe_num(rsi_data.get("rsi6")),
            _safe_num(rsi_data.get("rsi12")),
        )
        if v is not None
    ]
    return max(vals) if vals else None


# ------------------------------------------------------------------
# Per-category deterministic evaluators (9 categories)
# ------------------------------------------------------------------

def _assess_financial(fundamentals) -> dict:
    metrics, analysis, _ = _extract_fundamentals(fundamentals)
    dims = analysis.get("dimensions") or {}
    fin_safety = (dims.get("financial_safety") or {}).get("level")
    cf_quality = (dims.get("cash_flow_quality") or {}).get("level")
    overall = analysis.get("overall")

    debt_ratio = _safe_num(metrics.get("debt_ratio_pct"))
    current_ratio = _safe_num(metrics.get("current_ratio"))
    ocf = _safe_num(metrics.get("ocf"))
    fcf = _safe_num(metrics.get("fcf"))
    ccr = _safe_num(metrics.get("cash_conversion_ratio"))
    interest_debt = _safe_num(metrics.get("interest_debt"))
    net_profit = _safe_num(metrics.get("net_profit"))

    has_metrics = any(
        v is not None
        for v in (debt_ratio, current_ratio, ocf, fcf, ccr, interest_debt)
    )
    has_grades = any(
        lvl in ("strong", "ok", "weak") for lvl in (fin_safety, cf_quality)
    )

    if not has_metrics and not has_grades:
        if overall in ("strong", "ok"):
            return _make_flag(
                "financial", "LOW",
                [f"fundamental analysis overall={overall}"],
                "balance sheet and cash flow appear supportive from aggregate fundamentals",
                "debt-to-assets, current ratio, OCF and FCF",
            )
        if overall == "weak":
            return _make_flag(
                "financial", "MEDIUM",
                ["fundamental analysis overall=weak"],
                "financial resilience may be constrained; verify leverage and cash conversion",
                "debt-to-assets, current ratio, OCF and FCF",
            )
        return _make_flag(
            "financial", "INSUFFICIENT_DATA",
            ["no balance sheet or cash flow metrics available"],
            "financial solvency and cash-flow risk cannot be verified",
            "debt-to-assets, current ratio, OCF and FCF",
        )

    ev = []
    if debt_ratio is not None:
        ev.append(f"debt/assets {debt_ratio:.1f}%")
    if current_ratio is not None:
        ev.append(f"current ratio {current_ratio:.2f}")
    if ocf is not None:
        ev.append(f"OCF {ocf}")
    if fcf is not None:
        ev.append(f"FCF {fcf}")
    if ccr is not None:
        ev.append(f"cash conversion {ccr:.2f}")
    if fin_safety and fin_safety != "insufficient":
        ev.append(f"financial_safety={fin_safety}")
    if cf_quality and cf_quality != "insufficient":
        ev.append(f"cash_flow_quality={cf_quality}")

    is_critical = (
        (debt_ratio is not None and debt_ratio >= 85.0)
        or (current_ratio is not None and current_ratio < 0.7)
        or (
            debt_ratio is not None and debt_ratio >= 70.0
            and ((ocf is not None and ocf < 0) or (current_ratio is not None and current_ratio < 1.0))
        )
        or (
            ocf is not None and ocf < 0
            and fcf is not None and fcf < 0
            and net_profit is not None and net_profit < 0
        )
    )
    if is_critical:
        return _make_flag(
            "financial", "CRITICAL", ev,
            "severe leverage, liquidity crunch, or cash-burn risk threatens capital preservation",
            "debt/assets, short-term debt coverage, OCF and FCF inflection",
        )

    is_high = (
        (debt_ratio is not None and debt_ratio > 70.0)
        or (current_ratio is not None and current_ratio < 1.0)
        or (ocf is not None and ocf < 0)
        or (ccr is not None and ccr < 0)
        or (fin_safety == "weak" and cf_quality == "weak")
    )
    if is_high:
        return _make_flag(
            "financial", "HIGH", ev,
            "elevated leverage or weak operating cash flow limits downside protection",
            "debt/assets, current ratio, OCF and cash conversion ratio",
        )

    is_medium = (
        (debt_ratio is not None and debt_ratio > 50.0)
        or (current_ratio is not None and current_ratio < 1.5)
        or (fcf is not None and fcf < 0)
        or (ccr is not None and ccr < 0.8)
        or fin_safety == "weak"
        or cf_quality == "weak"
    )
    if is_medium:
        return _make_flag(
            "financial", "MEDIUM", ev,
            "moderate balance-sheet or free-cash-flow pressure requires periodic tracking",
            "quarterly leverage, current ratio and FCF",
        )

    return _make_flag(
        "financial", "LOW", ev,
        "conservative leverage and positive cash-flow backing",
        "debt/assets, current ratio and OCF/net profit",
    )


def _assess_business(fundamentals, news_summary=None) -> dict:
    metrics, analysis, _ = _extract_fundamentals(fundamentals)
    dims = analysis.get("dimensions") or {}
    prof_level = (dims.get("profitability") or {}).get("level")
    growth_level = (dims.get("growth") or {}).get("level")
    comp_level = (dims.get("competitive_position") or {}).get("level")
    overall = analysis.get("overall")

    roe = _safe_num(metrics.get("roe_pct"))
    roic = _safe_num(metrics.get("roic_pct"))
    gross_margin = _safe_num(metrics.get("gross_margin_pct"))
    net_margin = _safe_num(metrics.get("net_margin_pct"))
    rev_growth = _safe_num(metrics.get("revenue_growth_pct"))
    prof_growth = _safe_num(metrics.get("profit_growth_pct"))

    ns = news_summary if isinstance(news_summary, dict) else {}
    has_major_news = bool(ns.get("has_major_risk"))
    news_sentiment = ns.get("sentiment_label") or ns.get("overall_sentiment")

    has_metrics = any(
        v is not None
        for v in (roe, roic, gross_margin, net_margin, rev_growth, prof_growth)
    )
    has_grades = any(
        lvl in ("strong", "ok", "weak")
        for lvl in (prof_level, growth_level, comp_level)
    )

    if not has_metrics and not has_grades and not has_major_news:
        if overall in ("strong", "ok"):
            return _make_flag(
                "business", "LOW",
                [f"fundamental analysis overall={overall}"],
                "operating fundamentals appear stable from aggregate fundamental grade",
                "ROE, margins, revenue growth and competitive moat",
            )
        if overall == "weak":
            return _make_flag(
                "business", "MEDIUM",
                ["fundamental analysis overall=weak"],
                "operating momentum or profitability may be pressured",
                "ROE, margins and revenue/profit growth",
            )
        return _make_flag(
            "business", "INSUFFICIENT_DATA",
            ["no profitability, growth or competitive metrics available"],
            "business durability and earnings quality cannot be verified",
            "revenue growth, profit growth, margins and ROE",
        )

    ev = []
    if roe is not None:
        ev.append(f"ROE {roe:.1f}%")
    if net_margin is not None:
        ev.append(f"net margin {net_margin:.1f}%")
    if gross_margin is not None:
        ev.append(f"gross margin {gross_margin:.1f}%")
    if rev_growth is not None:
        ev.append(f"revenue growth {rev_growth:+.1f}%")
    if prof_growth is not None:
        ev.append(f"profit growth {prof_growth:+.1f}%")
    if prof_level and prof_level != "insufficient":
        ev.append(f"profitability={prof_level}")
    if growth_level and growth_level != "insufficient":
        ev.append(f"growth={growth_level}")
    if comp_level and comp_level != "insufficient":
        ev.append(f"competitive_position={comp_level}")
    if has_major_news:
        ev.append("major operational/headline risk flagged in recent news")
    elif news_sentiment == "negative":
        ev.append("negative recent news sentiment")

    is_critical = (
        (rev_growth is not None and rev_growth <= -25.0
         and ((net_margin is not None and net_margin < 0)
              or (prof_growth is not None and prof_growth <= -50.0)))
        or (net_margin is not None and net_margin <= -15.0
            and roe is not None and roe <= -15.0)
        or (has_major_news and (
            prof_level == "weak" or growth_level == "weak"
            or (net_margin is not None and net_margin < 0)
        ))
    )
    if is_critical:
        return _make_flag(
            "business", "CRITICAL", ev,
            "severe operating contraction or loss-making business deterioration",
            "quarterly revenue, gross/net margins and major company events",
        )

    is_high = (
        (net_margin is not None and net_margin < 0)
        or (roe is not None and roe < 0)
        or (rev_growth is not None and rev_growth <= -15.0)
        or (prof_growth is not None and prof_growth <= -30.0)
        or (prof_level == "weak" and growth_level == "weak")
        or has_major_news
    )
    if is_high:
        return _make_flag(
            "business", "HIGH", ev,
            "earnings contraction or negative profitability undermines long-term thesis",
            "revenue/profit growth, margins and ROE trajectory",
        )

    is_medium = (
        (rev_growth is not None and rev_growth < 0)
        or (prof_growth is not None and prof_growth < 0)
        or (roe is not None and roe < 8.0)
        or (net_margin is not None and net_margin < 5.0)
        or prof_level == "weak"
        or growth_level == "weak"
        or comp_level == "weak"
        or news_sentiment == "negative"
    )
    if is_medium:
        return _make_flag(
            "business", "MEDIUM", ev,
            "modest profitability or slowing growth increases execution sensitivity",
            "revenue/profit growth, margins and competitive position",
        )

    return _make_flag(
        "business", "LOW", ev,
        "healthy profitability and positive operating growth",
        "margins, ROE and quarterly revenue/profit growth",
    )


def _assess_valuation(valuation, realtime=None, market=None, code=None) -> dict:
    va, v_env = _extract_valuation_bundle(valuation)

    # Fallback: if caller passed raw realtime multiples without calling valuation.py yet
    if va is None and isinstance(realtime, dict) and any(
        _safe_num(realtime.get(k)) is not None
        for k in ("pe_ttm", "pe_ratio", "pb_ratio", "ps_ratio", "pcf_ratio", "ev_ebitda")
    ):
        try:
            from valuation import fetch_valuation, analyze_valuation
            env = fetch_valuation(market or "us", code or "STOCK", realtime=realtime)
            va = analyze_valuation(env)
            v_env = env
        except Exception:
            va = None

    if not va:
        return _make_flag(
            "valuation", "INSUFFICIENT_DATA",
            ["no valuation classification or multiples available"],
            "entry price reasonableness and multiple-compression risk cannot be verified",
            "PE/PB/PS/EV-EBITDA vs historical and peer bands",
        )

    cls = va.get("classification") or "INSUFFICIENT_DATA"
    abnormals = va.get("abnormal_metrics") or {}
    comp = va.get("comparability") or {}
    mos = _safe_num(va.get("margin_of_safety_pct"))
    evidence_list = list(va.get("evidence") or [])

    if cls == "INSUFFICIENT_DATA" and not abnormals:
        return _make_flag(
            "valuation", "INSUFFICIENT_DATA",
            ["valuation classification is INSUFFICIENT_DATA"],
            "entry price reasonableness cannot be verified",
            "PE/PB/PS/EV-EBITDA and margin of safety",
        )

    ev = [f"valuation classification={cls}"]
    if evidence_list:
        ev.extend(evidence_list[:2])
    if abnormals:
        ev.append("abnormal multiples: " + ", ".join(f"{k}={v}" for k, v in abnormals.items()))
    if comp.get("currency_mismatch"):
        ev.append("currency mismatch in valuation comparability")
    if comp.get("period_mismatch"):
        ev.append("period_type mismatch (TTM vs annual)")
    if mos is not None:
        ev.append(f"margin of safety {mos:+.1f}%")

    if cls == "EXTREME" or len(abnormals) >= 2 or "pb" in abnormals:
        return _make_flag(
            "valuation", "CRITICAL", ev,
            "extreme valuation multiples or impaired book/cash-flow floor create severe downside",
            "PE/PB/EV-EBITDA vs historical and peer bands",
        )

    if cls == "EXPENSIVE" or "pe" in abnormals or (mos is not None and mos <= -35.0):
        return _make_flag(
            "valuation", "HIGH", ev,
            "limited margin of safety; vulnerable to multiple compression or earnings misses",
            "PE/PB/EV-EBITDA and margin of safety",
        )

    if (
        cls == "SLIGHTLY_EXPENSIVE"
        or bool(abnormals)
        or comp.get("currency_mismatch")
        or comp.get("period_mismatch")
        or (mos is not None and mos < -10.0)
    ):
        return _make_flag(
            "valuation", "MEDIUM", ev,
            "valuation is above mid-band or has comparability caveats; relies on growth delivery",
            "multiples vs growth (PEG) and peer median",
        )

    return _make_flag(
        "valuation", "LOW", ev,
        "valuation multiples are reasonable or discounted relative to fair-value anchors",
        "PE/PB percentile and margin of safety",
    )


def _assess_technical(indicators, score=None, combo=None) -> dict:
    ind = indicators if isinstance(indicators, dict) else {}
    ctx = ind.get("context") or {}
    ma = ind.get("ma") or {}
    rsi = ind.get("rsi") or {}
    bias = ind.get("bias") or {}
    risk = ind.get("risk") or {}

    phase = ctx.get("phase")
    chg_20d = _safe_num(ctx.get("chg_20d_pct"))
    alignment = ma.get("alignment")
    rsi_max = _max_rsi(rsi)
    bias_ma5 = _safe_num(bias.get("bias_ma5"))
    rr_ratio = _safe_num(risk.get("rr_ratio"))
    score_total = _safe_num((score or {}).get("total"))
    combo_blocked = bool((combo or {}).get("gate_blocked")) if isinstance(combo, dict) else False

    has_phase = bool(phase and phase != "insufficient_data")
    has_align = bool(alignment and alignment != "insufficient_data")
    if not has_phase and not has_align and rsi_max is None and bias_ma5 is None:
        return _make_flag(
            "technical", "INSUFFICIENT_DATA",
            ["no valid technical trend, RSI or bias indicators available"],
            "technical timing and trend-reversal risk cannot be assessed",
            "phase, MA alignment, RSI and MA5 bias",
        )

    ev = []
    if phase:
        ev.append(f"phase={phase}")
    if alignment:
        ev.append(f"MA alignment={alignment}")
    if rsi_max is not None:
        ev.append(f"max RSI={rsi_max:.1f}")
    if bias_ma5 is not None:
        ev.append(f"MA5 bias={bias_ma5:+.2f}%")
    if rr_ratio is not None:
        ev.append(f"R:R={rr_ratio:.2f}")
    if score_total is not None:
        ev.append(f"score={score_total:.1f}/100")
    if combo_blocked:
        ev.append("combo gate blocked")

    is_critical = (
        phase == "downtrend_decline"
        and alignment == "strong_bearish"
        and (
            (chg_20d is not None and chg_20d <= -15.0)
            or (score_total is not None and score_total < 25.0)
            or (rr_ratio is not None and rr_ratio < 0.8)
        )
    )
    if is_critical:
        return _make_flag(
            "technical", "CRITICAL", ev,
            "severe bearish breakdown with negative momentum and poor risk/reward",
            "close vs MA60, 20-day change and R:R ratio",
        )

    is_high = (
        phase == "downtrend_decline"
        or alignment in ("bearish", "strong_bearish")
        or (rsi_max is not None and rsi_max > 80.0)
        or (bias_ma5 is not None and abs(bias_ma5) > 8.0)
        or (rr_ratio is not None and rr_ratio < 1.0)
    )
    if is_high:
        return _make_flag(
            "technical", "HIGH", ev,
            "pullback entries face downtrend continuation, extreme overextension, or weak R:R",
            "close vs MA60, RSI, MA5 bias and R:R ratio",
        )

    is_medium = (
        (bias_ma5 is not None and bias_ma5 > 5.0)
        or (rr_ratio is not None and rr_ratio < 1.5)
        or (rsi_max is not None and rsi_max > 70.0)
        or combo_blocked
        or (phase == "range_swing" and alignment not in ("bullish", "strong_bullish"))
        or (score_total is not None and score_total < 45.0)
    )
    if is_medium:
        return _make_flag(
            "technical", "MEDIUM", ev,
            "technical setup is extended, range-bound, or blocked by combo/R:R gates",
            "combo gate state, R:R ratio and MA5 bias",
        )

    return _make_flag(
        "technical", "LOW", ev,
        "constructive trend setup with acceptable R:R and no extreme overextension",
        "phase, ATR%, R:R ratio and MA alignment",
    )


def _assess_market(indicators, data_quality=None) -> dict:
    ind = indicators if isinstance(indicators, dict) else {}
    risk = ind.get("risk") or {}
    rs = ind.get("relative_strength") or {}
    events = ind.get("events") or {}
    dq = data_quality if isinstance(data_quality, dict) else {}

    atr_pct = _safe_num(risk.get("atr_pct"))
    ann_vol = _safe_num(risk.get("ann_vol_pct"))
    rs_60d = _safe_num(rs.get("rs_60d"))
    upcoming_unlocks = events.get("upcoming_unlocks") or []
    unlock_pct = _safe_num(events.get("unlock_pct_30d"))
    dq_level = dq.get("level")

    if (
        atr_pct is None and ann_vol is None and rs_60d is None
        and unlock_pct is None and not upcoming_unlocks and not dq_level
    ):
        return _make_flag(
            "market", "INSUFFICIENT_DATA",
            ["no volatility, relative-strength or unlock supply metrics available"],
            "market beta, volatility and supply-overhang risks cannot be verified",
            "ATR%, annualized volatility, 60d relative strength and unlock calendar",
        )

    ev = []
    if atr_pct is not None:
        ev.append(f"ATR is {atr_pct}% of price")
    if ann_vol is not None:
        ev.append(f"annualized vol {ann_vol}%")
    if rs_60d is not None:
        ev.append(f"60d relative strength {rs_60d:+.2f}% vs benchmark")
    if upcoming_unlocks or unlock_pct is not None:
        ev.append(
            f"{len(upcoming_unlocks)} float unlock event(s) within 60d"
            + (f", max {unlock_pct}% within 30d" if unlock_pct is not None else "")
        )
    if dq_level in ("low", "insufficient"):
        caveats = "; ".join(dq.get("caveats") or [])
        ev.append(f"data quality={dq_level}" + (f" ({caveats})" if caveats else ""))

    is_critical = (
        (ann_vol is not None and ann_vol >= 65.0)
        or (atr_pct is not None and atr_pct >= 7.0)
        or (unlock_pct is not None and unlock_pct >= 15.0)
    )
    if is_critical:
        return _make_flag(
            "market", "CRITICAL", ev,
            "extreme price volatility or massive upcoming float supply shock",
            "ATR%, annualized volatility and unlock calendar",
        )

    is_high = (
        (ann_vol is not None and ann_vol >= 45.0)
        or (atr_pct is not None and atr_pct >= 5.0)
        or (unlock_pct is not None and unlock_pct >= 5.0)
        or (rs_60d is not None and rs_60d <= -15.0)
        or dq_level == "insufficient"
    )
    if is_high:
        return _make_flag(
            "market", "HIGH", ev,
            "high market volatility, major float-unlock overhang, or severe benchmark lag",
            "ATR%, 60d relative strength and unlock calendar",
        )

    is_medium = (
        (atr_pct is not None and atr_pct >= 4.0)
        or (ann_vol is not None and ann_vol >= 35.0)
        or (rs_60d is not None and rs_60d < -5.0)
        or bool(upcoming_unlocks)
        or dq_level == "low"
    )
    if is_medium:
        return _make_flag(
            "market", "MEDIUM", ev,
            "elevated volatility, benchmark underperformance, or supply overhang widens error bars",
            "ATR%, annualized volatility and 60d relative strength",
        )

    return _make_flag(
        "market", "LOW", ev,
        "contained volatility and no acute benchmark lag or unlock overhang",
        "ATR%, annualized volatility and 60d relative strength",
    )


def _assess_liquidity(indicators, realtime=None, market_rules_obj=None) -> dict:
    ind = indicators if isinstance(indicators, dict) else {}
    trad = ind.get("tradability") or {}
    vol = ind.get("volume") or {}
    risk = ind.get("risk") or {}
    rt = realtime if isinstance(realtime, dict) else {}
    rules = market_rules_obj if isinstance(market_rules_obj, dict) else {}

    limit_status = trad.get("limit_status")
    limit_th = _safe_num(trad.get("limit_threshold_pct"))
    is_st = trad.get("is_st")
    if is_st is None and limit_th == 5.0:
        is_st = True
    vol_ratio = _safe_num(vol.get("vol_ratio"))
    turnover = _safe_num(rt.get("turnover_rate"))
    atr_pct = _safe_num(risk.get("atr_pct"))
    t_plus_1 = bool(rules.get("t_plus_1"))

    if limit_status in (None, "unknown") and vol_ratio is None and turnover is None:
        return _make_flag(
            "liquidity", "INSUFFICIENT_DATA",
            ["no limit status, volume ratio or turnover rate available"],
            "execution fill and exit slippage risk cannot be verified",
            "limit status, volume ratio and turnover rate",
        )

    ev = []
    if limit_status and limit_status != "unknown":
        msg = f"limit status={limit_status}"
        if limit_th is not None:
            msg += f" (±{limit_th:.0f}%)"
        ev.append(msg)
    if vol_ratio is not None:
        ev.append(f"volume ratio {vol_ratio:.2f}")
    if turnover is not None:
        ev.append(f"turnover rate {turnover:.2f}%")
    if t_plus_1:
        ev.append("T+1 settlement restricts same-day exit")

    is_critical = (
        limit_status == "limit_down"
        or (bool(is_st) and limit_status == "near_limit_down")
    )
    if is_critical:
        return _make_flag(
            "liquidity", "CRITICAL", ev,
            "sealed or ST near-limit-down condition prevents timely stop-loss execution",
            "daily change vs limit threshold and order-book liquidity",
        )

    is_high = (
        limit_status in ("limit_up", "near_limit_down")
        or (turnover is not None and turnover < 0.15)
        or (vol_ratio is not None and vol_ratio < 0.25)
    )
    if is_high:
        return _make_flag(
            "liquidity", "HIGH", ev,
            "limit-up buy block, near-limit-down exit risk, or severely thin trading liquidity",
            "limit status, turnover rate and volume ratio",
        )

    is_medium = (
        limit_status == "near_limit_up"
        or (vol_ratio is not None and vol_ratio < 0.5)
        or (turnover is not None and turnover < 0.5)
        or bool(is_st)
        or (t_plus_1 and (atr_pct or 0.0) >= 4.0)
    )
    if is_medium:
        return _make_flag(
            "liquidity", "MEDIUM", ev,
            "thin volume, T+1 lock-in with high intraday swings, or ST limit constraints",
            "volume ratio, turnover rate and limit threshold",
        )

    return _make_flag(
        "liquidity", "LOW", ev,
        "normal trading liquidity with no active limit-band execution block",
        "volume ratio, turnover rate and limit status",
    )


def _assess_policy(market, market_rules_obj=None, indicators=None,
                   news_summary=None, policy_context=None) -> dict:
    ind = indicators if isinstance(indicators, dict) else {}
    trad = ind.get("tradability") or {}
    rules = market_rules_obj if isinstance(market_rules_obj, dict) else {}
    ns = news_summary if isinstance(news_summary, dict) else {}
    pc = policy_context if isinstance(policy_context, dict) else {}

    if (not market or market == "unknown") and not rules and not pc:
        return _make_flag(
            "policy", "INSUFFICIENT_DATA",
            ["market rules and regulatory context unavailable"],
            "exchange-regime and regulatory-policy exposure cannot be assessed",
            "ST status, regulatory news events and sector policy notices",
        )

    limit_th = _safe_num(trad.get("limit_threshold_pct"))
    is_st = bool(trad.get("is_st")) or (market == "cn_a" and limit_th == 5.0)
    event_types = ns.get("event_types") or []
    has_policy_news = "regulatory" in event_types
    has_major_news = bool(ns.get("has_major_risk"))
    delisting_risk = bool(pc.get("delisting_risk"))
    reg_investigation = bool(pc.get("regulatory_investigation"))
    sector_policy_risk = bool(pc.get("sector_policy_risk"))
    override_sev = str(pc.get("severity") or "").upper()

    ev = []
    if market and market != "unknown":
        exch = rules.get("exchange") or market
        ev.append(f"market regime={exch}")
    if is_st:
        ev.append("ST risk-warning designation (±5% limit)")
    if delisting_risk:
        ev.append("delisting risk warning")
    if reg_investigation:
        ev.append("active regulatory investigation")
    if sector_policy_risk:
        ev.append(pc.get("detail") or "sector regulatory/policy sensitivity flagged")
    if has_policy_news:
        ev.append("regulatory/litigation event detected in recent news")
    if limit_th is not None and limit_th >= 20.0 and market == "cn_a":
        ev.append(f"expanded board limit regime (±{limit_th:.0f}%)")

    if (
        delisting_risk
        or override_sev == "CRITICAL"
        or (is_st and (reg_investigation or has_policy_news))
    ):
        return _make_flag(
            "policy", "CRITICAL", ev,
            "delisting or severe regulatory enforcement risk threatens equity value",
            "exchange risk notices, regulatory filings and trading suspension announcements",
        )

    if (
        is_st
        or reg_investigation
        or override_sev == "HIGH"
        or (has_policy_news and has_major_news)
    ):
        return _make_flag(
            "policy", "HIGH", ev,
            "heightened regulatory scrutiny or ST status constrains institutional participation",
            "regulatory announcements, ST status and compliance filings",
        )

    if (
        override_sev == "MEDIUM"
        or sector_policy_risk
        or has_policy_news
        or (market == "cn_a" and limit_th is not None and limit_th >= 20.0)
    ):
        return _make_flag(
            "policy", "MEDIUM", ev,
            "policy sensitivity or wider board volatility rules require monitoring",
            "industry policy updates and regulatory news events",
        )

    return _make_flag(
        "policy", "LOW", ev,
        "standard exchange regulatory regime with no active enforcement or ST flags",
        "exchange notices and regulatory news events",
    )


def _assess_currency(market, currency=None, market_rules_obj=None,
                     valuation=None, fundamentals=None, portfolio=None) -> dict:
    rules = market_rules_obj if isinstance(market_rules_obj, dict) else {}
    va, v_env = _extract_valuation_bundle(valuation)
    _, _, f_env = _extract_fundamentals(fundamentals)
    pf = portfolio if isinstance(portfolio, dict) else {}

    quote_curr = _norm_currency(
        currency or rules.get("currency") or v_env.get("currency") or _MARKET_CURRENCY.get(market)
    )
    if not quote_curr:
        return _make_flag(
            "currency", "INSUFFICIENT_DATA",
            ["quote currency unknown"],
            "FX translation and cross-currency comparability risk cannot be assessed",
            "FX rate vs base currency and reporting currency alignment",
        )

    comp = (va or {}).get("comparability") or {}
    fin_curr = _norm_currency(
        comp.get("financial_currency")
        or v_env.get("financial_currency")
        or f_env.get("currency")
    )
    curr_mismatch = bool(
        comp.get("currency_mismatch")
        or (quote_curr and fin_curr and quote_curr != fin_curr)
    )
    base_curr = _norm_currency(pf.get("base_currency")) or "CNY"
    has_explicit_base = bool(pf.get("base_currency"))
    non_base_weight = _norm_weight(pf.get("non_base_currency_weight"))
    fx_unhedged_pct = _safe_num(pf.get("fx_unhedged_pct"))
    fx_vol_pct = _safe_num(pf.get("fx_volatility_pct"))

    ev = [f"prices and valuation are stated in {quote_curr}"]
    if fin_curr and fin_curr != quote_curr:
        ev.append(f"financial statements report in {fin_curr} (cross-currency)")
    elif fin_curr:
        ev.append(f"reporting currency aligned ({fin_curr})")
    if has_explicit_base and quote_curr != base_curr:
        ev.append(f"portfolio base currency is {base_curr}")

    is_critical = (
        bool(pf.get("fx_risk_critical"))
        or ((fx_unhedged_pct or 0.0) >= 80.0 and (fx_vol_pct or 0.0) >= 15.0)
        or (
            curr_mismatch
            and quote_curr != base_curr
            and fin_curr is not None and fin_curr != base_curr
            and (fx_unhedged_pct or 0.0) >= 60.0
        )
    )
    if is_critical:
        return _make_flag(
            "currency", "CRITICAL", ev,
            "unhedged multi-currency mismatch under high FX volatility can dominate equity returns",
            "FX rate vs portfolio base currency and hedged ratio",
        )

    is_high = (
        (curr_mismatch and has_explicit_base and quote_curr != base_curr)
        or (non_base_weight is not None and non_base_weight >= 0.50 and quote_curr != base_curr)
    )
    if is_high:
        return _make_flag(
            "currency", "HIGH", ev,
            "large unhedged foreign-currency exposure plus quote/financial currency mismatch",
            "FX rate vs your base currency and non-base portfolio weight",
        )

    is_medium = curr_mismatch or (has_explicit_base and quote_curr != base_curr)
    if is_medium:
        return _make_flag(
            "currency", "MEDIUM", ev,
            "cross-currency translation affects base-currency return and valuation ratios",
            "FX rate vs your base currency",
        )

    impact = (
        "base-currency return differs from local return"
        if quote_curr != base_curr
        else "no cross-currency translation mismatch detected"
    )
    return _make_flag(
        "currency", "LOW", ev, impact,
        "FX rate vs your base currency",
    )


def _assess_portfolio_concentration(code, market, portfolio=None) -> dict:
    if not isinstance(portfolio, dict) or not portfolio:
        return _make_flag(
            "portfolio_concentration", "INSUFFICIENT_DATA",
            ["no user portfolio holdings or concentration inputs provided"],
            "single-stock, industry and high-risk portfolio concentration cannot be assessed",
            "single-stock weight, industry weight and high-risk exposure",
        )

    # N-07 integration: accept pre-computed user_portfolio_analysis / user_portfolio_fit
    # payloads or raw holdings with shares/price.
    schema_type = portfolio.get("schema_type")
    if schema_type == "user_portfolio_analysis":
        lims = portfolio.get("limits") or {}
        norm_tkr = str(code or "").strip().upper()
        if norm_tkr.endswith(".HK") and norm_tkr[:-3].isdigit():
            norm_tkr = norm_tkr[:-3].zfill(5)
        elif norm_tkr.startswith("HK") and norm_tkr[2:].isdigit():
            norm_tkr = norm_tkr[2:].zfill(5)
        sse = portfolio.get("single_stock_exposure") or {}
        stock_w = _norm_weight(sse.get(norm_tkr, sse.get(str(code or "").strip().upper(), 0.0)))
        matched = next((p for p in (portfolio.get("positions") or []) if p.get("ticker") == norm_tkr), None)
        ind_name = (matched or {}).get("industry")
        ind_w = _norm_weight((portfolio.get("industry_exposure") or {}).get(ind_name)) if ind_name else None
        hr_w = _norm_weight((portfolio.get("high_risk_exposure") or {}).get("total_weight"))
        max_stock = _norm_weight(lims.get("max_single_stock_weight")) or 0.15
        max_ind = _norm_weight(lims.get("max_industry_weight")) or 0.30
        max_hr = _norm_weight(lims.get("max_high_risk_weight")) or 0.20
    elif schema_type == "user_portfolio_fit":
        eb = portfolio.get("exposures_before") or {}
        stock_w = _norm_weight(eb.get("single_stock_weight"))
        ind_w = _norm_weight(eb.get("industry_weight"))
        hr_w = _norm_weight(eb.get("high_risk_weight"))
        max_stock = _norm_weight(portfolio.get("max_single_stock_weight")) or 0.15
        max_ind = _norm_weight(portfolio.get("max_industry_weight")) or 0.30
        max_hr = _norm_weight(portfolio.get("max_high_risk_weight")) or 0.20
    else:
        max_stock = _norm_weight(portfolio.get("max_single_stock_weight")) or 0.15
        max_ind = _norm_weight(portfolio.get("max_industry_weight")) or 0.30
        max_hr = _norm_weight(portfolio.get("max_high_risk_weight")) or 0.20

        stock_w = _norm_weight(
            portfolio.get("single_stock_weight")
            if portfolio.get("single_stock_weight") is not None
            else portfolio.get("current_weight")
        )
        proposed_w = _norm_weight(portfolio.get("proposed_weight"))
        if proposed_w is not None:
            stock_w = (stock_w or 0.0) + proposed_w

        ind_w = _norm_weight(portfolio.get("industry_weight"))
        hr_w = _norm_weight(portfolio.get("high_risk_weight"))

        holdings = portfolio.get("holdings")
        target_code = str(code or "").strip().upper()
        if target_code.endswith(".HK") and target_code[:-3].isdigit():
            target_code = target_code[:-3].zfill(5)
        elif target_code.startswith("HK") and target_code[2:].isdigit():
            target_code = target_code[2:].zfill(5)
        target_industry = portfolio.get("target_industry") or portfolio.get("industry")

        if isinstance(holdings, list) and holdings:
            has_shares_pricing = any(
                isinstance(h, dict) and (h.get("shares") is not None or h.get("quantity") is not None)
                and h.get("weight") is None and h.get("value") is None
                for h in holdings
            )
            if has_shares_pricing:
                try:
                    from portfolio_analysis import analyze_user_portfolio
                    pa = analyze_user_portfolio(portfolio)
                    return _assess_portfolio_concentration(code, market, pa)
                except Exception:
                    pass

            total_val = sum((_safe_num(h.get("value")) or 0.0) for h in holdings if isinstance(h, dict))
            calc_stock = 0.0
            calc_ind = 0.0
            calc_hr = 0.0
            for h in holdings:
                if not isinstance(h, dict):
                    continue
                w = _norm_weight(h.get("weight"))
                if w is None and total_val > 0:
                    v = _safe_num(h.get("value"))
                    w = (v / total_val) if v is not None else 0.0
                w = w or 0.0
                tkr = str(h.get("ticker") or h.get("code") or "").strip().upper()
                if tkr.endswith(".HK") and tkr[:-3].isdigit():
                    tkr = tkr[:-3].zfill(5)
                elif tkr.startswith("HK") and tkr[2:].isdigit():
                    tkr = tkr[2:].zfill(5)
                if target_code and tkr == target_code:
                    calc_stock += w
                    if not target_industry:
                        target_industry = h.get("industry") or h.get("sector")
                h_ind = h.get("industry") or h.get("sector")
                if target_industry and h_ind and str(h_ind).lower() == str(target_industry).lower():
                    calc_ind += w
                if h.get("high_risk") or str(h.get("risk_level") or "").upper() in ("HIGH", "CRITICAL"):
                    calc_hr += w
            if stock_w is None:
                stock_w = calc_stock + (proposed_w or 0.0)
            if ind_w is None and target_industry:
                ind_w = calc_ind
            if hr_w is None:
                hr_w = calc_hr
        elif isinstance(holdings, dict) and holdings:
            total_val = sum((_safe_num(h.get("value")) or 0.0) for h in holdings.values() if isinstance(h, dict))
            calc_stock = 0.0
            for tkr, h in holdings.items():
                if not isinstance(h, dict):
                    continue
                w = _norm_weight(h.get("weight"))
                if w is None and total_val > 0:
                    v = _safe_num(h.get("value"))
                    w = (v / total_val) if v is not None else 0.0
                if target_code and str(tkr).strip().upper() == target_code:
                    calc_stock += (w or 0.0)
            if stock_w is None:
                stock_w = calc_stock + (proposed_w or 0.0)

    if stock_w is None and ind_w is None and hr_w is None:
        return _make_flag(
            "portfolio_concentration", "INSUFFICIENT_DATA",
            ["portfolio object has no computable stock/industry/high-risk weights"],
            "concentration risk cannot be computed from empty holdings",
            "single-stock weight, industry weight and high-risk exposure",
        )

    ev = []
    if stock_w is not None:
        ev.append(f"single-stock weight {stock_w * 100:.1f}% (limit {max_stock * 100:.1f}%)")
    if ind_w is not None:
        ev.append(f"industry weight {ind_w * 100:.1f}% (limit {max_ind * 100:.1f}%)")
    if hr_w is not None:
        ev.append(f"high-risk weight {hr_w * 100:.1f}% (limit {max_hr * 100:.1f}%)")

    is_critical = (
        (stock_w is not None and stock_w > max(0.25, max_stock * 1.5))
        or (ind_w is not None and ind_w > max(0.45, max_ind * 1.5))
        or (hr_w is not None and hr_w > max(0.35, max_hr * 1.5))
    )
    if is_critical:
        return _make_flag(
            "portfolio_concentration", "CRITICAL", ev,
            "severe concentration breach exposes portfolio to single-name or sector drawdown",
            "single-stock weight, sector weight and high-risk bucket",
        )

    is_high = (
        (stock_w is not None and stock_w > max_stock + 1e-9)
        or (ind_w is not None and ind_w > max_ind + 1e-9)
        or (hr_w is not None and hr_w > max_hr + 1e-9)
    )
    if is_high:
        return _make_flag(
            "portfolio_concentration", "HIGH", ev,
            "position or sector weight exceeds target concentration ceiling",
            "single-stock weight and industry exposure",
        )

    is_medium = (
        (stock_w is not None and stock_w >= max_stock * 0.8)
        or (ind_w is not None and ind_w >= max_ind * 0.8)
        or (hr_w is not None and hr_w >= max_hr * 0.8)
    )
    if is_medium:
        return _make_flag(
            "portfolio_concentration", "MEDIUM", ev,
            "approaching portfolio concentration ceiling; leave buffer for volatility",
            "single-stock weight and industry exposure",
        )

    return _make_flag(
        "portfolio_concentration", "LOW", ev,
        "within single-stock, sector and high-risk portfolio limits",
        "single-stock weight and industry exposure",
    )


# ------------------------------------------------------------------
# Top-level Risk Analysis Workflow (N-06)
# ------------------------------------------------------------------

def analyze_risk(
    market: str = None,
    code: str = None,
    indicators: dict = None,
    score: dict = None,
    combo: dict = None,
    data_quality: dict = None,
    market_rules_obj: dict = None,
    fundamentals: dict = None,
    valuation: dict = None,
    realtime: dict = None,
    news_summary: dict = None,
    portfolio: dict = None,
    policy_context: dict = None,
    currency: str = None,
    horizon: str = None,
) -> dict:
    """Evaluate all 9 N-06 risk categories deterministically without guessing.

    Returns a structured risk report separating analytical risk classification
    from `RiskMonitor`'s paper-trading execution controls.
    """
    categories = {
        "financial": _assess_financial(fundamentals),
        "business": _assess_business(fundamentals, news_summary=news_summary),
        "valuation": _assess_valuation(valuation, realtime=realtime, market=market, code=code),
        "technical": _assess_technical(indicators, score=score, combo=combo),
        "market": _assess_market(indicators, data_quality=data_quality),
        "liquidity": _assess_liquidity(indicators, realtime=realtime, market_rules_obj=market_rules_obj),
        "policy": _assess_policy(market, market_rules_obj=market_rules_obj, indicators=indicators,
                                 news_summary=news_summary, policy_context=policy_context),
        "currency": _assess_currency(market, currency=currency, market_rules_obj=market_rules_obj,
                                     valuation=valuation, fundamentals=fundamentals, portfolio=portfolio),
        "portfolio_concentration": _assess_portfolio_concentration(code, market, portfolio=portfolio),
    }

    flags = [categories[cat] for cat in RISK_CATEGORIES]
    insufficient_categories = [
        cat for cat in RISK_CATEGORIES
        if categories[cat]["severity"] == "INSUFFICIENT_DATA"
    ]
    data_warnings = [
        f"{cat}: {categories[cat]['evidence']}"
        for cat in insufficient_categories
    ]

    assessed_ranks = [
        _SEVERITY_RANK[categories[cat]["severity"]]
        for cat in RISK_CATEGORIES
        if categories[cat]["severity"] in _SEVERITY_RANK
    ]
    if not assessed_ranks:
        max_severity = "INSUFFICIENT_DATA"
    else:
        max_severity = _RANK_TO_SEVERITY[max(assessed_ranks)]

    # Weighted 0..100 risk score over graded core categories.
    w_sum = 0.0
    s_sum = 0.0
    for cat, wt in RISK_REVIEW_WEIGHTS.items():
        sev = categories[cat]["severity"]
        if sev in _SEVERITY_SCORE:
            w_sum += wt
            s_sum += wt * _SEVERITY_SCORE[sev]
    weighted_score = round(s_sum / w_sum, 2) if w_sum > 0 else None

    long_term = bool(horizon) and "long" in str(horizon).lower()
    if max_severity in ("CRITICAL", "INSUFFICIENT_DATA") or (
        long_term
        and categories["financial"]["severity"] == "INSUFFICIENT_DATA"
        and categories["business"]["severity"] == "INSUFFICIENT_DATA"
    ):
        confidence_impact = "major"
    elif max_severity == "HIGH" or (
        long_term
        and any(categories[c]["severity"] == "INSUFFICIENT_DATA"
                for c in ("financial", "business", "valuation"))
    ):
        confidence_impact = "moderate"
    elif max_severity == "MEDIUM":
        confidence_impact = "minor"
    else:
        confidence_impact = "none"

    active_flags = [
        f for f in flags
        if f["severity"] in ("MEDIUM", "HIGH", "CRITICAL")
        or (f["category"] == "currency" and market not in (None, "cn_a", "unknown") and f["severity"] != "INSUFFICIENT_DATA")
    ]
    if not active_flags:
        tech_flag = categories["technical"]
        if tech_flag["severity"] != "INSUFFICIENT_DATA":
            active_flags = [tech_flag]
        else:
            assessed = [f for f in flags if f["severity"] != "INSUFFICIENT_DATA"]
            active_flags = [assessed[0]] if assessed else [tech_flag]

    # Gate summary when elevated risks fire.
    critical_cats = [c for c in RISK_CATEGORIES if categories[c]["severity"] == "CRITICAL"]
    high_blocking = [
        c for c in ("financial", "business", "policy", "portfolio_concentration", "liquidity")
        if categories[c]["severity"] == "HIGH"
    ]
    decision_gate = None
    if critical_cats:
        c = critical_cats[0]
        decision_gate = f"risk: {c}=CRITICAL ({categories[c]['evidence']}) — blocks entry"
    elif high_blocking:
        c = high_blocking[0]
        decision_gate = f"risk: {c}=HIGH ({categories[c]['evidence']}) — blocks BUY_CANDIDATE"

    return {
        "categories": categories,
        "flags": flags,
        "active_flags": active_flags,
        "overall_risk_level": max_severity,
        "max_severity": max_severity,
        "weighted_score": weighted_score,
        "insufficient_categories": insufficient_categories,
        "data_warnings": data_warnings,
        "confidence_impact": confidence_impact,
        "decision_gate": decision_gate,
    }


def to_decision_key_risks(risk_report: dict, valuation: dict = None) -> list[dict]:
    """Convert `analyze_risk()` output into `decision['key_risks']` items.

    Preserves lowercase `severity` (`low`/`medium`/`high`/`critical`) expected by
    existing decision contracts alongside uppercase `severity_level` and `status`.
    """
    if not isinstance(risk_report, dict):
        return []
    active = list(risk_report.get("active_flags") or [])
    cats = risk_report.get("categories") or {}
    if valuation is not None and isinstance(cats.get("valuation"), dict):
        vflag = cats["valuation"]
        if vflag.get("severity") == "INSUFFICIENT_DATA" and not any(
            f.get("category") == "valuation" for f in active
        ):
            active.append(vflag)
    out = []
    for f in active:
        sev = f.get("severity", "LOW")
        sev_lower = "medium" if sev == "INSUFFICIENT_DATA" else sev.lower()
        out.append({
            "category": f["category"],
            "category_label": f.get("category_label", RISK_CATEGORY_LABELS.get(f["category"], f["category"])),
            "severity": sev_lower,
            "severity_level": sev,
            "status": f.get("status", "assessed"),
            "evidence": f["evidence"],
            "impact": f["impact"],
            "monitoring_indicator": f["monitoring_indicator"],
        })
    return out


def summary_text(risk_report: dict) -> str:
    """One-line summary for logs and decision cards."""
    if not isinstance(risk_report, dict):
        return "risk unavailable (INSUFFICIENT_DATA)"
    lvl = risk_report.get("overall_risk_level", "INSUFFICIENT_DATA")
    impact = risk_report.get("confidence_impact", "major")
    insuff = len(risk_report.get("insufficient_categories") or [])
    elevated = [
        f"{f['category']}={f['severity']}"
        for f in (risk_report.get("flags") or [])
        if f.get("severity") in ("HIGH", "CRITICAL")
    ]
    bits = [f"overall={lvl}", f"confidence_impact={impact}"]
    if elevated:
        bits.append("elevated=[" + ", ".join(elevated) + "]")
    if insuff:
        bits.append(f"insufficient_categories={insuff}")
    return "; ".join(bits)
