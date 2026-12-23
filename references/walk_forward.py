#!/usr/bin/env python3
"""O-12: Rolling walk-forward out-of-sample evaluation harness (HANDOFF §15 O-12).

Replaces a single fixed out-of-sample window with a rolling walk-forward
evaluation across the multi-year signal/price history, producing:
1. Per-window execution-realistic `PaperTrader` metrics (`sharpe`, `max_dd`,
   `annual_ret`, `total_ret`, `hit_rate`, `profit_factor`, `coverage_pct`,
   `stop_loss_trades`, `risk_blocked`, and P4-4 gate pass/fail) where each
   window slices both prices and signals strictly to `[test_start, test_end]`
   (eliminating pre-window cash padding).
2. Cross-window distribution statistics (`mean`, `std`, `min`, `p25`, `median`,
   `p75`, `max`) and stability ratios (`positive_sharpe_pct`,
   `sharpe_above_03_pct`, `max_dd_below_30pct_pct`, `core_gate_pass_pct`).
3. Optional no-lookahead train->test parameter selection (`--compare-tuning`)
   and O-14 / O-15 variant comparison (`--compare-variants`: `baseline_fixed`,
   `o14_regime_scaling`, `o15_atr_stop`, `o14_o15_combined`).

Usage:
  python3 references/walk_forward.py --demo
  python3 references/walk_forward.py --db reports/signals.db --build-if-missing
  python3 references/walk_forward.py --universe fixed --compare-tuning \\
      --compare-variants --out reports/o12_walk_forward.json
"""
from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from paper_trader import (
    PaperTrader,
    _load_prices,
    _load_signals_from_store,
    _std,
    evaluate_atr_neighborhood,
)
from store import Store, row_to_signal

DEFAULT_TUNING_GRID = (
    (0.08, 0.0),
    (0.08, 0.3),
    (0.08, 0.5),
    (0.10, 0.0),
    (0.10, 0.3),
    (0.10, 0.5),
    (0.12, 0.0),
    (0.12, 0.3),
    (0.12, 0.5),
)

DIST_METRICS = (
    "sharpe",
    "annual_ret",
    "total_ret",
    "max_dd",
    "coverage_pct",
    "hit_rate",
    "profit_factor",
)


def _quantile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 4)
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(float(sorted_vals[lo]), 4)
    frac = pos - lo
    val = sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac
    return round(float(val), 4)


def _dist_stats(values: list) -> dict:
    clean = sorted(
        float(v) for v in values
        if v is not None and not isinstance(v, bool) and math.isfinite(float(v))
    )
    if not clean:
        return {
            "count": 0,
            "mean": None,
            "std": None,
            "min": None,
            "p25": None,
            "median": None,
            "p75": None,
            "max": None,
        }
    mean_v = sum(clean) / len(clean)
    return {
        "count": len(clean),
        "mean": round(mean_v, 4),
        "std": round(_std(clean), 4) if len(clean) >= 2 else 0.0,
        "min": round(clean[0], 4),
        "p25": _quantile(clean, 0.25),
        "median": _quantile(clean, 0.50),
        "p75": _quantile(clean, 0.75),
        "max": round(clean[-1], 4),
    }


def _trading_calendar(prices: dict, signals: list = None) -> list[str]:
    """Sorted union of trading dates across price series (constrained to signal span if given)."""
    cal = set()
    for bars in (prices or {}).values():
        for b in bars or []:
            if b.get("date"):
                cal.add(b["date"])
    dates = sorted(cal)
    if signals:
        sig_dates = [s["date"] for s in signals if s.get("date")]
        if sig_dates:
            first_sig = min(sig_dates)
            dates = [d for d in dates if d >= first_sig]
    return dates


def generate_walk_forward_windows(
    dates: list[str],
    test_days: int = 126,
    step_days: int = 63,
    train_days: int = 252,
    min_test_days: int = 40,
    require_full_train: bool = False,
) -> list[dict]:
    """Build rolling walk-forward `(train, test)` date windows over *dates*."""
    ordered = sorted(set(dates or []))
    n = len(ordered)
    if n < max(2, min_test_days):
        return []

    step = max(1, int(step_days))
    test_len = max(min_test_days, int(test_days))
    train_len = max(0, int(train_days))

    if require_full_train and train_len > 0:
        start_idx = train_len
    elif train_len > 0 and n >= train_len + test_len:
        start_idx = train_len
    else:
        start_idx = 0

    windows = []
    idx = start_idx
    w_num = 1
    while idx < n:
        end_idx = min(n, idx + test_len)
        actual_test_days = end_idx - idx
        if actual_test_days < min_test_days:
            break
        t_start_idx = max(0, idx - train_len) if train_len > 0 else idx
        has_train = idx > t_start_idx
        windows.append({
            "window_id": f"W{w_num:02d}",
            "train_start": ordered[t_start_idx] if has_train else None,
            "train_end": ordered[idx - 1] if has_train else None,
            "train_days": (idx - t_start_idx) if has_train else 0,
            "test_start": ordered[idx],
            "test_end": ordered[end_idx - 1],
            "test_days": actual_test_days,
        })
        w_num += 1
        if end_idx >= n:
            break
        idx += step
    return windows


def _slice_prices_and_signals(
    prices: dict,
    signals: list[dict],
    start_date: str,
    end_date: str,
    min_signal: float = 0.0,
) -> tuple[dict, list[dict]]:
    """Slice prices and rankable signals strictly to `[start_date, end_date]`."""
    sliced_prices = {}
    for code, bars in (prices or {}).items():
        sub = [
            b for b in (bars or [])
            if b.get("date") and start_date <= b["date"] <= end_date
        ]
        if sub:
            sliced_prices[code] = sub

    sliced_signals = [
        s for s in (signals or [])
        if s.get("date")
        and start_date <= s["date"] <= end_date
        and s.get("combo_signal") is not None
        and float(s.get("combo_signal")) >= min_signal
    ]
    return sliced_prices, sliced_signals


def evaluate_slice(
    prices: dict,
    signals: list[dict],
    start_date: str,
    end_date: str,
    max_positions: int = 5,
    hold: int = 20,
    slippage_bp: float = 10.0,
    use_risk: bool = True,
    stop_loss_pct: float | None = None,
    stop_mode: str = "fixed",
    atr_stop_mult: float | None = None,
    use_regime_scaling: bool = False,
    market_regimes: dict | None = None,
    min_signal: float = 0.0,
    keep_trades: bool = False,
) -> dict:
    """Run PaperTrader on a single `[start_date, end_date]` window."""
    w_prices, w_signals = _slice_prices_and_signals(
        prices, signals, start_date, end_date, min_signal=min_signal
    )
    if not w_prices:
        empty_gate = {
            "sharpe": 0.0,
            "max_dd": 0.0,
            "profit_factor": None,
            "coverage_pct": 0.0,
            "sharpe_above_03": False,
            "max_dd_below_30pct": True,
            "profit_factor_above_15": False,
            "coverage_above_20pct": False,
            "core_gate_passed": False,
        }
        return {
            "n_signals": 0,
            "n_codes": 0,
            "stats": {
                "entries": 0, "skipped_limit_up": 0, "exit_delayed": 0,
                "no_fill": 0, "risk_blocked": 0, "stop_loss_trades": 0,
                "circuit_breakers": 0, "coverage_pct": 0.0,
                "total_ret": 0.0, "annual_ret": 0.0, "annual_vol": 0.0,
                "sharpe": 0.0, "max_dd": 0.0, "hit_rate": None,
                "mean_ret": None, "profit_factor": None, "n_trades": 0,
                "n_positions_open": 0,
            },
            "gate": empty_gate,
        }

    trader = PaperTrader(
        w_prices,
        max_positions=max_positions,
        hold=hold,
        slippage_bp=slippage_bp,
        use_risk=use_risk,
        stop_loss_pct=stop_loss_pct,
        stop_mode=stop_mode,
        atr_stop_mult=atr_stop_mult,
        use_regime_scaling=use_regime_scaling,
        market_regimes=market_regimes,
    )
    raw_stats = trader.replay(w_signals)
    sharpe = raw_stats.get("sharpe") or 0.0
    max_dd = raw_stats.get("max_dd")
    pf = raw_stats.get("profit_factor")
    cov = raw_stats.get("coverage_pct") or 0.0

    sh_ok = sharpe > 0.3
    dd_ok = max_dd is not None and max_dd < 0.30
    pf_ok = (pf or 0.0) > 1.5
    cov_ok = cov >= 20.0

    gate = {
        "sharpe": raw_stats.get("sharpe"),
        "max_dd": max_dd,
        "profit_factor": pf,
        "coverage_pct": raw_stats.get("coverage_pct"),
        "sharpe_above_03": sh_ok,
        "max_dd_below_30pct": dd_ok,
        "profit_factor_above_15": pf_ok,
        "coverage_above_20pct": cov_ok,
        "core_gate_passed": bool(sh_ok and dd_ok and cov_ok),
    }

    stats_out = dict(raw_stats)
    if not keep_trades:
        stats_out.pop("trades", None)
        stats_out.pop("equity_dates", None)

    return {
        "n_signals": len(w_signals),
        "n_codes": len({s["code"] for s in w_signals if s.get("code")}),
        "stats": stats_out,
        "gate": gate,
    }


def summarize_walk_forward(window_results: list[dict]) -> dict:
    """Aggregate per-window results into O-12 distribution & stability metrics."""
    n_win = len(window_results)
    active = [
        w for w in window_results
        if (w.get("stats", {}).get("n_trades") or 0) > 0
    ]
    distributions = {}
    for metric in DIST_METRICS:
        vals = [w.get("stats", {}).get(metric) for w in window_results]
        distributions[metric] = _dist_stats(vals)

    pos_sharpe = sum(
        1 for w in window_results
        if (w.get("stats", {}).get("sharpe") or 0.0) > 0.0
    )
    sh_03 = sum(
        1 for w in window_results
        if w.get("gate", {}).get("sharpe_above_03")
    )
    dd_30 = sum(
        1 for w in window_results
        if w.get("gate", {}).get("max_dd_below_30pct")
    )
    cov_20 = sum(
        1 for w in window_results
        if w.get("gate", {}).get("coverage_above_20pct")
    )
    core_pass = sum(
        1 for w in window_results
        if w.get("gate", {}).get("core_gate_passed")
    )

    denom = max(1, n_win)
    sh_dist = distributions["sharpe"]
    dd_dist = distributions["max_dd"]

    return {
        "n_windows": n_win,
        "n_active_windows": len(active),
        "positive_sharpe_windows": pos_sharpe,
        "positive_sharpe_pct": round(100.0 * pos_sharpe / denom, 1) if n_win else 0.0,
        "sharpe_above_03_windows": sh_03,
        "sharpe_above_03_pct": round(100.0 * sh_03 / denom, 1) if n_win else 0.0,
        "max_dd_below_30pct_windows": dd_30,
        "max_dd_below_30pct_pct": round(100.0 * dd_30 / denom, 1) if n_win else 0.0,
        "coverage_above_20pct_windows": cov_20,
        "coverage_above_20pct_pct": round(100.0 * cov_20 / denom, 1) if n_win else 0.0,
        "core_gate_pass_windows": core_pass,
        "core_gate_pass_pct": round(100.0 * core_pass / denom, 1) if n_win else 0.0,
        "distributions": distributions,
        "verdict": {
            "median_sharpe": sh_dist.get("median"),
            "mean_sharpe": sh_dist.get("mean"),
            "worst_max_dd": dd_dist.get("max"),
            "median_sharpe_above_0": (sh_dist.get("median") or 0.0) > 0.0,
            "mean_sharpe_above_03": (sh_dist.get("mean") or 0.0) > 0.3,
            "worst_max_dd_below_30pct": (
                dd_dist.get("max") is not None and dd_dist.get("max") < 0.30
            ),
            "majority_windows_positive_sharpe": (
                pos_sharpe > n_win / 2.0 if n_win > 0 else False
            ),
        },
    }


def _select_best_train_params(
    prices: dict,
    signals: list[dict],
    train_start: str,
    train_end: str,
    max_positions: int,
    hold: int,
    slippage_bp: float,
    use_risk: bool,
    tuning_grid: tuple,
) -> dict:
    """Select `(stop_loss_pct, min_signal)` on `[train_start, train_end]` only."""
    best_cfg = {"stop_loss_pct": 0.08, "min_signal": 0.0, "train_sharpe": None, "train_max_dd": None}
    best_key = None
    for sl_pct, min_sig in tuning_grid:
        res = evaluate_slice(
            prices,
            signals,
            train_start,
            train_end,
            max_positions=max_positions,
            hold=hold,
            slippage_bp=slippage_bp,
            use_risk=use_risk,
            stop_loss_pct=sl_pct,
            min_signal=min_sig,
            keep_trades=False,
        )
        st = res["stats"]
        if (st.get("n_trades") or 0) == 0:
            continue
        sh = st.get("sharpe") if st.get("sharpe") is not None else -999.0
        dd = st.get("max_dd") if st.get("max_dd") is not None else 1.0
        key = (round(sh, 6), -round(dd, 6))
        if best_key is None or key > best_key:
            best_key = key
            best_cfg = {
                "stop_loss_pct": sl_pct,
                "min_signal": min_sig,
                "train_sharpe": st.get("sharpe"),
                "train_max_dd": st.get("max_dd"),
                "train_trades": st.get("n_trades"),
            }
    return best_cfg


def run_walk_forward(
    prices: dict,
    signals: list[dict],
    test_days: int = 126,
    step_days: int = 63,
    train_days: int = 252,
    min_test_days: int = 40,
    max_positions: int = 5,
    hold: int = 20,
    slippage_bp: float = 10.0,
    use_risk: bool = True,
    stop_loss_pct: float | None = None,
    stop_mode: str = "fixed",
    atr_stop_mult: float | None = None,
    use_regime_scaling: bool = False,
    market_regimes: dict | None = None,
    min_signal: float = 0.0,
    compare_tuning: bool = False,
    compare_variants: bool = False,
    tuning_grid: tuple = DEFAULT_TUNING_GRID,
    keep_trades: bool = False,
) -> dict:
    """Execute rolling walk-forward evaluation over *prices* and *signals*."""
    cal_dates = _trading_calendar(prices, signals)
    windows = generate_walk_forward_windows(
        cal_dates,
        test_days=test_days,
        step_days=step_days,
        train_days=train_days,
        min_test_days=min_test_days,
        require_full_train=False,
    )

    frozen_windows = []
    tuned_windows = []

    for w in windows:
        eval_f = evaluate_slice(
            prices,
            signals,
            w["test_start"],
            w["test_end"],
            max_positions=max_positions,
            hold=hold,
            slippage_bp=slippage_bp,
            use_risk=use_risk,
            stop_loss_pct=stop_loss_pct,
            stop_mode=stop_mode,
            atr_stop_mult=atr_stop_mult,
            use_regime_scaling=use_regime_scaling,
            market_regimes=market_regimes,
            min_signal=min_signal,
            keep_trades=keep_trades,
        )
        f_entry = dict(w)
        f_entry.update(eval_f)
        frozen_windows.append(f_entry)

        if compare_tuning:
            if w.get("train_start") and w.get("train_end"):
                chosen = _select_best_train_params(
                    prices,
                    signals,
                    w["train_start"],
                    w["train_end"],
                    max_positions=max_positions,
                    hold=hold,
                    slippage_bp=slippage_bp,
                    use_risk=use_risk,
                    tuning_grid=tuning_grid,
                )
            else:
                chosen = {
                    "stop_loss_pct": stop_loss_pct or 0.08,
                    "min_signal": min_signal,
                    "train_sharpe": None,
                    "train_max_dd": None,
                    "train_trades": 0,
                }
            eval_t = evaluate_slice(
                prices,
                signals,
                w["test_start"],
                w["test_end"],
                max_positions=max_positions,
                hold=hold,
                slippage_bp=slippage_bp,
                use_risk=use_risk,
                stop_loss_pct=chosen["stop_loss_pct"],
                min_signal=chosen["min_signal"],
                keep_trades=keep_trades,
            )
            t_entry = dict(w)
            t_entry["selected_params"] = chosen
            t_entry.update(eval_t)
            tuned_windows.append(t_entry)

    frozen_summary = summarize_walk_forward(frozen_windows)
    result = {
        "experiment": "O-12 rolling walk-forward OOS evaluation",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "test_days": test_days,
            "step_days": step_days,
            "train_days": train_days,
            "min_test_days": min_test_days,
            "max_positions": max_positions,
            "hold": hold,
            "slippage_bp": slippage_bp,
            "use_risk": use_risk,
            "stop_loss_pct": stop_loss_pct,
            "stop_mode": stop_mode,
            "atr_stop_mult": atr_stop_mult,
            "use_regime_scaling": use_regime_scaling,
            "min_signal": min_signal,
            "compare_tuning": compare_tuning,
            "compare_variants": compare_variants,
        },
        "calendar": {
            "start_date": cal_dates[0] if cal_dates else None,
            "end_date": cal_dates[-1] if cal_dates else None,
            "total_trading_days": len(cal_dates),
        },
        "windows": frozen_windows,
        "summary": frozen_summary,
    }

    if compare_tuning:
        tuned_summary = summarize_walk_forward(tuned_windows)
        f_sh = frozen_summary["distributions"]["sharpe"]
        t_sh = tuned_summary["distributions"]["sharpe"]
        f_dd = frozen_summary["distributions"]["max_dd"]
        t_dd = tuned_summary["distributions"]["max_dd"]
        f_mean = f_sh.get("mean") or 0.0
        t_mean = t_sh.get("mean") or 0.0
        f_med = f_sh.get("median") or 0.0
        t_med = t_sh.get("median") or 0.0
        t_worst_dd = t_dd.get("max")
        result["tuned_windows"] = tuned_windows
        result["tuned_summary"] = tuned_summary
        result["tuning_comparison"] = {
            "frozen_mean_sharpe": f_sh.get("mean"),
            "tuned_mean_sharpe": t_sh.get("mean"),
            "delta_mean_sharpe": round(t_mean - f_mean, 4),
            "frozen_median_sharpe": f_sh.get("median"),
            "tuned_median_sharpe": t_sh.get("median"),
            "delta_median_sharpe": round(t_med - f_med, 4),
            "frozen_worst_max_dd": f_dd.get("max"),
            "tuned_worst_max_dd": t_worst_dd,
            "tuned_beats_frozen": bool(
                t_mean > f_mean
                and t_med >= f_med
                and (t_worst_dd is not None and t_worst_dd < 0.30)
            ),
        }

    if compare_variants:
        variant_specs = {
            "baseline_fixed": {"stop_mode": "fixed", "use_regime_scaling": False},
            "o14_regime_scaling": {"stop_mode": "fixed", "use_regime_scaling": True},
            "o15_atr_stop": {"stop_mode": "atr", "atr_stop_mult": atr_stop_mult or 2.5, "use_regime_scaling": False},
            "o14_o15_combined": {"stop_mode": "atr", "atr_stop_mult": atr_stop_mult or 2.5, "use_regime_scaling": True},
        }
        variants_out = {}
        for v_name, v_cfg in variant_specs.items():
            v_wins = []
            for w in windows:
                ev = evaluate_slice(
                    prices,
                    signals,
                    w["test_start"],
                    w["test_end"],
                    max_positions=max_positions,
                    hold=hold,
                    slippage_bp=slippage_bp,
                    use_risk=use_risk,
                    stop_loss_pct=stop_loss_pct,
                    stop_mode=v_cfg["stop_mode"],
                    atr_stop_mult=v_cfg.get("atr_stop_mult"),
                    use_regime_scaling=v_cfg["use_regime_scaling"],
                    market_regimes=market_regimes,
                    min_signal=min_signal,
                    keep_trades=False,
                )
                w_copy = dict(w)
                w_copy.update(ev)
                v_wins.append(w_copy)
            v_sum = summarize_walk_forward(v_wins)
            variants_out[v_name] = {
                "verdict": v_sum["verdict"],
                "positive_sharpe_pct": v_sum["positive_sharpe_pct"],
                "sharpe_above_03_pct": v_sum["sharpe_above_03_pct"],
                "max_dd_below_30pct_pct": v_sum["max_dd_below_30pct_pct"],
                "core_gate_pass_pct": v_sum["core_gate_pass_pct"],
                "sharpe_dist": v_sum["distributions"]["sharpe"],
                "max_dd_dist": v_sum["distributions"]["max_dd"],
                "profit_factor_dist": v_sum["distributions"]["profit_factor"],
            }
        result["variant_comparison"] = variants_out
        if cal_dates:
            result["o15_atr_neighborhood"] = evaluate_atr_neighborhood(
                prices, signals, mults=(2.0, 2.5, 3.0),
                max_positions=max_positions, hold=hold, slippage_bp=slippage_bp,
            )

    return result


def _demo():
    """Hermetic offline walk-forward smoke test across multiple windows."""
    def make_bars(px0, drift, n=320):
        out = []
        px = px0
        for i in range(n):
            year = 2024 + (i // 252)
            rem = i % 252
            month = (rem // 21) + 1
            day = (rem % 21) + 1
            o = px * (1.0 + drift * 0.3)
            c = px * (1.0 + drift)
            out.append({
                "date": f"{year:04d}-{month:02d}-{day:02d}",
                "open": round(o, 4),
                "close": round(c, 4),
                "high": round(max(o, c) * 1.015, 4),
                "low": round(min(o, c) * 0.985, 4),
                "volume": 1e6,
            })
            px = c
        return out

    prices = {
        "600519": make_bars(1000.0, 0.0025, 320),
        "000333": make_bars(60.0, 0.0020, 320),
        "AAPL": make_bars(180.0, 0.0030, 320),
    }
    dates = [b["date"] for b in prices["600519"]]
    signals = []
    for i in range(0, len(dates) - 25, 4):
        d = dates[i]
        reg = "bear" if 80 <= i < 140 else ("sideways" if 140 <= i < 200 else "bull")
        signals.append({
            "date": d, "code": "600519", "combo_signal": 1.1,
            "combo_weight": 1.0, "market": "cn_a", "phase": "uptrend_pullback",
            "market_regime": reg,
        })
        signals.append({
            "date": d, "code": "AAPL", "combo_signal": 0.85,
            "combo_weight": 0.5, "market": "us", "phase": "range_swing",
            "market_regime": reg,
        })

    out = run_walk_forward(
        prices, signals,
        test_days=80, step_days=40, train_days=80, min_test_days=40,
        max_positions=5, hold=10, compare_tuning=True, compare_variants=True,
    )
    summary = out["summary"]
    print(f"[wf] demo windows={summary['n_windows']} "
          f"median_sharpe={summary['verdict']['median_sharpe']} "
          f"mean_sharpe={summary['verdict']['mean_sharpe']} "
          f"worst_dd={summary['verdict']['worst_max_dd']}")
    assert summary["n_windows"] >= 4
    assert summary["verdict"]["median_sharpe_above_0"] is True
    assert "tuning_comparison" in out
    assert "variant_comparison" in out
    assert "o15_atr_neighborhood" in out
    print("[wf] demo OK")


def _build_signals_and_prices(args) -> tuple[dict, list[dict], dict]:
    """Load signals + prices + benchmark regimes from `--db` or p4_combo_backtest."""
    import p4_combo_backtest as p4b
    from p0_backtest import (
        _fetch_stock_ohlcv,
        _load_or_fetch_bench,
        build_universe,
        label_market_regimes,
    )

    class P4Args:
        forward_days = "5,10,20"
        universe = args.universe
        seed = args.seed
        pool_size = args.pool_size
        sample_n = args.sample_n
        codes = args.codes
        limit = args.limit
        days = args.days
        bench_bars = args.bench_bars
        no_cache = args.no_cache
        slippage_bp = int(args.slippage_bp)
        mom_confirm_mode = "score"
        parallel = args.parallel

    p4_args = P4Args()
    market_regimes = {}

    if os.path.isfile(args.db) and not args.rebuild_signals:
        signals = _load_signals_from_store(args.db, args.start, args.end)
        if signals:
            codes = sorted({s["code"] for s in signals if s.get("code")})
            prices = _load_prices(codes, args.days, not args.no_cache)
            markets = sorted({s.get("market") for s in signals if s.get("market")})
            for m in markets:
                try:
                    b_rows, _ = _load_or_fetch_bench(m, args.bench_bars, not args.no_cache)
                    market_regimes[m] = label_market_regimes(b_rows)
                except Exception:
                    continue
            return prices, signals, market_regimes

    if not args.build_if_missing and not args.rebuild_signals:
        raise RuntimeError(
            f"No rankable signals found in {args.db}; pass --build-if-missing "
            f"or run `p4_combo_backtest.py --save-store {args.db}` first."
        )

    rows, _f_days, _recs = p4b._build_rows_combo(p4_args)
    if args.db:
        os.makedirs(os.path.dirname(os.path.abspath(args.db)), exist_ok=True)
        p4b._save_rows_to_store(rows, args.db)

    sig_rows = [row_to_signal(r) for r in rows]
    signals = [
        s for s in sig_rows
        if s.get("combo_signal") is not None
        and (not args.start or s["date"] >= args.start)
        and (not args.end or s["date"] <= args.end)
    ]
    entries, _, _ = build_universe(p4_args)
    if args.limit:
        entries = entries[:args.limit]
    prices = {}
    markets = sorted({e["market"] for e in entries})
    for m in markets:
        try:
            b_rows, _ = _load_or_fetch_bench(m, args.bench_bars, not args.no_cache)
            market_regimes[m] = label_market_regimes(b_rows)
        except Exception:
            continue
    for entry in entries:
        try:
            ohlcv, _, _ = _fetch_stock_ohlcv(entry, args.days, not args.no_cache)
            prices[entry["code"]] = ohlcv
        except Exception:
            continue
    return prices, signals, market_regimes


def main(argv=None):
    ap = argparse.ArgumentParser(description="O-12 rolling walk-forward OOS evaluation")
    ap.add_argument("--db", default="reports/signals.db")
    ap.add_argument("--build-if-missing", action="store_true",
                    help="build combo signals from p4_combo_backtest if --db is missing/empty")
    ap.add_argument("--rebuild-signals", action="store_true",
                    help="force rebuild combo signals from p4_combo_backtest")
    ap.add_argument("--universe", choices=["fixed", "random"], default="fixed")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--pool-size", type=int, default=300)
    ap.add_argument("--sample-n", type=int, default=30)
    ap.add_argument("--codes", default="")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--days", type=int, default=900)
    ap.add_argument("--bench-bars", type=int, default=1200)
    ap.add_argument("--parallel", type=int, default=6)
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--test-days", type=int, default=126,
                    help="rolling OOS test window length in trading days (default 126 ~ 6M)")
    ap.add_argument("--step-days", type=int, default=63,
                    help="rolling step size in trading days (default 63 ~ 1Q)")
    ap.add_argument("--train-days", type=int, default=252,
                    help="preceding train window length in trading days (default 252 ~ 1Y)")
    ap.add_argument("--min-test-days", type=int, default=40)
    ap.add_argument("--max-positions", type=int, default=5)
    ap.add_argument("--hold", type=int, default=20)
    ap.add_argument("--slippage-bp", type=float, default=10.0)
    ap.add_argument("--stop-loss-pct", type=float, default=None)
    ap.add_argument("--stop-mode", choices=["fixed", "atr"], default="fixed")
    ap.add_argument("--atr-mult", type=float, default=None)
    ap.add_argument("--regime-scaling", action="store_true")
    ap.add_argument("--min-signal", type=float, default=0.0)
    ap.add_argument("--compare-tuning", action="store_true",
                    help="compare train-window grid tuning vs frozen default across OOS windows")
    ap.add_argument("--compare-variants", action="store_true",
                    help="compare baseline vs O-14 (regime scaling) vs O-15 (ATR stop) vs combined")
    ap.add_argument("--keep-trades", action="store_true")
    ap.add_argument("--out", default="reports/o12_walk_forward.json")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args(argv)

    if args.demo:
        _demo()
        return

    t0 = time.time()
    prices, signals, market_regimes = _build_signals_and_prices(args)
    out = run_walk_forward(
        prices,
        signals,
        test_days=args.test_days,
        step_days=args.step_days,
        train_days=args.train_days,
        min_test_days=args.min_test_days,
        max_positions=args.max_positions,
        hold=args.hold,
        slippage_bp=args.slippage_bp,
        stop_loss_pct=args.stop_loss_pct,
        stop_mode=args.stop_mode,
        atr_stop_mult=args.atr_mult,
        use_regime_scaling=args.regime_scaling,
        market_regimes=market_regimes,
        min_signal=args.min_signal,
        compare_tuning=args.compare_tuning,
        compare_variants=args.compare_variants,
        keep_trades=args.keep_trades,
    )
    out["elapsed_s"] = round(time.time() - t0, 1)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)

    s = out["summary"]
    print(f"[wf] {s['n_windows']} windows | "
          f"positive_sharpe={s['positive_sharpe_windows']}/{s['n_windows']} ({s['positive_sharpe_pct']}%) | "
          f"sharpe>0.3={s['sharpe_above_03_windows']}/{s['n_windows']} ({s['sharpe_above_03_pct']}%) | "
          f"dd<30%={s['max_dd_below_30pct_windows']}/{s['n_windows']} ({s['max_dd_below_30pct_pct']}%)")
    print("[wf] verdict:", json.dumps(s["verdict"], ensure_ascii=False))
    if "tuning_comparison" in out:
        print("[wf] tuning_comparison:", json.dumps(out["tuning_comparison"], ensure_ascii=False))
    if "variant_comparison" in out:
        print("[wf] variant_comparison:", json.dumps(out["variant_comparison"], ensure_ascii=False))
    print(f"[wf] written -> {args.out}")


if __name__ == "__main__":
    main()
