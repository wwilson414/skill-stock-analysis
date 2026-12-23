"""Offline unit tests for O-12 rolling walk-forward evaluation harness."""
import pytest

import walk_forward as wf


def _make_bars(px0, drift, n=260):
    out = []
    px = px0
    for i in range(n):
        year = 2024 + (i // 252)
        rem = i % 252
        month = (rem // 21) + 1
        day = (rem % 21) + 1
        o = px * (1.0 + drift * 0.25)
        step = -abs(drift) * 1.4 if (i % 25 in (10, 11, 12, 13, 14, 15, 16, 17, 18)) else drift
        c = px * (1.0 + step)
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


def test_generate_walk_forward_windows_disjoint_train_and_test():
    dates = [f"2025-{(i // 22) + 1:02d}-{(i % 22) + 1:02d}" for i in range(240)]
    wins = wf.generate_walk_forward_windows(
        dates, test_days=60, step_days=30, train_days=60, min_test_days=30
    )
    assert len(wins) >= 4
    for w in wins:
        assert w["train_start"] < w["train_end"] < w["test_start"] < w["test_end"]
        assert w["test_days"] >= 30


def test_evaluate_slice_eliminates_pre_window_cash_dilution():
    bars = _make_bars(100.0, 0.008, n=200)
    prices = {"600519": bars}
    dates = [b["date"] for b in bars]
    signals = [
        {"date": dates[i], "code": "600519", "combo_signal": 1.2,
         "combo_weight": 1.0, "market": "cn_a", "phase": "uptrend_pullback"}
        for i in range(100, 180, 4)
    ]
    sliced = wf.evaluate_slice(
        prices, signals, dates[100], dates[199], max_positions=5, hold=10
    )
    assert sliced["n_signals"] == 20
    assert sliced["stats"]["coverage_pct"] == pytest.approx(20.0, abs=0.2)
    assert sliced["stats"]["total_ret"] > 0


def test_run_walk_forward_distributions_tuning_and_variants():
    prices = {
        "600519": _make_bars(1000.0, 0.006, 260),
        "AAPL": _make_bars(180.0, 0.007, 260),
    }
    dates = [b["date"] for b in prices["600519"]]
    signals = []
    for i in range(0, len(dates) - 20, 4):
        reg = "bear" if 60 <= i < 110 else "bull"
        signals.append({
            "date": dates[i], "code": "600519", "combo_signal": 1.1,
            "combo_weight": 1.0, "market": "cn_a", "phase": "uptrend_pullback",
            "market_regime": reg,
        })
        signals.append({
            "date": dates[i], "code": "AAPL", "combo_signal": 0.9,
            "combo_weight": 0.5, "market": "us", "phase": "range_swing",
            "market_regime": reg,
        })

    res = wf.run_walk_forward(
        prices, signals,
        test_days=60, step_days=30, train_days=60, min_test_days=30,
        max_positions=5, hold=10,
        compare_tuning=True, compare_variants=True,
    )
    summary = res["summary"]
    assert summary["n_windows"] >= 4
    assert summary["verdict"]["median_sharpe_above_0"] is True
    assert summary["verdict"]["worst_max_dd_below_30pct"] is True
    for m in wf.DIST_METRICS:
        assert m in summary["distributions"]
        assert summary["distributions"][m]["count"] >= 1

    assert "tuning_comparison" in res
    assert set(res["variant_comparison"]) == {
        "baseline_fixed", "o14_regime_scaling", "o15_atr_stop", "o14_o15_combined"
    }
    assert res["o15_atr_neighborhood"]["neighborhood_robust"] is True
