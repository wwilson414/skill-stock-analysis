#!/usr/bin/env python3
"""N-09 structured Markdown report generator (HANDOFF §17.3).

Generates deterministic, evidence-traceable Markdown reports directly from
unified JSON outputs (`analyze_stock()`, `main()` run envelopes, and
`analyze_user_portfolio()` outputs) without relying on hidden LLM reasoning.

Supports:
- Single-stock reports (all 16 required sections from `docs/requirement.md`)
- Multi-stock summary dashboards (decision counts, top candidates, highest-risk
  names, data-quality/fallback warnings, and `errors[]`)
- Portfolio reports (all 10 required sections from `docs/requirement.md`)
- English (`en`) and Chinese (`zh`) rendering while preserving original
  currencies (`CNY`, `HKD`, `USD`) and the verbatim required disclaimer.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REQUIRED_DISCLAIMER = (
    "This analysis is for personal research and decision support only. It is "
    "not financial advice, does not guarantee returns, and should not be "
    "treated as a direct instruction to buy or sell. The user remains "
    "responsible for all investment decisions."
)

SINGLE_STOCK_SECTIONS = (
    "1. Basic Info",
    "2. Decision State",
    "3. Time Horizon",
    "4. Confidence",
    "5. Price / Valuation Snapshot",
    "6. Technical Summary",
    "7. Fundamental Summary",
    "8. News Summary",
    "9. Supporting Evidence",
    "10. Opposing Evidence",
    "11. Risk Flags",
    "12. Stop-loss / Target or Valuation Range",
    "13. Portfolio Fit",
    "14. Re-evaluation Triggers",
    "15. Data Sources and as_of",
    "16. Disclaimer",
)

PORTFOLIO_REPORT_SECTIONS = (
    "1. Portfolio Summary",
    "2. Position Weights",
    "3. Market Exposure",
    "4. Currency Exposure",
    "5. Industry Exposure",
    "6. Risk Concentration",
    "7. Performance Summary",
    "8. Rebalancing Suggestions",
    "9. Key Risks",
    "10. Disclaimer",
)

_ZH_SINGLE_TITLES = {
    "1. Basic Info": "基本信息",
    "2. Decision State": "决策状态",
    "3. Time Horizon": "投资期限",
    "4. Confidence": "置信度",
    "5. Price / Valuation Snapshot": "价格与估值快照",
    "6. Technical Summary": "技术面摘要",
    "7. Fundamental Summary": "基本面摘要",
    "8. News Summary": "新闻摘要",
    "9. Supporting Evidence": "支持依据",
    "10. Opposing Evidence": "反对依据",
    "11. Risk Flags": "风险标记",
    "12. Stop-loss / Target or Valuation Range": "止损 / 目标或估值区间",
    "13. Portfolio Fit": "组合适配度",
    "14. Re-evaluation Triggers": "复评触发条件",
    "15. Data Sources and as_of": "数据源与截止日期",
    "16. Disclaimer": "免责声明",
}

_ZH_PORTFOLIO_TITLES = {
    "1. Portfolio Summary": "组合概览",
    "2. Position Weights": "持仓权重",
    "3. Market Exposure": "市场暴露",
    "4. Currency Exposure": "币种暴露",
    "5. Industry Exposure": "行业暴露",
    "6. Risk Concentration": "风险集中度",
    "7. Performance Summary": "收益与风险表现",
    "8. Rebalancing Suggestions": "再平衡建议",
    "9. Key Risks": "关键风险",
    "10. Disclaimer": "免责声明",
}

_MARKET_CURRENCY = {"cn_a": "CNY", "cn_hk": "HKD", "us": "USD"}


def _is_zh(lang: str) -> bool:
    return str(lang or "en").strip().lower().startswith("zh")


def _sec_heading(en_title: str, zh_map: dict, lang: str, level: str = "###") -> str:
    if _is_zh(lang) and en_title in zh_map:
        return f"{level} {en_title} / {zh_map[en_title]}"
    return f"{level} {en_title}"


def _fmt_num(val, suffix: str = "", digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        f = float(val)
        return f"{f:.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return str(val)


def _fmt_pct(val, signed: bool = False, digits: int = 2) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        f = float(val)
        return f"{f:+.{digits}f}%" if signed else f"{f:.{digits}f}%"
    except (TypeError, ValueError):
        return str(val)


def _fmt_weight(val) -> str:
    if val is None or isinstance(val, bool):
        return "N/A"
    try:
        return f"{float(val) * 100.0:.2f}%"
    except (TypeError, ValueError):
        return str(val)


def _currency_of(stock_result: dict) -> str:
    c = stock_result.get("currency") or (stock_result.get("market_rules") or {}).get("currency")
    if c:
        return str(c).upper()
    return _MARKET_CURRENCY.get(stock_result.get("market"), "")


def render_single_stock_report(stock_result: dict, lang: str = "en",
                               include_disclaimer: bool = True) -> str:
    """Render a deterministic 16-section Markdown report from an analyze_stock() dict."""
    sr = stock_result if isinstance(stock_result, dict) else {}
    zh = _is_zh(lang)
    code = sr.get("code") or "UNKNOWN"
    name = sr.get("name") or code
    market = sr.get("market") or "unknown"
    curr = _currency_of(sr)
    dec = sr.get("decision") or {}
    rt = sr.get("realtime") or {}
    ind = sr.get("indicators") or {}
    ma = ind.get("ma") or {}
    macd = ind.get("macd") or {}
    rsi = ind.get("rsi") or {}
    vol = ind.get("volume") or {}
    bias = ind.get("bias") or {}
    ctx = ind.get("context") or {}
    risk_ind = ind.get("risk") or {}
    rs = ind.get("relative_strength") or {}
    trad = ind.get("tradability") or {}
    events = sr.get("events") or {}
    score = sr.get("trend_score") or {}
    combo = sr.get("combo")
    dq = sr.get("data_quality") or {}
    mrules = sr.get("market_rules") or dec.get("market_rules") or {}

    val_wrap = sr.get("valuation") or {}
    val_data = val_wrap.get("data") or {}
    val_ana = val_wrap.get("analysis") or {}
    fund_wrap = sr.get("fundamentals") or {}
    fund_data = fund_wrap.get("data") or {}
    fund_ana = fund_wrap.get("analysis") or {}
    ra = sr.get("risk_analysis") or dec.get("risk_analysis") or {}
    pf_fit = sr.get("portfolio_fit")
    thesis_rev = sr.get("thesis_review")

    lines = [f"## {name} ({code})"]

    # 1. Basic Info
    lines.append(_sec_heading("1. Basic Info", _ZH_SINGLE_TITLES, lang))
    t_plus_1 = mrules.get("t_plus_1")
    lot_size = mrules.get("lot_size")
    limit_pct = mrules.get("limit_up_pct")
    exch = mrules.get("exchange") or market
    lines.append(
        f"- {'股票 / 代码' if zh else 'Stock'}: {name} (`{code}`) | "
        f"{'市场' if zh else 'Market'}: `{market}` ({exch}) | "
        f"{'原始币种' if zh else 'Currency'}: `{curr or 'N/A'}`"
    )
    lines.append(
        f"- {'交易规则' if zh else 'Market Rules'}: T+1={t_plus_1}, lot_size={lot_size}, "
        f"limit_up_down={mrules.get('has_limit_up_down')} ({limit_pct}%)"
        + (f" — {mrules.get('execution_notes')}" if mrules.get("execution_notes") else "")
    )

    # 2. Decision State
    lines.append(_sec_heading("2. Decision State", _ZH_SINGLE_TITLES, lang))
    hard_gates = dec.get("hard_gates") or score.get("buy_gates") or []
    gates_str = f"fired({'; '.join(hard_gates)})" if hard_gates else "none"
    lines.append(f"- {'决策状态' if zh else 'Decision State'}: `{dec.get('state', 'RECHECK_REQUIRED')}`")
    lines.append(f"- Hard Gates: `{gates_str}`")

    # 3. Time Horizon
    lines.append(_sec_heading("3. Time Horizon", _ZH_SINGLE_TITLES, lang))
    lines.append(
        f"- {'期限' if zh else 'Horizon'}: {dec.get('horizon') or 'N/A'} | "
        f"{'意图' if zh else 'Intent'}: {dec.get('intent') or 'technical'}"
    )
    for a in dec.get("assumptions") or []:
        lines.append(f"- {'假设' if zh else 'Assumption'}: {a}")

    # 4. Confidence
    lines.append(_sec_heading("4. Confidence", _ZH_SINGLE_TITLES, lang))
    lines.append(f"- {'置信度' if zh else 'Confidence'}: `{dec.get('confidence', 'insufficient_data')}`")
    if dec.get("data_quality_warning"):
        lines.append(f"- {'数据质量警告' if zh else 'Data Quality Warning'}: {dec['data_quality_warning']}")

    # 5. Price / Valuation Snapshot
    lines.append(_sec_heading("5. Price / Valuation Snapshot", _ZH_SINGLE_TITLES, lang))
    price_str = f"{_fmt_num(rt.get('price'))} {curr}".strip() if rt.get("price") is not None else "N/A"
    chg_str = _fmt_pct(rt.get("change_pct"), signed=True)
    vm = val_data.get("metrics") or {}
    pe_val = vm.get("pe_ttm") if vm.get("pe_ttm") is not None else (vm.get("pe_ratio") if vm.get("pe_ratio") is not None else rt.get("pe_ratio"))
    pb_val = vm.get("pb_ratio") if vm.get("pb_ratio") is not None else rt.get("pb_ratio")
    lines.append(
        f"- {'最新价' if zh else 'Price'}: {price_str} ({chg_str}) | "
        f"{'估值分类' if zh else 'Valuation Classification'}: `{val_ana.get('classification', 'INSUFFICIENT_DATA')}` "
        f"(confidence_impact={val_ana.get('confidence_impact', 'major')})"
    )
    lines.append(
        f"- {'估值倍数' if zh else 'Multiples'}: P/E={_fmt_num(pe_val)} | P/B={_fmt_num(pb_val)} | "
        f"P/S={_fmt_num(vm.get('ps_ratio'))} | P/CF={_fmt_num(vm.get('pcf_ratio'))} | "
        f"EV/EBITDA={_fmt_num(vm.get('ev_ebitda'))} | "
        f"Dividend Yield={_fmt_pct(vm.get('dividend_yield_pct'))}"
    )
    peg = (val_ana.get("growth_adjusted") or {}).get("peg")
    hist_pct = (val_ana.get("historical_percentile") or {}).get("pe_percentile")
    peer_v = (val_ana.get("peer_comparison") or {}).get("verdict")
    mkt_v = (val_ana.get("market_comparison") or {}).get("verdict")
    lines.append(
        f"- {'相对与成长估值' if zh else 'Relative / Growth'}: "
        f"Historical PE Percentile={_fmt_pct(hist_pct)} | Peer={peer_v or 'unavailable'} | "
        f"Market={mkt_v or 'unavailable'} | PEG={_fmt_num(peg)}"
    )
    if val_ana.get("abnormal_metrics"):
        lines.append(f"- Abnormal Multiples: {json.dumps(val_ana['abnormal_metrics'], ensure_ascii=False)}")
    for w in (val_ana.get("comparability") or {}).get("warnings") or []:
        lines.append(f"- Comparability Caveat: {w}")

    # 6. Technical Summary
    lines.append(_sec_heading("6. Technical Summary", _ZH_SINGLE_TITLES, lang))
    lines.append(
        f"- {'综合评分' if zh else 'Composite Score'}: {_fmt_num(score.get('total'), '/100', 1)} "
        f"(`{score.get('signal', 'N/A')}`) | Phase: `{ctx.get('phase', 'N/A')}` | "
        f"20D Change: {_fmt_pct(ctx.get('chg_20d_pct'), signed=True)} | "
        f"Dist MA60: {_fmt_pct(ctx.get('dist_ma60_pct'), signed=True)}"
    )
    if isinstance(combo, dict):
        lines.append(
            f"- Combo Signal: phase=`{combo.get('phase')}`, primary=`{combo.get('primary')}`, "
            f"weight={combo.get('weight')}, combo_score={combo.get('combo_score')}, "
            f"gate_blocked={combo.get('gate_blocked')}"
        )
    else:
        lines.append("- Combo Signal: unavailable")
    vol_note = (
        f" (intraday partial bar: {vol.get('session_elapsed_pct')}% elapsed, pro-rated)"
        if vol.get("bar_partial") else ""
    )
    lines.append(
        f"- MA: `{ma.get('alignment', 'N/A')}` (MA5={_fmt_num(ma.get('MA5'))}, "
        f"MA20={_fmt_num(ma.get('MA20'))}, MA60={_fmt_num(ma.get('MA60'))}) | "
        f"MACD: `{macd.get('signal', 'N/A')}` | "
        f"RSI6={_fmt_num(rsi.get('RSI6'), digits=1)}, RSI12={_fmt_num(rsi.get('RSI12'), digits=1)} | "
        f"MA5 Bias={_fmt_pct(bias.get('bias_ma5'), signed=True)}"
    )
    lines.append(
        f"- Volume: vol_ratio={_fmt_num(vol.get('vol_ratio'))} (`{vol.get('trend', 'N/A')}`){vol_note} | "
        f"RS60={_fmt_pct(rs.get('rs_60d'), signed=True)} | "
        f"Limit={trad.get('limit_status', 'unknown')} | "
        f"30D Unlock={_fmt_pct(events.get('unlock_pct_30d'))} ({events.get('unlock_gate_status', 'not_enabled')})"
    )

    # 7. Fundamental Summary
    lines.append(_sec_heading("7. Fundamental Summary", _ZH_SINGLE_TITLES, lang))
    if fund_wrap and fund_ana:
        lines.append(
            f"- Source: `{fund_data.get('source') or 'N/A'}` | Period: {fund_data.get('report_period') or 'N/A'} "
            f"({fund_data.get('period_type') or 'N/A'}) | Currency: `{fund_data.get('currency') or 'N/A'}` | "
            f"Overall: `{fund_ana.get('overall', 'insufficient')}` "
            f"(confidence_impact={fund_ana.get('confidence_impact', 'major')})"
        )
        dims = fund_ana.get("dimensions") or {}
        if dims:
            dim_bits = [f"{k}={v.get('level')}" for k, v in dims.items()]
            lines.append("- Dimensions: " + " | ".join(dim_bits))
        missing_f = fund_data.get("missing") or {}
        if missing_f:
            lines.append("- Missing Fundamental Fields: " + ", ".join(sorted(missing_f.keys())[:8]))
    else:
        lines.append("- Fundamental data not fetched or unavailable (`overall=insufficient`).")

    # 8. News Summary
    lines.append(_sec_heading("8. News Summary", _ZH_SINGLE_TITLES, lang))
    ns = sr.get("news_summary")
    news_items = sr.get("news") or []
    if isinstance(ns, dict) and ns.get("total_items", 0) > 0:
        lines.append(
            f"- Sentiment: `{ns.get('sentiment_label', 'neutral')}` "
            f"(score={ns.get('sentiment_score', 0.0)}) | "
            f"Major Risk: {ns.get('has_major_risk', False)} | "
            f"Events: {', '.join(ns.get('event_types') or ['none'])}"
        )
        for item in news_items[:3]:
            lines.append(
                f"- [{item.get('date') or 'undated'}] [{item.get('sentiment', 'neutral')}] "
                f"{item.get('title', 'untitled')}"
            )
    else:
        lines.append("- No significant recent news found.")

    # 9. Supporting Evidence
    lines.append(_sec_heading("9. Supporting Evidence", _ZH_SINGLE_TITLES, lang))
    sup = dec.get("supporting_evidence") or []
    if sup:
        for item in sup:
            lines.append(f"- {item}")
    else:
        lines.append("- None identified from available structured data.")

    # 10. Opposing Evidence
    lines.append(_sec_heading("10. Opposing Evidence", _ZH_SINGLE_TITLES, lang))
    opp = dec.get("opposing_evidence") or []
    if opp:
        for item in opp:
            lines.append(f"- {item}")
    else:
        lines.append("- None flagged.")

    # 11. Risk Flags
    lines.append(_sec_heading("11. Risk Flags", _ZH_SINGLE_TITLES, lang))
    if ra:
        lines.append(
            f"- Overall Risk Level: `{ra.get('overall_risk_level', 'INSUFFICIENT_DATA')}` "
            f"(confidence_impact={ra.get('confidence_impact', 'major')}, "
            f"weighted_score={_fmt_num(ra.get('weighted_score'))})"
        )
    flags_to_show = list((ra.get("active_flags") if isinstance(ra, dict) else None) or dec.get("key_risks") or [])
    if flags_to_show:
        for rf in flags_to_show:
            sev = rf.get("severity_level") or str(rf.get("severity") or "MEDIUM").upper()
            lines.append(
                f"- [{sev}] `{rf.get('category')}`: {rf.get('evidence')} | "
                f"Impact: {rf.get('impact')} | Monitor: {rf.get('monitoring_indicator')}"
            )
    else:
        lines.append("- No assessed risk flags available.")
    if isinstance(ra, dict) and ra.get("insufficient_categories"):
        lines.append(
            "- Unassessed Risk Categories (`INSUFFICIENT_DATA`): "
            + ", ".join(ra["insufficient_categories"])
        )

    # 12. Stop-loss / Target or Valuation Range
    lines.append(_sec_heading("12. Stop-loss / Target or Valuation Range", _ZH_SINGLE_TITLES, lang))
    act = dec.get("suggested_action_range") or {}
    stop_v = act.get("stop_suggested") if act.get("stop_suggested") is not None else risk_ind.get("stop_suggested")
    tgt_v = act.get("target_suggested") if act.get("target_suggested") is not None else risk_ind.get("target_suggested")
    rr_v = act.get("rr_ratio") if act.get("rr_ratio") is not None else risk_ind.get("rr_ratio")
    lines.append(
        f"- Technical Risk Levels: Stop-Loss={_fmt_num(stop_v)} {curr} | "
        f"Target={_fmt_num(tgt_v)} {curr} | R:R={_fmt_num(rr_v)} "
        f"(source: `indicators.risk`)"
    )
    vr = act.get("valuation_range") or val_ana.get("valuation_range")
    if isinstance(vr, dict):
        vr_curr = vr.get("currency") or curr
        lines.append(
            f"- Valuation Range: {_fmt_num(vr.get('low'))}–{_fmt_num(vr.get('high'))} {vr_curr} "
            f"(mid={_fmt_num(vr.get('mid'))} {vr_curr}, method=`{vr.get('method')}`) | "
            f"Margin of Safety={_fmt_pct(val_ana.get('margin_of_safety_pct'), signed=True)}"
        )
    else:
        lines.append("- Valuation Range: unavailable")
    if act.get("action_band"):
        lines.append(f"- Suggested Action Band: {act['action_band']}")

    # 13. Portfolio Fit
    lines.append(_sec_heading("13. Portfolio Fit", _ZH_SINGLE_TITLES, lang))
    if isinstance(pf_fit, dict):
        rec = pf_fit.get("recommendation") or {}
        marg = pf_fit.get("marginal_analysis") or {}
        lines.append(
            f"- Action: `{rec.get('action', 'HOLD')}` | "
            f"Current Weight: {_fmt_weight(pf_fit.get('current_weight'))} | "
            f"Suggested Max Position: {_fmt_weight(pf_fit.get('suggested_max_position'))} | "
            f"Concentration Risk: `{pf_fit.get('concentration_risk')}` | "
            f"Increases Concentration Risk: {marg.get('increases_concentration_risk')}"
        )
        for r in rec.get("rationale") or []:
            lines.append(f"- Rationale: {r}")
        for mw in pf_fit.get("missing_warnings") or []:
            lines.append(f"- Portfolio Warning: {mw}")
    else:
        lines.append("- No portfolio data provided — portfolio fit cannot be fully assessed.")

    if isinstance(thesis_rev, dict):
        th = thesis_rev.get("thesis") or {}
        lines.append(
            f"- Investment Thesis Review: `{thesis_rev.get('status')}` "
            f"(prev=`{thesis_rev.get('previous_status')}`, "
            f"recommended=`{thesis_rev.get('recommended_action')}`, "
            f"next_review={thesis_rev.get('next_review_date')}) — {th.get('core_thesis', '')}"
        )

    # 14. Re-evaluation Triggers
    lines.append(_sec_heading("14. Re-evaluation Triggers", _ZH_SINGLE_TITLES, lang))
    trigs = dec.get("re_evaluation_triggers") or []
    if trigs:
        for t in trigs:
            lines.append(f"- {t}")
    else:
        lines.append("- Re-fetch when new earnings or price action develops.")

    # 15. Data Sources and as_of
    lines.append(_sec_heading("15. Data Sources and as_of", _ZH_SINGLE_TITLES, lang))
    srcs = dq.get("sources") or {}
    lines.append(
        f"- Data Quality: `{dq.get('level', 'unknown')}` (score={dq.get('score', 'N/A')}) | "
        f"Fallback Used: `{dq.get('fallback_used')}` | "
        f"Confidence Impact: `{dq.get('confidence_impact', 'unknown')}`"
    )
    lines.append(
        f"- Sources: ohlcv=`{srcs.get('ohlcv', sr.get('data_source', 'unknown'))}` "
        f"(preferred=`{srcs.get('ohlcv_preferred', 'unknown')}`), "
        f"realtime=`{srcs.get('realtime')}`, valuation=`{srcs.get('valuation')}`"
    )
    lines.append(
        f"- as_of: `{sr.get('as_of') or dq.get('as_of')}` | "
        f"Adjustment: `{sr.get('adjustment', dq.get('adjustment', 'unknown'))}` | "
        f"Update Time: `{sr.get('fetch_time') or dq.get('fetch_time')}`"
    )
    if dq.get("missing_fields"):
        lines.append("- Missing Fields: " + ", ".join(dq["missing_fields"]))
    if dq.get("caveats"):
        lines.append("- Quality Caveats: " + "; ".join(dq["caveats"]))

    # 16. Disclaimer
    if include_disclaimer:
        lines.append(_sec_heading("16. Disclaimer", _ZH_SINGLE_TITLES, lang))
        lines.append(f"> {REQUIRED_DISCLAIMER}")

    return "\n".join(lines)


def render_multi_stock_summary(run_envelope: dict, lang: str = "en") -> str:
    """Render the Multi-Stock Summary header + table from a main() run envelope."""
    env = run_envelope if isinstance(run_envelope, dict) else {}
    zh = _is_zh(lang)
    stocks = env.get("stocks") or []
    errors = env.get("errors") or []

    state_counts: dict[str, int] = {}
    top_candidates = []
    highest_risk = []
    dq_warnings = []

    for r in stocks:
        if not isinstance(r, dict):
            continue
        code = r.get("code", "?")
        dec = r.get("decision") or {}
        st = dec.get("state", "UNKNOWN")
        state_counts[st] = state_counts.get(st, 0) + 1
        if st in ("BUY_CANDIDATE", "SMALL_POSITION_ONLY"):
            top_candidates.append(f"{code} ({st})")
        ra_lvl = (r.get("risk_analysis") or {}).get("overall_risk_level")
        if ra_lvl in ("CRITICAL", "HIGH") or st in ("AVOID", "STRONG_AVOID", "SELL_OR_EXIT"):
            highest_risk.append(f"{code} (risk={ra_lvl or 'N/A'}, state={st})")
        dq = r.get("data_quality") or {}
        if dq.get("fallback_used") or dq.get("level") in ("low", "insufficient") or dq.get("missing_fields"):
            dq_warnings.append(
                f"{code}: level={dq.get('level')}, fallback={dq.get('fallback_used')}, "
                f"missing={len(dq.get('missing_fields') or [])}"
            )

    lines = [
        f"# {env.get('analysis_date', '')} {'股票分析报告' if zh else 'Stock Analysis Dashboard'}".strip(),
        "",
        f"## {'多股汇总' if zh else 'Multi-stock Summary'}",
        f"- {'请求/成功数量' if zh else 'Stocks Analyzed'}: "
        f"{env.get('total_success', len(stocks))}/{env.get('total_requested', len(stocks))} "
        f"(status=`{env.get('status', 'unknown')}`)",
        "- Decision-state Counts: " + (
            ", ".join(f"{k}={v}" for k, v in sorted(state_counts.items())) or "none"
        ),
        "- Top Candidates: " + (", ".join(top_candidates) if top_candidates else "none"),
        "- Highest-risk Names: " + (", ".join(highest_risk) if highest_risk else "none"),
        "- Data Quality Warnings: " + ("; ".join(dq_warnings) if dq_warnings else "none"),
    ]
    if errors:
        err_bits = [f"{e.get('code')}: {e.get('error_code', 'ERROR')} ({e.get('message')})" for e in errors]
        lines.append("- Errors: " + "; ".join(err_bits))
    return "\n".join(lines)


def render_portfolio_report(user_portfolio: dict, lang: str = "en",
                            include_disclaimer: bool = True) -> str:
    """Render a deterministic 10-section Portfolio Markdown report (N-07 + N-09)."""
    pf = user_portfolio if isinstance(user_portfolio, dict) else {}
    if pf.get("schema_type") != "user_portfolio_analysis":
        try:
            from portfolio_analysis import analyze_user_portfolio
            pf = analyze_user_portfolio(pf)
        except Exception:
            pass

    zh = _is_zh(lang)
    base_curr = pf.get("base_currency") or "CNY"
    conc = pf.get("concentration_risk") or {}
    pnl = pf.get("unrealized_pnl") or {}
    div = pf.get("dividend_summary") or {}
    rm = pf.get("risk_metrics") or {}
    hr = pf.get("high_risk_exposure") or {}

    lines = [f"## {'投资组合分析报告' if zh else 'User Portfolio Analysis Report'}"]

    # 1. Portfolio Summary
    lines.append(_sec_heading("1. Portfolio Summary", _ZH_PORTFOLIO_TITLES, lang))
    lines.append(
        f"- Base Currency: `{base_curr}` | Risk Tolerance: `{pf.get('risk_tolerance', 'medium')}` | "
        f"Weight Basis: `{pf.get('weight_basis', 'unknown')}` | FX Basis: {pf.get('fx_basis', 'N/A')}"
    )
    lines.append(
        f"- Total Portfolio Value: {_fmt_num(pf.get('total_portfolio_value'))} {base_curr} | "
        f"Cash: {_fmt_num(pf.get('cash_value'))} {base_curr} ({_fmt_weight(pf.get('cash_weight'))}) | "
        f"Invested Weight: {_fmt_weight(pf.get('invested_weight'))}"
    )

    # 2. Position Weights
    lines.append(_sec_heading("2. Position Weights", _ZH_PORTFOLIO_TITLES, lang))
    positions = pf.get("positions") or []
    if positions:
        for p in positions:
            lines.append(
                f"- `{p.get('ticker')}` ({p.get('market')}, `{p.get('currency')}`, "
                f"industry=`{p.get('industry')}`): weight={_fmt_weight(p.get('weight'))} | "
                f"local_value={_fmt_num(p.get('local_value'))} {p.get('currency')} | "
                f"base_value={_fmt_num(p.get('base_value'))} {base_curr} | "
                f"high_risk={p.get('high_risk')}"
            )
    else:
        lines.append("- No holdings provided.")

    # 3. Market Exposure
    lines.append(_sec_heading("3. Market Exposure", _ZH_PORTFOLIO_TITLES, lang))
    mkt_exp = pf.get("market_exposure") or {}
    lines.append("- " + (", ".join(f"{k}: {_fmt_weight(v)}" for k, v in mkt_exp.items()) or "N/A"))

    # 4. Currency Exposure
    lines.append(_sec_heading("4. Currency Exposure", _ZH_PORTFOLIO_TITLES, lang))
    curr_exp = pf.get("currency_exposure") or {}
    lines.append("- " + (", ".join(f"{k}: {_fmt_weight(v)}" for k, v in curr_exp.items()) or "N/A"))

    # 5. Industry Exposure
    lines.append(_sec_heading("5. Industry Exposure", _ZH_PORTFOLIO_TITLES, lang))
    ind_exp = pf.get("industry_exposure") or {}
    lines.append("- " + (", ".join(f"{k}: {_fmt_weight(v)}" for k, v in ind_exp.items()) or "N/A"))

    # 6. Risk Concentration
    lines.append(_sec_heading("6. Risk Concentration", _ZH_PORTFOLIO_TITLES, lang))
    lines.append(
        f"- Concentration Level: `{conc.get('level', 'LOW')}` | "
        f"High-Risk Exposure: {_fmt_weight(hr.get('total_weight'))} "
        f"(limit={_fmt_weight(hr.get('limit'))}, breached={hr.get('breached')})"
    )
    for b in conc.get("breaches") or []:
        lines.append(f"- Breach: {b.get('detail')}")
    for w in conc.get("warnings") or []:
        lines.append(f"- Near-Limit Warning: {w}")

    # 7. Performance Summary
    lines.append(_sec_heading("7. Performance Summary", _ZH_PORTFOLIO_TITLES, lang))
    lines.append(
        f"- Unrealized P&L: {_fmt_num(pnl.get('total_pnl_base'))} {base_curr} "
        f"({_fmt_pct(pnl.get('total_return_pct'), signed=True)}) | "
        f"Portfolio Dividend Yield: {_fmt_pct(div.get('portfolio_dividend_yield_pct'))}"
    )
    lines.append(
        f"- Estimated Annual Vol: {_fmt_pct(rm.get('estimated_annual_vol_pct'))} | "
        f"Weighted Max Drawdown: {_fmt_pct(rm.get('weighted_max_drawdown_pct'))}"
    )

    # 8. Rebalancing Suggestions
    lines.append(_sec_heading("8. Rebalancing Suggestions", _ZH_PORTFOLIO_TITLES, lang))
    rebal = pf.get("rebalancing_suggestions") or []
    if rebal:
        for r in rebal:
            lines.append(
                f"- `{r.get('action')}` `{r.get('subject')}`: "
                f"current={_fmt_weight(r.get('current_weight'))} -> "
                f"target_max={_fmt_weight(r.get('target_max_weight'))} ({r.get('reason')})"
            )
    else:
        lines.append("- All tracked limits satisfied; no rebalancing required.")

    # 9. Key Risks
    lines.append(_sec_heading("9. Key Risks", _ZH_PORTFOLIO_TITLES, lang))
    missing_w = pf.get("missing_warnings") or []
    breaches = conc.get("breaches") or []
    if not breaches and not missing_w:
        lines.append("- No acute concentration breach or missing-input risk flagged.")
    for b in breaches:
        lines.append(f"- Concentration Risk: {b.get('detail')}")
    for mw in missing_w:
        lines.append(f"- Missing Data Warning: {mw}")

    # 10. Disclaimer
    if include_disclaimer:
        lines.append(_sec_heading("10. Disclaimer", _ZH_PORTFOLIO_TITLES, lang))
        lines.append(f"> {REQUIRED_DISCLAIMER}")

    return "\n".join(lines)


def render_report(payload: dict, lang: str = "en", mode: str = "auto") -> str:
    """Render a full Markdown report from a run envelope, single stock, or portfolio."""
    p = payload if isinstance(payload, dict) else {}
    if mode == "portfolio" or (
        mode == "auto" and (
            p.get("schema_type") == "user_portfolio_analysis"
            or ("holdings" in p and "stocks" not in p and "decision" not in p)
        )
    ):
        return render_portfolio_report(p, lang=lang, include_disclaimer=True)

    if mode == "stock" or (mode == "auto" and "stocks" not in p and "code" in p):
        return render_single_stock_report(p, lang=lang, include_disclaimer=True)

    parts = [render_multi_stock_summary(p, lang=lang)]
    stocks = p.get("stocks") or []
    for sr in stocks:
        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(render_single_stock_report(sr, lang=lang, include_disclaimer=False))

    if isinstance(p.get("user_portfolio"), dict):
        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(render_portfolio_report(p["user_portfolio"], lang=lang, include_disclaimer=False))

    parts.append("")
    parts.append("---")
    parts.append("")
    parts.append(_sec_heading("16. Disclaimer", _ZH_SINGLE_TITLES, lang))
    parts.append(f"> {REQUIRED_DISCLAIMER}")
    return "\n".join(parts)


def main():
    ap = argparse.ArgumentParser(description="N-09 structured Markdown report generator")
    ap.add_argument("--input", type=str, default=None, help="Path to JSON output from stock_data_fetcher.py or portfolio_analysis.py")
    ap.add_argument("--lang", choices=["en", "zh"], default="en", help="Report language (default en)")
    ap.add_argument("--mode", choices=["auto", "stock", "envelope", "portfolio"], default="auto")
    ap.add_argument("--out", type=str, default=None, help="Optional Markdown output file path")
    ap.add_argument("--demo", action="store_true", help="Print a synthetic demo report")
    args = ap.parse_args()

    if args.demo:
        sample = {
            "analysis_date": "2026-09-17",
            "total_requested": 1,
            "total_success": 1,
            "status": "success",
            "errors": [],
            "stocks": [{
                "code": "600519",
                "market": "cn_a",
                "name": "贵州茅台",
                "currency": "CNY",
                "data_source": "tencent",
                "as_of": "2026-09-17",
                "adjustment": "qfq",
                "fetch_time": "2026-09-17T15:00:00",
                "realtime": {"price": 1500.0, "change_pct": 1.2, "pe_ratio": 22.0, "pb_ratio": 6.5},
                "indicators": {
                    "ma": {"alignment": "bullish", "MA5": 1490.0, "MA20": 1470.0, "MA60": 1450.0},
                    "macd": {"signal": "bullish"},
                    "rsi": {"RSI6": 58.0, "RSI12": 55.0},
                    "volume": {"vol_ratio": 1.15, "trend": "normal", "bar_partial": False},
                    "bias": {"bias_ma5": 0.67},
                    "context": {"phase": "uptrend_pullback", "chg_20d_pct": 3.4, "dist_ma60_pct": 3.45},
                    "risk": {"rr_ratio": 2.1, "stop_suggested": 1440.0, "target_suggested": 1626.0},
                    "relative_strength": {"rs_60d": 4.2},
                    "tradability": {"limit_status": "normal"},
                },
                "events": {"unlock_pct_30d": None, "unlock_gate_status": "active"},
                "trend_score": {"total": 76.0, "signal": "strong_buy", "buy_gates": []},
                "combo": {"phase": "uptrend_pullback", "primary": "comp_vol", "weight": 1.0, "combo_score": 1.1, "gate_blocked": False},
                "data_quality": {"level": "high", "score": 96, "fallback_used": False, "confidence_impact": "none", "sources": {"ohlcv": "tencent", "ohlcv_preferred": "tencent"}},
                "market_rules": {"exchange": "SSE/SZSE/BSE", "currency": "CNY", "t_plus_1": True, "lot_size": 100, "has_limit_up_down": True, "limit_up_pct": 10.0},
                "decision": {
                    "state": "BUY_CANDIDATE", "horizon": "5-20 trading days", "intent": "technical",
                    "confidence": "high", "hard_gates": [],
                    "supporting_evidence": ["technical score 76.0/100"],
                    "opposing_evidence": [],
                    "key_risks": [{"category": "technical", "severity": "low", "evidence": "constructive setup", "impact": "standard volatility", "monitoring_indicator": "MA60"}],
                    "suggested_action_range": {"stop_suggested": 1440.0, "target_suggested": 1626.0, "rr_ratio": 2.1, "action_band": "Consider staged entry."},
                    "re_evaluation_triggers": ["close breaks below MA60"],
                    "assumptions": ["Horizon assumed to be 5-20 trading days."],
                },
            }],
        }
        md = render_report(sample, lang=args.lang, mode="envelope")
    elif args.input:
        with open(args.input, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        md = render_report(data, lang=args.lang, mode=args.mode)
    else:
        ap.print_help()
        return

    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(md)
    else:
        print(md)


if __name__ == "__main__":
    main()
