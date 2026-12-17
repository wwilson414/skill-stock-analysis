"""N-07 user portfolio & exposure analysis (HANDOFF §17.3).

Strict schema & naming isolation:
- `references/store.py` (`portfolio` table) and `references/paper_trader.py`
  store daily *paper-trading* account snapshots.
- This module (`portfolio_analysis.py`) analyzes *user holdings* under explicit
  schemas (`schema_type="user_portfolio_analysis"` and `"user_portfolio_fit"`),
  computing exposures, concentration limits, FX translation, unrealized P&L,
  dividend yield contribution, portfolio risk metrics, rebalancing actions,
  and single-stock marginal portfolio fit.

Rules:
- Weight basis and FX conversion rules are always explicit (`weight_basis`,
  `fx_basis`).
- Missing `industry`, `cost_price`, `current_price`, or cross-currency FX rates
  are NEVER silently invented; each gap produces an explicit warning in
  `missing_warnings`.
"""
from __future__ import annotations

import math

PORTFOLIO_SCHEMA_TYPE = "user_portfolio_analysis"
PORTFOLIO_FIT_SCHEMA_TYPE = "user_portfolio_fit"
PORTFOLIO_ACTIONS = ("ADD", "HOLD", "REDUCE", "DO_NOT_ADD")

RISK_TOLERANCE_LIMITS = {
    "low": {
        "max_single_stock_weight": 0.08,
        "max_industry_weight": 0.20,
        "max_high_risk_weight": 0.15,
        "min_cash_weight": 0.10,
    },
    "medium": {
        "max_single_stock_weight": 0.10,
        "max_industry_weight": 0.25,
        "max_high_risk_weight": 0.20,
        "min_cash_weight": 0.05,
    },
    "high": {
        "max_single_stock_weight": 0.15,
        "max_industry_weight": 0.30,
        "max_high_risk_weight": 0.20,
        "min_cash_weight": 0.02,
    },
}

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


def _norm_currency(c) -> str | None:
    if not c:
        return None
    s = str(c).strip().upper()
    if s in ("RMB", "CNH"):
        return "CNY"
    return s or None


def _norm_weight(val) -> float | None:
    """Normalize weight whether supplied as fraction (0.12) or percent (12.0)."""
    f = _safe_num(val)
    if f is None or f < 0:
        return None
    if f > 1.0:
        return f / 100.0
    return f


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
    _, mkt = _normalize_ticker(ticker)
    return mkt


def _normalize_ticker(raw_ticker: str) -> tuple[str, str]:
    """Return (canonical_id, market) matching stock_data_fetcher.classify_stock."""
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


def resolve_fx_rate(from_curr: str | None, to_curr: str | None,
                    fx_rates: dict = None) -> tuple[float | None, str | None]:
    """Resolve multiplier converting *from_curr* -> *to_curr*, never inventing rates."""
    fc = _norm_currency(from_curr)
    tc = _norm_currency(to_curr)
    if not fc or not tc:
        return None, "missing currency code"
    if fc == tc:
        return 1.0, "identity"
    if not isinstance(fx_rates, dict) or not fx_rates:
        return None, f"no FX rate provided for {fc}->{tc}"

    norm_map = {str(k).strip().upper(): _safe_num(v) for k, v in fx_rates.items()}
    for key in (f"{fc}->{tc}", f"{fc}/{tc}", f"{fc}_{tc}", f"{fc}{tc}", fc):
        val = norm_map.get(key)
        if val is not None and val > 0:
            return float(val), f"fx_rates[{key}]"

    for inv_key in (f"{tc}->{fc}", f"{tc}/{fc}", f"{tc}_{fc}", f"{tc}{fc}"):
        val = norm_map.get(inv_key)
        if val is not None and val > 0:
            return 1.0 / float(val), f"inverse(fx_rates[{inv_key}])"

    return None, f"no FX rate provided for {fc}->{tc}"


def resolve_limits(user_portfolio: dict) -> dict:
    """Resolve effective concentration and cash thresholds from risk_tolerance + overrides."""
    pf = user_portfolio if isinstance(user_portfolio, dict) else {}
    tol = str(pf.get("risk_tolerance") or "medium").strip().lower()
    if tol not in RISK_TOLERANCE_LIMITS:
        tol = "medium"
    base = dict(RISK_TOLERANCE_LIMITS[tol])

    for key in ("max_single_stock_weight", "max_industry_weight",
                "max_high_risk_weight", "min_cash_weight"):
        if pf.get(key) is not None:
            w = _norm_weight(pf.get(key))
            if w is not None:
                base[key] = w
    base["risk_tolerance"] = tol
    return base


def _lookup_quote(quotes: dict | None, raw_ticker: str, norm_ticker: str) -> dict:
    if not isinstance(quotes, dict) or not quotes:
        return {}
    for key in (raw_ticker, norm_ticker, f"HK{norm_ticker}",
                f"{norm_ticker}.HK", raw_ticker.upper() if raw_ticker else ""):
        if key and isinstance(quotes.get(key), dict):
            return quotes[key]
    return {}


def _extract_holdings_list(user_portfolio: dict) -> list[dict]:
    raw = (user_portfolio or {}).get("holdings")
    if isinstance(raw, list):
        return [dict(h) for h in raw if isinstance(h, dict)]
    if isinstance(raw, dict):
        out = []
        for k, v in raw.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("ticker", k)
                out.append(item)
        return out
    return []


def _grade_concentration_level(breaches: list, near_warnings: list,
                               limits: dict) -> str:
    if any(
        (b["type"] == "single_stock" and b["weight"] > max(0.25, limits["max_single_stock_weight"] * 1.5))
        or (b["type"] == "industry" and b["weight"] > max(0.45, limits["max_industry_weight"] * 1.5))
        or (b["type"] == "high_risk" and b["weight"] > max(0.35, limits["max_high_risk_weight"] * 1.5))
        for b in breaches
    ):
        return "CRITICAL"
    if breaches:
        return "HIGH"
    if near_warnings:
        return "MEDIUM"
    return "LOW"


def analyze_user_portfolio(user_portfolio: dict, quotes: dict = None,
                           fx_rates: dict = None) -> dict:
    """Analyze user holdings, exposures, P&L, income, risk and concentration (N-07)."""
    pf = user_portfolio if isinstance(user_portfolio, dict) else {}
    base_currency = _norm_currency(pf.get("base_currency")) or "CNY"
    limits = resolve_limits(pf)
    merged_fx = dict(pf.get("fx_rates") or {})
    if isinstance(fx_rates, dict):
        merged_fx.update(fx_rates)

    holdings_raw = _extract_holdings_list(pf)
    missing_warnings: list[str] = []
    positions: list[dict] = []

    for idx, h in enumerate(holdings_raw):
        raw_tkr = str(h.get("ticker") or h.get("code") or h.get("symbol") or f"HOLDING_{idx + 1}").strip()
        norm_tkr, inferred_mkt = _normalize_ticker(raw_tkr)
        display_tkr = norm_tkr or raw_tkr.upper()
        market = _norm_market(h.get("market"), raw_tkr)
        if market == "unknown":
            market = inferred_mkt

        q = _lookup_quote(quotes, raw_tkr, norm_tkr)
        curr = _norm_currency(
            h.get("currency") or q.get("currency") or _MARKET_CURRENCY.get(market)
        ) or base_currency

        industry = h.get("industry") or h.get("sector") or q.get("industry")
        pos_warnings: list[str] = []
        if not industry:
            industry = "unclassified"
            msg = f"{display_tkr}: missing industry/sector — grouped as 'unclassified'"
            pos_warnings.append(msg)
            missing_warnings.append(msg)

        shares = _safe_num(h.get("shares") if h.get("shares") is not None else h.get("quantity"))
        cost_price = _safe_num(h.get("cost_price"))
        if cost_price is None:
            msg = f"{display_tkr}: missing cost_price — unrealized P&L unavailable for this position"
            pos_warnings.append(msg)
            missing_warnings.append(msg)

        curr_price = _safe_num(
            h.get("current_price")
            if h.get("current_price") is not None
            else (h.get("price") if h.get("price") is not None else q.get("price"))
        )
        if curr_price is None and shares is not None:
            msg = (f"{display_tkr}: missing current_price — falling back to "
                   f"{'cost_price' if cost_price is not None else 'declared weight'}")
            pos_warnings.append(msg)
            missing_warnings.append(msg)
            if cost_price is not None:
                curr_price = cost_price

        local_value = _safe_num(h.get("market_value") if h.get("market_value") is not None else h.get("value"))
        if local_value is None and shares is not None and curr_price is not None:
            local_value = shares * curr_price

        fx_rate, fx_src = resolve_fx_rate(curr, base_currency, merged_fx)
        if fx_rate is None:
            msg = f"{display_tkr}: missing FX rate {curr}->{base_currency} ({fx_src})"
            pos_warnings.append(msg)
            missing_warnings.append(msg)

        base_value = (local_value * fx_rate) if (local_value is not None and fx_rate is not None) else None
        declared_w = _norm_weight(h.get("weight"))

        pnl_local = None
        pnl_base = None
        pnl_pct = None
        cost_base = None
        if cost_price is not None and cost_price > 0 and curr_price is not None:
            pnl_pct = round((curr_price - cost_price) / cost_price * 100.0, 2)
            if shares is not None:
                pnl_local = (curr_price - cost_price) * shares
                cost_local = cost_price * shares
                if fx_rate is not None:
                    pnl_base = pnl_local * fx_rate
                    cost_base = cost_local * fx_rate
            elif base_value is not None:
                cost_base = base_value / (curr_price / cost_price)
                pnl_base = base_value - cost_base

        div_yield = _safe_num(
            h.get("dividend_yield_pct")
            if h.get("dividend_yield_pct") is not None
            else q.get("dividend_yield_pct")
        )
        ann_vol = _safe_num(
            h.get("ann_vol_pct")
            if h.get("ann_vol_pct") is not None
            else q.get("ann_vol_pct")
        )
        max_dd = _safe_num(
            h.get("max_drawdown_pct")
            if h.get("max_drawdown_pct") is not None
            else q.get("max_drawdown_pct")
        )
        risk_level = str(h.get("risk_level") or q.get("risk_level") or "").upper() or None
        is_high_risk = bool(
            h.get("high_risk")
            or risk_level in ("HIGH", "CRITICAL")
        )

        positions.append({
            "ticker": display_tkr,
            "raw_ticker": raw_tkr,
            "market": market,
            "currency": curr,
            "industry": str(industry),
            "shares": shares,
            "cost_price": cost_price,
            "current_price": curr_price,
            "local_value": round(local_value, 2) if local_value is not None else None,
            "fx_rate_to_base": round(fx_rate, 6) if fx_rate is not None else None,
            "fx_source": fx_src,
            "base_value": round(base_value, 2) if base_value is not None else None,
            "declared_weight": declared_w,
            "weight": None,  # filled below once weight_basis is decided
            "unrealized_pnl_local": round(pnl_local, 2) if pnl_local is not None else None,
            "unrealized_pnl_base": round(pnl_base, 2) if pnl_base is not None else None,
            "cost_base": round(cost_base, 2) if cost_base is not None else None,
            "unrealized_pnl_pct": pnl_pct,
            "dividend_yield_pct": div_yield,
            "dividend_contribution_pct": None,
            "ann_vol_pct": ann_vol,
            "max_drawdown_pct": max_dd,
            "risk_level": risk_level,
            "high_risk": is_high_risk,
            "warnings": pos_warnings,
        })

    # Cash handling
    cash_raw = _safe_num(pf.get("cash"))
    cash_curr = _norm_currency(pf.get("cash_currency")) or base_currency
    cash_fx, cash_fx_src = resolve_fx_rate(cash_curr, base_currency, merged_fx)
    if cash_raw is not None and cash_fx is None:
        missing_warnings.append(f"cash: missing FX rate {cash_curr}->{base_currency} ({cash_fx_src})")
    cash_base = (cash_raw * cash_fx) if (cash_raw is not None and cash_fx is not None) else 0.0

    # Determine explicit weight_basis
    all_base_valued = bool(positions) and all(p["base_value"] is not None for p in positions)
    total_portfolio_value = None
    cash_weight = None
    if all_base_valued:
        weight_basis = "base_currency_market_value"
        holdings_sum = sum(p["base_value"] for p in positions)
        total_portfolio_value = round(holdings_sum + cash_base, 2)
        if total_portfolio_value > 0:
            for p in positions:
                p["weight"] = round(p["base_value"] / total_portfolio_value, 6)
            cash_weight = round(cash_base / total_portfolio_value, 6)
        else:
            for p in positions:
                p["weight"] = 0.0
            cash_weight = 0.0
    else:
        weight_basis = "declared_weights"
        for p in positions:
            if p["declared_weight"] is not None:
                p["weight"] = round(p["declared_weight"], 6)
            else:
                p["weight"] = 0.0
                if positions:
                    missing_warnings.append(
                        f"{p['ticker']}: missing both base-currency market value and declared weight — treated as 0.0"
                    )
        invested_sum = sum(p["weight"] for p in positions)
        explicit_cw = _norm_weight(pf.get("cash_weight"))
        if explicit_cw is not None:
            cash_weight = round(explicit_cw, 6)
        else:
            cash_weight = round(max(0.0, 1.0 - invested_sum), 6)
        if cash_raw is not None and cash_fx is not None:
            total_portfolio_value = round(cash_base + sum(p["base_value"] or 0.0 for p in positions), 2)

    invested_weight = round(sum(p["weight"] or 0.0 for p in positions), 6)

    # Exposure aggregations
    single_stock_exposure: dict[str, float] = {}
    industry_exposure: dict[str, float] = {}
    market_exposure: dict[str, float] = {}
    currency_exposure: dict[str, float] = {}
    high_risk_tickers: list[str] = []
    high_risk_weight = 0.0

    for p in positions:
        w = p["weight"] or 0.0
        single_stock_exposure[p["ticker"]] = round(
            single_stock_exposure.get(p["ticker"], 0.0) + w, 4
        )
        industry_exposure[p["industry"]] = round(
            industry_exposure.get(p["industry"], 0.0) + w, 4
        )
        market_exposure[p["market"]] = round(
            market_exposure.get(p["market"], 0.0) + w, 4
        )
        currency_exposure[p["currency"]] = round(
            currency_exposure.get(p["currency"], 0.0) + w, 4
        )
        if p["high_risk"]:
            high_risk_weight += w
            if p["ticker"] not in high_risk_tickers:
                high_risk_tickers.append(p["ticker"])

    if cash_weight and cash_weight > 0:
        currency_exposure[cash_curr] = round(
            currency_exposure.get(cash_curr, 0.0) + cash_weight, 4
        )
    high_risk_weight = round(high_risk_weight, 4)

    # Unrealized P&L summary (without guessing missing cost basis)
    pnl_positions = [p for p in positions if p["unrealized_pnl_base"] is not None]
    missing_cost_tickers = [p["ticker"] for p in positions if p["cost_price"] is None]
    total_pnl_base = round(sum(p["unrealized_pnl_base"] for p in pnl_positions), 2) if pnl_positions else None
    cost_bases = [p["cost_base"] for p in pnl_positions if p["cost_base"] is not None]
    total_cost_base = round(sum(cost_bases), 2) if cost_bases else None
    total_return_pct = (
        round(total_pnl_base / total_cost_base * 100.0, 2)
        if (total_pnl_base is not None and total_cost_base and total_cost_base > 0)
        else None
    )
    if total_return_pct is None and pnl_positions:
        # Weight-averaged return across positions with cost & current price
        w_ret = [(p["weight"], p["unrealized_pnl_pct"]) for p in positions
                 if p["weight"] and p["unrealized_pnl_pct"] is not None]
        w_tot = sum(w for w, _ in w_ret)
        if w_tot > 0:
            total_return_pct = round(sum(w * r for w, r in w_ret) / w_tot, 2)

    # Dividend yield contribution
    div_by_ticker = {}
    div_total = 0.0
    has_div = False
    for p in positions:
        dy = p["dividend_yield_pct"]
        if dy is not None and p["weight"] is not None:
            contrib = round(p["weight"] * dy, 4)
            p["dividend_contribution_pct"] = contrib
            div_by_ticker[p["ticker"]] = contrib
            div_total += contrib
            has_div = True

    # Volatility & drawdown estimates (weighted over holdings that supply metrics)
    vol_pairs = [(p["weight"], p["ann_vol_pct"]) for p in positions if p["ann_vol_pct"] is not None and (p["weight"] or 0) > 0]
    dd_pairs = [(p["weight"], p["max_drawdown_pct"]) for p in positions if p["max_drawdown_pct"] is not None and (p["weight"] or 0) > 0]
    est_vol = round(sum(w * v for w, v in vol_pairs), 2) if vol_pairs else None
    est_dd = round(sum(w * d for w, d in dd_pairs), 2) if dd_pairs else None
    missing_vol = [p["ticker"] for p in positions if p["ann_vol_pct"] is None]
    missing_dd = [p["ticker"] for p in positions if p["max_drawdown_pct"] is None]

    # Concentration checks & rebalancing suggestions
    breaches: list[dict] = []
    near_warnings: list[str] = []
    rebalancing: list[dict] = []

    max_stock = limits["max_single_stock_weight"]
    max_ind = limits["max_industry_weight"]
    max_hr = limits["max_high_risk_weight"]
    min_cash = limits["min_cash_weight"]

    for tkr, w in single_stock_exposure.items():
        if w > max_stock + 1e-9:
            breaches.append({
                "type": "single_stock",
                "subject": tkr,
                "weight": w,
                "limit": max_stock,
                "detail": f"{tkr} weight {w:.1%} exceeds single-stock limit {max_stock:.1%}",
            })
            rebalancing.append({
                "subject": tkr,
                "action": "REDUCE",
                "current_weight": w,
                "target_max_weight": max_stock,
                "delta_weight": round(max_stock - w, 4),
                "reason": f"single-stock weight {w:.1%} > ceiling {max_stock:.1%}",
            })
        elif w >= max_stock * 0.8:
            near_warnings.append(
                f"single-stock {tkr} at {w:.1%} is >=80% of ceiling {max_stock:.1%}"
            )

    for ind, w in industry_exposure.items():
        if w > max_ind + 1e-9:
            breaches.append({
                "type": "industry",
                "subject": ind,
                "weight": w,
                "limit": max_ind,
                "detail": f"industry '{ind}' weight {w:.1%} exceeds limit {max_ind:.1%}",
            })
            rebalancing.append({
                "subject": f"industry:{ind}",
                "action": "REDUCE",
                "current_weight": w,
                "target_max_weight": max_ind,
                "delta_weight": round(max_ind - w, 4),
                "reason": f"industry '{ind}' exposure {w:.1%} > ceiling {max_ind:.1%}",
            })
        elif w >= max_ind * 0.8:
            near_warnings.append(
                f"industry '{ind}' at {w:.1%} is >=80% of ceiling {max_ind:.1%}"
            )

    if high_risk_weight > max_hr + 1e-9:
        breaches.append({
            "type": "high_risk",
            "subject": "high_risk_bucket",
            "weight": high_risk_weight,
            "limit": max_hr,
            "detail": f"high-risk total weight {high_risk_weight:.1%} exceeds limit {max_hr:.1%}",
        })
        rebalancing.append({
            "subject": "high_risk_bucket",
            "action": "REDUCE",
            "current_weight": high_risk_weight,
            "target_max_weight": max_hr,
            "delta_weight": round(max_hr - high_risk_weight, 4),
            "reason": f"high-risk exposure {high_risk_weight:.1%} > ceiling {max_hr:.1%}",
        })
    elif high_risk_weight >= max_hr * 0.8:
        near_warnings.append(
            f"high-risk exposure at {high_risk_weight:.1%} is >=80% of ceiling {max_hr:.1%}"
        )

    if cash_weight is not None and cash_weight < min_cash - 1e-9:
        breaches.append({
            "type": "cash_buffer",
            "subject": "cash",
            "weight": round(cash_weight, 4),
            "limit": min_cash,
            "detail": f"cash weight {cash_weight:.1%} below minimum buffer {min_cash:.1%}",
        })
        rebalancing.append({
            "subject": "cash",
            "action": "RAISE_CASH",
            "current_weight": round(cash_weight, 4),
            "target_max_weight": min_cash,
            "delta_weight": round(min_cash - cash_weight, 4),
            "reason": f"cash buffer {cash_weight:.1%} < minimum {min_cash:.1%}",
        })

    conc_level = _grade_concentration_level(breaches, near_warnings, limits)

    fx_notes = (
        f"converted to {base_currency} using explicit fx_rates"
        if any(p["currency"] != base_currency for p in positions)
        else f"all holdings in base currency {base_currency}"
    )

    return {
        "schema_type": PORTFOLIO_SCHEMA_TYPE,
        "base_currency": base_currency,
        "risk_tolerance": limits["risk_tolerance"],
        "weight_basis": weight_basis,
        "fx_basis": fx_notes,
        "total_portfolio_value": total_portfolio_value,
        "cash_value": round(cash_base, 2) if cash_raw is not None else None,
        "cash_weight": round(cash_weight, 4) if cash_weight is not None else None,
        "invested_weight": round(invested_weight, 4),
        "positions": positions,
        "single_stock_exposure": single_stock_exposure,
        "industry_exposure": industry_exposure,
        "market_exposure": market_exposure,
        "currency_exposure": currency_exposure,
        "high_risk_exposure": {
            "total_weight": high_risk_weight,
            "tickers": high_risk_tickers,
            "limit": max_hr,
            "breached": high_risk_weight > max_hr + 1e-9,
        },
        "unrealized_pnl": {
            "total_pnl_base": total_pnl_base,
            "total_cost_base": total_cost_base,
            "total_return_pct": total_return_pct,
            "positions_with_cost": len(pnl_positions),
            "positions_missing_cost": missing_cost_tickers,
        },
        "dividend_summary": {
            "portfolio_dividend_yield_pct": round(div_total, 4) if has_div else None,
            "by_ticker": div_by_ticker,
        },
        "risk_metrics": {
            "estimated_annual_vol_pct": est_vol,
            "weighted_max_drawdown_pct": est_dd,
            "missing_vol_tickers": missing_vol,
            "missing_dd_tickers": missing_dd,
        },
        "limits": limits,
        "concentration_risk": {
            "level": conc_level,
            "breaches": breaches,
            "warnings": near_warnings,
        },
        "rebalancing_suggestions": rebalancing,
        "missing_warnings": missing_warnings,
    }


def assess_portfolio_fit(stock_result: dict, user_portfolio: dict,
                         fx_rates: dict = None,
                         proposed_weight: float = None) -> dict:
    """Assess single-stock portfolio fit, marginal risk and ADD/HOLD/REDUCE/DO_NOT_ADD (N-07)."""
    sr = stock_result if isinstance(stock_result, dict) else {}
    raw_code = str(sr.get("code") or sr.get("ticker") or "").strip()
    norm_code, inferred_mkt = _normalize_ticker(raw_code)
    tkr_key = norm_code or raw_code.upper()
    market = sr.get("market") or inferred_mkt
    currency = _norm_currency(sr.get("currency") or _MARKET_CURRENCY.get(market))

    # Build quote map for the target stock so live price / dividend / vol feed in
    rt = sr.get("realtime") or {}
    ind = sr.get("indicators") or {}
    risk_ind = ind.get("risk") or {}
    val_metrics = (((sr.get("valuation") or {}).get("data") or {}).get("metrics") or {})
    quotes = {}
    if tkr_key:
        quotes[tkr_key] = {
            "price": rt.get("price"),
            "currency": currency,
            "industry": sr.get("industry") or rt.get("industry"),
            "dividend_yield_pct": val_metrics.get("dividend_yield_pct"),
            "ann_vol_pct": risk_ind.get("ann_vol_pct"),
        }

    # Reuse already-analyzed portfolio if passed, otherwise compute it fresh.
    if isinstance(user_portfolio, dict) and user_portfolio.get("schema_type") == PORTFOLIO_SCHEMA_TYPE:
        pa = user_portfolio
    else:
        pa = analyze_user_portfolio(user_portfolio, quotes=quotes, fx_rates=fx_rates)

    limits = pa["limits"]
    max_stock = limits["max_single_stock_weight"]
    max_ind = limits["max_industry_weight"]
    max_hr = limits["max_high_risk_weight"]
    min_cash = limits["min_cash_weight"]

    current_weight = round(pa["single_stock_exposure"].get(tkr_key, 0.0), 4)
    matched_pos = next((p for p in pa["positions"] if p["ticker"] == tkr_key), None)

    industry = sr.get("industry") or (matched_pos["industry"] if matched_pos else None)
    fit_warnings = list(pa.get("missing_warnings") or [])
    if not industry:
        industry = "unclassified"
        fit_warnings.append(f"{tkr_key or raw_code}: missing industry/sector — grouped as 'unclassified'")

    curr_ind_w = round(pa["industry_exposure"].get(industry, 0.0), 4)
    curr_mkt_w = round(pa["market_exposure"].get(market, 0.0), 4)
    curr_curr_w = round(pa["currency_exposure"].get(currency, 0.0), 4) if currency else 0.0
    curr_hr_w = round(pa["high_risk_exposure"]["total_weight"], 4)
    curr_cash_w = pa["cash_weight"] if pa.get("cash_weight") is not None else 0.0

    dec = sr.get("decision") or {}
    dec_state = dec.get("state")
    ra_obj = sr.get("risk_analysis") or dec.get("risk_analysis") or {}
    ra_level = str(ra_obj.get("overall_risk_level") or "").upper()

    is_high_risk = bool(
        ra_level in ("HIGH", "CRITICAL")
        or dec_state in ("AVOID", "STRONG_AVOID", "SELL_OR_EXIT")
        or (matched_pos and matched_pos.get("high_risk"))
    )

    # Compute suggested_max_position respecting decision cap + industry + high-risk headroom
    dec_cap = _norm_weight(
        (dec.get("position_size_suggestion") or {}).get("suggested_max_weight")
    )
    cap_candidates = [max_stock]
    if dec_cap is not None:
        cap_candidates.append(dec_cap)

    other_ind_w = max(0.0, curr_ind_w - current_weight)
    ind_headroom = max(0.0, max_ind - other_ind_w)
    cap_candidates.append(ind_headroom)

    if is_high_risk:
        other_hr_w = max(0.0, curr_hr_w - (current_weight if (matched_pos and matched_pos.get("high_risk")) else 0.0))
        hr_headroom = max(0.0, max_hr - other_hr_w)
        cap_candidates.append(hr_headroom)

    if dec_state in ("AVOID", "STRONG_AVOID", "SELL_OR_EXIT"):
        suggested_max_position = 0.0
    else:
        suggested_max_position = round(max(0.0, min(cap_candidates)), 4)

    # Marginal risk analysis for adding delta_w
    if proposed_weight is not None:
        delta_w = _norm_weight(proposed_weight) or 0.0
    elif suggested_max_position > current_weight + 1e-4:
        delta_w = round(min(0.05, suggested_max_position - current_weight), 4)
    else:
        delta_w = 0.05

    post_stock_w = round(current_weight + delta_w, 4)
    post_ind_w = round(curr_ind_w + delta_w, 4)
    post_mkt_w = round(curr_mkt_w + delta_w, 4)
    post_curr_w = round(curr_curr_w + delta_w, 4)
    already_hr = bool(matched_pos and matched_pos.get("high_risk"))
    post_hr_w = round(
        curr_hr_w + (delta_w if is_high_risk else 0.0) + (current_weight if (is_high_risk and not already_hr) else 0.0),
        4,
    )
    post_cash_w = round(max(0.0, curr_cash_w - delta_w), 4)

    new_breaches = []
    if post_stock_w > max_stock + 1e-9:
        new_breaches.append(
            f"single-stock weight {post_stock_w:.1%} would exceed limit {max_stock:.1%}"
        )
    if post_ind_w > max_ind + 1e-9:
        new_breaches.append(
            f"industry '{industry}' weight {post_ind_w:.1%} would exceed limit {max_ind:.1%}"
        )
    if is_high_risk and post_hr_w > max_hr + 1e-9:
        new_breaches.append(
            f"high-risk weight {post_hr_w:.1%} would exceed limit {max_hr:.1%}"
        )
    if post_cash_w < min_cash - 1e-9:
        new_breaches.append(
            f"cash buffer {post_cash_w:.1%} would fall below minimum {min_cash:.1%}"
        )

    increases_risk = bool(new_breaches) or (
        post_stock_w >= max_stock * 0.8 and current_weight < max_stock * 0.8
    )

    stock_ann_vol = _safe_num(risk_ind.get("ann_vol_pct"))
    est_vol_impact = None
    if stock_ann_vol is not None and pa["risk_metrics"]["estimated_annual_vol_pct"] is not None:
        est_vol_impact = round(delta_w * stock_ann_vol, 2)

    # Explainable recommendation
    rationale = []
    stock_breached_now = current_weight > max_stock + 1e-9
    ind_breached_now = curr_ind_w > max_ind + 1e-9 and current_weight > 0
    hr_breached_now = is_high_risk and curr_hr_w > max_hr + 1e-9 and current_weight > 0

    if current_weight > 0 and (
        current_weight > suggested_max_position + 1e-9
        or stock_breached_now
        or ind_breached_now
        or hr_breached_now
        or dec_state in ("REDUCE", "SELL_OR_EXIT", "AVOID", "STRONG_AVOID")
    ):
        action = "REDUCE"
        if current_weight > suggested_max_position + 1e-9:
            rationale.append(
                f"current weight {current_weight:.1%} exceeds suggested max position {suggested_max_position:.1%}"
            )
        if dec_state in ("REDUCE", "SELL_OR_EXIT", "AVOID", "STRONG_AVOID"):
            rationale.append(f"stock decision state is {dec_state}")
        if stock_breached_now or ind_breached_now or hr_breached_now:
            rationale.append("existing portfolio concentration ceiling is breached")
    elif dec_state in ("AVOID", "STRONG_AVOID", "SELL_OR_EXIT") and current_weight == 0:
        action = "DO_NOT_ADD"
        rationale.append(f"stock decision state is {dec_state}; fresh entry not justified")
    elif current_weight > 0 and (
        current_weight >= suggested_max_position - 1e-9
        or bool(new_breaches)
        or dec_state in ("HOLD", "WATCHLIST", "RECHECK_REQUIRED")
    ):
        action = "HOLD"
        if current_weight >= suggested_max_position - 1e-9:
            rationale.append(
                f"position {current_weight:.1%} is already at suggested cap {suggested_max_position:.1%}"
            )
        if new_breaches:
            rationale.append("adding more would breach: " + "; ".join(new_breaches))
        if dec_state in ("HOLD", "WATCHLIST", "RECHECK_REQUIRED"):
            rationale.append(f"decision state is {dec_state}; maintain without adding")
    elif bool(new_breaches) or suggested_max_position <= current_weight + 1e-9 or dec_state in ("WATCHLIST", "RECHECK_REQUIRED"):
        action = "DO_NOT_ADD"
        if new_breaches:
            rationale.append("adding position would breach: " + "; ".join(new_breaches))
        if suggested_max_position <= current_weight + 1e-9:
            rationale.append(f"no remaining headroom (cap {suggested_max_position:.1%})")
        if dec_state in ("WATCHLIST", "RECHECK_REQUIRED"):
            rationale.append(f"decision state is {dec_state}; wait before allocating capital")
    else:
        action = "ADD"
        rationale.append(
            f"headroom available ({current_weight:.1%} -> cap {suggested_max_position:.1%}) "
            f"without breaching concentration or cash limits"
        )
        if dec_state:
            rationale.append(f"decision state is {dec_state}")

    return {
        "schema_type": PORTFOLIO_FIT_SCHEMA_TYPE,
        "ticker": tkr_key,
        "market": market,
        "currency": currency,
        "base_currency": pa["base_currency"],
        "industry": industry,
        "current_weight": current_weight,
        "suggested_max_position": suggested_max_position,
        "is_high_risk_stock": is_high_risk,
        "exposures_before": {
            "single_stock_weight": current_weight,
            "industry_weight": curr_ind_w,
            "market_weight": curr_mkt_w,
            "currency_weight": curr_curr_w,
            "high_risk_weight": curr_hr_w,
            "cash_weight": curr_cash_w,
        },
        "concentration_risk": pa["concentration_risk"]["level"],
        "marginal_analysis": {
            "proposed_add_weight": delta_w,
            "post_trade_stock_weight": post_stock_w,
            "post_trade_industry_weight": post_ind_w,
            "post_trade_market_weight": post_mkt_w,
            "post_trade_currency_weight": post_curr_w,
            "post_trade_high_risk_weight": post_hr_w,
            "post_trade_cash_weight": post_cash_w,
            "new_breaches": new_breaches,
            "increases_concentration_risk": increases_risk,
            "estimated_vol_impact_pct": est_vol_impact,
        },
        "recommendation": {
            "action": action,
            "rationale": rationale,
        },
        "missing_warnings": fit_warnings,
    }


def summary_text(analysis: dict) -> str:
    """One-line summary for logs and reports."""
    if not isinstance(analysis, dict):
        return "no user portfolio provided"
    if analysis.get("schema_type") == PORTFOLIO_FIT_SCHEMA_TYPE:
        rec = (analysis.get("recommendation") or {}).get("action", "HOLD")
        return (
            f"fit {analysis.get('ticker')}: action={rec}, "
            f"current={analysis.get('current_weight', 0.0):.1%}, "
            f"max={analysis.get('suggested_max_position', 0.0):.1%}, "
            f"concentration={analysis.get('concentration_risk')}"
        )
    n = len(analysis.get("positions") or [])
    conc = (analysis.get("concentration_risk") or {}).get("level", "LOW")
    return (
        f"portfolio ({n} holdings, base={analysis.get('base_currency')}, "
        f"basis={analysis.get('weight_basis')}): "
        f"concentration={conc}, cash={analysis.get('cash_weight', 0.0):.1%}"
    )
