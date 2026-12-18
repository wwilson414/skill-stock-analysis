# Standard Skill Report Template / 标准分析报告模板

> **Authoritative Output Specification** for both the AI Agent (`docs/SKILL.md` §17) and the
> deterministic Markdown renderer (`references/report_generator.py`).
>
> **Core Rendering Rules**:
> 1. **Match User Language**: Output in Chinese (`zh`) or English (`en`) to match the user's request (`### 1. Basic Info / 基本信息` or localized headings).
> 2. **Original Currency Only**: Preserve each ticker's native market currency (`{currency}`: `CNY` / `HKD` / `USD`). Never convert per-stock prices silently.
> 3. **Script-Truthfulness & No Fabrication**: Every price, indicator, valuation multiple, risk flag, and decision state MUST come from the script JSON (`decision.*`, `indicators.*`, `fundamentals.*`, `valuation.*`, `risk_analysis.*`, `portfolio_fit.*`, `thesis_review.*`). Render missing or unverified fields explicitly as `INSUFFICIENT_DATA` or `N/A`.
> 4. **Primary Headline Verdict**: Always display `decision.state` (`STRONG_AVOID` .. `RECHECK_REQUIRED`) as the primary conclusion. Raw `trend_score.signal` (`strong_buy` / `buy` / `hold` / `wait` / `sell` / `strong_sell`) is a technical sub-input only.

---

## Template I: Multi-Stock Executive Summary / 多股汇总标准模板

Use this header block whenever outputting single- or multi-stock reports:

```markdown
## {DATE} Stock Decision Dashboard

{N} stocks analyzed | Buy: {n} | Hold: {n} | Sell: {n}

- **Decision-State Counts**: {decision_state_counts}
- **Top Candidates**: {top_candidates_or_none}
- **Highest-Risk Names**: {highest_risk_names_or_none}
- **Data Quality / Fallback Warnings**: {data_quality_warnings_or_none}
- **Failed Tickers (`errors[]`)**: {errors_summary_or_none}
```

---

## Template II: Single-Stock 16-Section Standard Report / 单股 16 节标准决策报告模板

Every single-stock report card MUST follow these 16 numbered sections in order (aligned with `report_generator.SINGLE_STOCK_SECTIONS`), separated by `---`:

```markdown
## {NAME} ({CODE}) — {SIGNAL_EMOJI} {decision_state_en}

### 1. Basic Info / 基本信息
- **Stock / Ticker**: {NAME} (`{CODE}`) | **Market**: `{market}` ({exchange}) | **Currency**: `{currency}`
- **Market Rules**: {market_rules_en}

> Render `{market_rules_en}` verbatim from `market_rules`: currency, `t_plus_1`, `lot_size`,
> `has_limit_up_down` (`limit_up_pct`/`limit_down_pct`), `trading_calendar_ref`, and
> `execution_notes`. Never restate market rules from memory.

### 2. Decision State / 决策状态

| Metric | Value |
|---|---|
| Decision State | {decision_state_en} (confidence: {decision_confidence}) |
| Composite Technical Score | {score}/100 (`{signal_en}`) |

**Hard Gates**: {hard_gates_status}

> Render `fired({buy_gates})` when `trend_score.buy_gates` is non-empty; otherwise render `none`.
> When `decision.hard_gates` is non-empty and `trend_score.buy_gates` is empty (e.g. `RSI > 80`,
> `MA5 bias > 5%`, `EXTREME` valuation, or `CRITICAL` risk blocked entry), render
> `fired({decision.hard_gates})` instead so no buy-grade score can hide a block.

### 3. Time Horizon / 投资期限

| Metric | Value |
|---|---|
| Time Horizon | {decision_horizon} |
| Intent Mode | {decision_intent} (`long_term_exception_applied`: {long_term_exception_applied}) |

- **Explicit Assumptions**: {decision_assumptions}

### 4. Confidence / 置信度
- **Confidence Level**: `{decision_confidence}` (`high` / `medium` / `low` / `insufficient_data`)
- **Data Quality Impact**: {data_quality_warning_or_none}

> When `data_quality.confidence_impact` is `moderate` or `major`, or fundamental/valuation/risk
> evidence is degraded, `decision.confidence` MUST be lowered and `{data_quality_warning}` shown
> verbatim before conclusions.

### 5. Price / Valuation Snapshot / 价格与估值快照

| Metric | Value |
|---|---|
| Current Price | {price} {currency} ({change_pct:+.2f}%) |
| Valuation Classification | {valuation_classification} (confidence impact: {valuation_confidence_impact}) |
| Core Multiples | P/E {pe_ratio} \| P/B {pb_ratio} \| P/S {ps_ratio} \| P/CF {pcf_ratio} \| EV/EBITDA {ev_ebitda} \| Dividend Yield {dividend_yield_pct} |
| Relative / Growth | Historical Percentile {hist_percentile} \| Peer {peer_comparison} \| Market {market_comparison} \| PEG {peg_ratio} |
| Valuation Range & MoS | {valuation_range} \| Margin of Safety: {margin_of_safety_pct} |

> `valuation_classification` MUST be strictly one of `LOW`, `REASONABLE`, `SLIGHTLY_EXPENSIVE`,
> `EXPENSIVE`, `EXTREME`, or `INSUFFICIENT_DATA` (`valuation.analysis.classification`).
> For `long_term` mode, prefer `{valuation_range}` (`low`/`mid`/`high` + `method`) over a single
> precise technical target price. Never treat negative/zero multiples as cheap; surface any
> `abnormal_metrics` or `comparability.warnings` verbatim.

### 6. Technical Summary / 技术面摘要
- **Signal & Score**: `{score}/100` (`{signal_en}`) | **Phase**: `{phase_en}` | 120D Range Pos `{range_pos_pct}%` | Dist MA60 `{dist_ma60_pct:+.2f}%` | 20D Chg `{chg_20d_pct:+.2f}%`
- **Combo Signal (phase-aware, P4-1)**:
  - Phase: `{combo_phase_en}` | Primary: `{combo_primary}` | Weight: `{combo_weight}` | Combo Score: `{combo_score}`
  - Gate: `{combo_gates_en}` | Gate Blocked: `{combo_gate_blocked_en}` | Secondary: `{combo_secondary}`
- **Moving Averages (MA)**: MA5={ma5}, MA10={ma10}, MA20={ma20} | `{alignment_en}`
- **Momentum (MACD / RSI)**: DIF={dif}, DEA={dea}, Histogram={hist} (`{macd_signal_en}`) | RSI6={rsi6}, RSI12={rsi12}, RSI24={rsi24} (`{rsi_zone_en}`)
- **Volume & Bias**: Volume Ratio `{vol_ratio}` (`{vol_trend_en}`){bar_partial_note} | MA5 Bias `{bias_ma5:+.2f}%`
- **Relative Strength**: vs `{bench_en}` 20D RS `{rs_20d:+.2f}%` | 60D RS `{rs_60d:+.2f}%`
- **Volatility & Constraints**: ATR `{atr}` (`{atr_pct}%`) | Annualized Vol `{ann_vol_pct}%` | R:R `{rr_ratio}` | Limit `{limit_status_en}` | 30D Unlock `{unlock_pct_30d_str}` (`{unlock_gate_status}`)

> When `combo_score` is null (gate blocked or insufficient warmup), render `N/A`; never rank by
> raw momentum score instead of combo.

### 7. Fundamental Summary / 基本面摘要
- **Provenance**: Source `{fund_source}` | Period `{fund_period}` (`{fund_period_type}`) | Currency `{fund_currency}` | Status `{fund_status}`
- **5-Dimension Quality**: profitability `{fund_profitability}` | growth `{fund_growth}` | cash flow `{fund_cash_flow}` | financial safety `{fund_financial_safety}` | competitive position `{fund_competitive_position}`
- **Overall Fundamental Grade**: `{fund_overall}` (confidence impact: `{fund_confidence_impact}`)
- **Missing Metrics**: {fund_missing_fields_or_none}

> Render each dimension from `fundamentals.analysis.dimensions.<name>.level` (`strong`/`ok`/
> `weak`/`insufficient`) and cite script evidence. If `fundamentals` is null or `overall` is
> `insufficient`, state "基本面数据不可用 / Fundamentals unavailable" — long-term `BUY_CANDIDATE`
> is then forbidden. Never fill missing metrics from memory (`fundamentals.data.missing`).

### 8. News Summary / 新闻摘要
- **Sentiment**: `{sentiment_label_en}` (score `{sentiment_score}`, 14-day half-life) | **Major Risk**: `{has_major_risk_en}` | **Event Types**: `{event_types_en}`
- **Latest Headlines**:
  - [{date}] [{sentiment_en}] {title} ({event_type_en})

> If `news_summary.stale` is true or news is empty, state `No significant recent news found` and
> do not infer sentiment from undated fragments.

### 9. Supporting Evidence / 支持依据 & AI 综合研判
- **AI Synthesis**: {2-3 sentence evidence-grounded comprehensive judgment}
- **Bullish / Supporting Evidence (`decision.supporting_evidence`)**:
  - {supporting_evidence}

### 10. Opposing Evidence / 反对依据
- **Bearish / Opposing Evidence (`decision.opposing_evidence`)**:
  - {opposing_evidence}

### 11. Risk Flags / 风险标记
- **Overall Risk Level**: `{overall_risk_level}` (confidence impact: `{risk_confidence_impact}`) | **Weighted Score**: `{risk_weighted_score}`
- **9-Category Risk Taxonomy** (`financial`, `business`, `valuation`, `technical`, `market`, `liquidity`, `policy`, `currency`, `portfolio_concentration`):
  - {risk_flags}
- **Unassessed Categories / Data Warnings**: {risk_data_warnings}

> Every flag must map to `risk_analysis.categories.<category>` with `severity` strictly in `LOW`,
> `MEDIUM`, `HIGH`, `CRITICAL`, or `INSUFFICIENT_DATA`, paired with `evidence`, `impact`, and
> `monitoring_indicator`. Keep separate from `references/risk_monitor.py`.

### 12. Stop-loss / Target or Valuation Range / 止损、目标或估值区间
- **Suggested Action Range**: {suggested_action_range}
- **Position Size Suggestion**: {position_size_suggestion}
- **Script Price Levels (`indicators.risk`)**:

| Reference Entry / Band | Target Price | Stop-Loss |
|---|---|---|
| {entry} | {target} (+{pct}%) | {stop_loss} (-{pct}%) |

- **Long-Term Valuation Range (`valuation.analysis.valuation_range`)**: {valuation_range} (Margin of Safety: {margin_of_safety_pct})

> Do NOT fabricate precise entry prices, targets, or stops. Render `N/A` when
> `position_size_suggestion` is `null`.

### 13. Portfolio Fit / 组合适配度 & Investment Thesis / 投资逻辑复核
- **Portfolio Fit (N-07, when `portfolio_fit` is non-null; else state no portfolio provided)**:
  - **Action**: `{portfolio_action}` | **Current Weight**: `{portfolio_current_weight}` | **Suggested Max Position**: `{portfolio_suggested_max_weight}`
  - **Risk Delta**: Concentration Risk `{portfolio_concentration_risk}` | Marginal Risk `{portfolio_marginal_risk}`
  - **Exposures**: Industry `{portfolio_industry_exposure}` | Market `{portfolio_market_exposure}` | Currency `{portfolio_currency_exposure}` | High-Risk `{portfolio_high_risk_exposure}`
- **Investment Thesis Review (N-08, when `thesis_review` is non-null)**:
  - **Status**: `{thesis_status}` (previous: `{thesis_previous_status}`) | **Recommended Action**: `{thesis_recommended_action}`
  - **Core Thesis**: `{thesis_core}` | Buy Price: `{thesis_buy_price}` | Unrealized P&L: `{thesis_pnl_pct}`
  - **Breached Exit Conditions**: `{thesis_breached_exits}` | **Next Review**: `{thesis_next_review_date}`

> Keep `user_portfolio_fit` (`ADD`/`HOLD`/`REDUCE`/`DO_NOT_ADD`) strictly isolated from `store.py`
> paper-trading snapshots. Never classify `thesis_status` (`THESIS_VALID`, `THESIS_WEAKENED`,
> `THESIS_BROKEN`, `INSUFFICIENT_DATA`) as `THESIS_VALID` when fundamental evidence is missing.

### 14. Re-evaluation Triggers / 复评触发条件
- {re_evaluation_triggers}

### 15. Data Sources and as_of / 数据源与截止日期
- **Data Quality**: {data_quality_level} (score {data_quality_score}) | Fallback used: {fallback_used} | Sources: {source_chain}
- **Cutoff & Adjustment**: `as_of` `{as_of}` | Adjustment `{adjustment}` | Analysis Time `{timestamp}`
- **Key Risks Echo**: {key_risks}

> List what actually served the data (`data_quality.sources`), not installed packages. If
> `missing_fields` or `caveats` are non-empty, list them verbatim.

### 16. Disclaimer / 免责声明
> This analysis is for personal research and decision support only. It is not financial advice, does not guarantee returns, and should not be treated as a direct instruction to buy or sell. The user remains responsible for all investment decisions.

---
```

---

## Template III: User Portfolio 10-Section Standard Report / 用户组合 10 节标准分析报告模板

When `--portfolio` is supplied (or `render_portfolio_report()` runs), render all 10 canonical sections in order (aligned with `report_generator.PORTFOLIO_REPORT_SECTIONS`):

```markdown
## User Portfolio Analysis / 用户投资组合分析 ({as_of})

### 1. Portfolio Summary / 组合概览
- Base Currency: `{base_currency}` | Total Value: `{total_value}` | Weight Basis: `{weight_basis}` | FX Basis: `{fx_basis}` | Cash Weight: `{cash_weight}` | Risk Tolerance: `{risk_tolerance}`

### 2. Position Weights / 持仓权重
| Ticker | Market | Currency | Weight | Cost Price | Current Price | Unrealized P&L | Warnings |
|---|---|---|---|---|---|---|---|
| {ticker} | {market} | {currency} | {weight} | {cost_price} | {current_price} | {pnl_pct} | {missing_warnings} |

### 3. Market Exposure / 市场暴露
- {market}: `{exposure_pct}` (limit `{market_limit_pct}`)

### 4. Currency Exposure / 币种暴露
- {currency}: `{exposure_pct}` (FX risks / unpriced warnings: `{fx_warnings}`)

### 5. Industry Exposure / 行业暴露
- {industry}: `{exposure_pct}` (limit `{max_industry_weight}`; unmapped industries flagged explicitly)

### 6. Risk Concentration / 风险集中度
- Top-1 / Top-3 Weight | High-Risk Exposure (`{high_risk_exposure}`) | Concentration Level | Active Breaches (`{concentration_breaches}`)

### 7. Performance Summary / 收益与风险表现
- Portfolio Unrealized P&L | Weighted Dividend Yield Contribution | Weighted Annualized Volatility | Historical Max Drawdown Estimate

### 8. Rebalancing Suggestions / 再平衡建议
- Per-holding and aggregate actionable steps (`ADD` / `HOLD` / `REDUCE` / `DO_NOT_ADD`) to resolve breaches

### 9. Key Risks / 关键风险
- Concentration, FX translation, high-risk allocation, and data-completeness warnings (`missing_warnings`)

### 10. Disclaimer / 免责声明
> This analysis is for personal research and decision support only. It is not financial advice, does not guarantee returns, and should not be treated as a direct instruction to buy or sell. The user remains responsible for all investment decisions.
```

---

## Template IV: Canonical Enum & Bilingual Mapping Reference / 标准枚举映射表

### Decision States (`decision.state`)

| `decision.state` | English | 中文标准译名 |
|---|---|---|
| `STRONG_AVOID` | Strong Avoid | 强烈回避 |
| `AVOID` | Avoid | 回避 |
| `WATCHLIST` | Watchlist | 列入观察 |
| `BUY_CANDIDATE` | Buy Candidate | 买入候选 |
| `SMALL_POSITION_ONLY` | Small Position Only | 仅小仓位试探 |
| `HOLD` | Hold | 持有 |
| `REDUCE` | Reduce | 减仓 |
| `SELL_OR_EXIT` | Sell or Exit | 卖出或退出 |
| `RECHECK_REQUIRED` | Recheck Required | 需重新核查数据 |

### Valuation, Risk, Portfolio Fit & Thesis Enums

| Schema | Allowed Enum Values |
|---|---|
| `valuation.analysis.classification` | `LOW` \| `REASONABLE` \| `SLIGHTLY_EXPENSIVE` \| `EXPENSIVE` \| `EXTREME` \| `INSUFFICIENT_DATA` |
| `risk_analysis.categories.<cat>` | `financial` \| `business` \| `valuation` \| `technical` \| `market` \| `liquidity` \| `policy` \| `currency` \| `portfolio_concentration` |
| `risk_analysis` severities | `LOW` \| `MEDIUM` \| `HIGH` \| `CRITICAL` \| `INSUFFICIENT_DATA` |
| `portfolio_fit.action` | `ADD` \| `HOLD` \| `REDUCE` \| `DO_NOT_ADD` |
| `thesis_review.status` | `THESIS_VALID` \| `THESIS_WEAKENED` \| `THESIS_BROKEN` \| `INSUFFICIENT_DATA` |

### Technical Sub-Signal, Alignment & Indicator Mappings

| Signal (`trend_score.signal`) | Emoji | English |
|---|---|---|
| `strong_buy` | Green Circle | Strong Buy |
| `buy` | Blue Circle | Buy |
| `hold` | Yellow Circle | Hold |
| `wait` | White Circle | Wait |
| `sell` | Orange Circle | Sell |
| `strong_sell` | Red Circle | Strong Sell |

- **MA Alignment (`indicators.ma.alignment_detail`)**: `strong_bullish` (Strong Bullish Alignment) | `bullish` (Bullish Alignment) | `weak_bullish` (Weak Bullish Alignment) | `consolidation` (Consolidation) | `weak_bearish` (Weak Bearish Alignment) | `bearish` (Bearish Alignment) | `strong_bearish` (Strong Bearish Alignment)
- **MACD Signal (`indicators.macd.signal`)**: `golden_cross_above_zero` | `golden_cross` | `crossing_above_zero` | `bullish` | `neutral` | `bearish` | `death_cross` | `crossing_below_zero`
- **Volume Trend (`indicators.volume.trend`)**: `heavy_volume_up` (High-Volume Rally) | `heavy_volume_down` (High-Volume Drop) | `shrink_pullback` (Volume-Contraction Pullback) | `shrink_up` (Low-Volume Rally) | `normal` (Normal)
- **Intraday Partial Bar (`bar_partial_note`)**: When `indicators.volume.bar_partial` is `true`, append `（盘中未收盘，量比已按已交易 {session_elapsed_pct}% 时长折算；早盘折算噪声较大）` (otherwise empty).
- **RSI Zone (`indicators.rsi.zone`)**: `overbought` | `strong` | `neutral` | `weak` | `oversold`
- **Phase (`indicators.context.phase`)**: `uptrend_pullback` (Uptrend Pullback) | `downtrend_decline` (Downtrend Decline) | `range_swing` (Range Swing) | `insufficient_data` (Insufficient Data)
- **Limit Status (`indicators.tradability.limit_status`)**: `limit_up` (Limit Up - Buy not executable today) | `near_limit_up` | `limit_down` (Limit Down - Stop-loss may not fill) | `near_limit_down` | `normal` | `unknown` | `not_applicable`
- **News Sentiment (`news_summary.sentiment_label`)**: `positive` (Bullish) | `negative` (Bearish) | `neutral` (Neutral) | `mixed` (Mixed)

> Deterministic CLI/API Generator (N-09): `references/report_generator.py` (`render_report()`,
> `render_single_stock_report()`, `render_multi_stock_summary()`, `render_portfolio_report()`)
> implements Templates I–III directly from JSON (`--report`, `--report-lang en|zh`, `--report-out <path>`).
