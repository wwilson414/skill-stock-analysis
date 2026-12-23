#!/usr/bin/env python3
"""P4-4 paper_trader.py unit tests.

Covers the execution-realistic daily loop: T+1 entry, limit-up/down handling,
position sizing by combo_weight, hold-period exits, cost application, and
the performance-metric calculations (Sharpe / max_dd / hit_rate).
"""

import math
import sys
import os
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir, "references"))

from paper_trader import (PaperTrader, _limit_threshold_pct, _max_dd,
                          _profit_factor, _std)
from risk_monitor import RiskMonitor


# ---------------------------------------------------------------------------
# fixtures: synthetic price bars
# ---------------------------------------------------------------------------

def _bars(n, start=100.0, drift=0.005, seed=42):
    """Deterministic upward-drifting close series with matching open."""
    import random
    rng = random.Random(seed)
    out = []
    p = start
    for i in range(n):
        p *= (1.0 + drift)
        noise = rng.uniform(-0.005, 0.005)
        o = p * (1.0 + noise)
        c = p * (1.0 - noise)
        out.append({"date": f"2026-01-{i + 1:02d}" if i < 22 else
                            f"2026-02-{i - 21:02d}" if i < 50 else
                            f"2026-03-{i - 49:02d}",
                    "open": round(o, 4), "close": round(c, 4)})
    return out


def _signal(date, code="AAPL", combo_signal=0.9, combo_weight=1.0,
            market="us", phase="uptrend_pullback"):
    return {"date": date, "code": code, "combo_signal": combo_signal,
            "combo_weight": combo_weight, "market": market, "phase": phase}


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------

class TestLimitThreshold:
    def test_star_20pct(self):
        assert _limit_threshold_pct("300001") == 20.0

    def test_main_10pct(self):
        assert _limit_threshold_pct("000333") == 10.0

    def test_bse_30pct(self):
        assert _limit_threshold_pct("830000") == 30.0


class TestBasicReplay:
    def test_uptrend_profits(self):
        """Uptrending bars + long signal must produce positive return."""
        bars = _bars(60, drift=0.01)
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-02", code="AAPL", combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 1
        assert stats["n_trades"] == 1
        assert stats["total_ret"] > 0
        assert stats["hit_rate"] == 100.0

    def test_gate_blocked_ignored(self):
        """Signals with combo_signal=None are skipped."""
        bars = _bars(30)
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-02", combo_signal=None)]
        t = PaperTrader(prices, max_positions=5, hold=10)
        stats = t.replay(sigs)
        assert stats["entries"] == 0
        assert stats["n_trades"] == 0

    def test_no_signals(self):
        bars = _bars(30)
        t = PaperTrader({"AAPL": bars}, max_positions=5, hold=10)
        stats = t.replay([])
        assert stats["entries"] == 0
        assert stats["total_ret"] == 0.0
        assert stats["hit_rate"] is None


class TestTPlusOne:
    def test_entry_fills_next_day(self):
        """Signal on day t fills at day t+1 open (T+1)."""
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 110.0, "close": 110.0},
                {"date": "2026-01-03", "open": 120.0, "close": 120.0},
                {"date": "2026-01-04", "open": 130.0, "close": 130.0}]
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-01", code="AAPL", combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=2, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 1
        trade = stats["trades"][0]
        assert trade["entry_px"] == 110.0
        assert trade["entry_date"] == "2026-01-02"


class TestLimitUpSkip:
    def test_limit_up_skips_entry(self):
        """Entry skipped when open >= prev_close * (1 + th/100 - SEAL_BUFFER)."""
        # threshold = 100 * (1 + 0.10 - 0.002) = 109.8
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 109.9, "close": 109.9},
                {"date": "2026-01-03", "open": 110.0, "close": 110.0}]
        prices = {"000333": bars}
        sigs = [_signal("2026-01-01", code="000333", market="cn_a",
                        combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=2, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 0
        assert stats["skipped_limit_up"] == 1

    def test_normal_open_fills(self):
        """Entry fills when open is below the limit-up seal."""
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 105.0, "close": 105.0},
                {"date": "2026-01-03", "open": 110.0, "close": 110.0}]
        prices = {"000333": bars}
        sigs = [_signal("2026-01-01", code="000333", market="cn_a",
                        combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=2, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 1
        assert stats["skipped_limit_up"] == 0


class TestLimitDownRoll:
    def test_limit_down_rolls_exit(self):
        """Exit rolls forward when close <= last_close * (1 - th/100 + SEAL_BUFFER)."""
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 100.0, "close": 100.0},
                {"date": "2026-01-03", "open": 90.0, "close": 90.0},
                {"date": "2026-01-04", "open": 81.0, "close": 81.0},
                {"date": "2026-01-05", "open": 100.0, "close": 100.0}]
        prices = {"000333": bars}
        sigs = [_signal("2026-01-01", code="000333", market="cn_a",
                        combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=1, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 1
        assert stats["exit_delayed"] >= 1
        assert stats["trades"][0]["rolls"] >= 1


class TestPositionSizing:
    def test_combo_weight_scales_alloc(self):
        """alloc = (1/max_positions) * combo_weight — lower weight, smaller ret."""
        bars_a = [{"date": f"2026-01-{i + 1:02d}" if i < 22 else
                            f"2026-02-{i - 21:02d}",
                   "open": 100.0, "close": 100.0} for i in range(30)]
        bars_b = [{"date": f"2026-01-{i + 1:02d}" if i < 22 else
                            f"2026-02-{i - 21:02d}",
                   "open": 100.0, "close": 100.0} for i in range(30)]
        sigs_a = [_signal("2026-01-02", code="AAPL", combo_weight=0.5)]
        sigs_b = [_signal("2026-01-02", code="AAPL", combo_weight=1.0)]
        t_half = PaperTrader({"AAPL": bars_a}, max_positions=4, hold=10,
                             slippage_bp=0.0, use_risk=False)
        t_full = PaperTrader({"AAPL": bars_b}, max_positions=4, hold=10,
                             slippage_bp=0.0, use_risk=False)
        s_half = t_half.replay(sigs_a)
        s_full = t_full.replay(sigs_b)
        # Both have zero PnL (flat prices, no costs); weight difference shows
        # in the trade record
        assert s_full["trades"][0]["weight"] == 1.0
        assert s_half["trades"][0]["weight"] == 0.5


class TestMaxPositions:
    def test_respects_max_positions(self):
        """Never hold more than max_positions simultaneously."""
        prices = {f"S{i:02d}": _bars(30, drift=0.001, seed=i) for i in range(5)}
        sigs = [_signal("2026-01-02", code=f"S{i:02d}", combo_signal=0.9 - i * 0.01)
                for i in range(5)]
        t = PaperTrader(prices, max_positions=3, hold=20, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] <= 3


class TestHoldPeriod:
    def test_exits_after_hold_days(self):
        """Position exits at close of day entry_idx + hold."""
        bars = [{"date": f"2026-01-{i + 1:02d}", "open": 100.0 + i, "close": 100.0 + i}
                for i in range(20)]
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-01", code="AAPL", combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=5, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 1
        # entry at day 2 (T+1), exit due at day 2+5=7
        assert stats["trades"][0]["exit_date"] == "2026-01-07"


class TestCosts:
    def test_slippage_reduces_return(self):
        """Positive slippage reduces return vs zero-slippage baseline."""
        bars_a = _bars(30, drift=0.005)
        bars_b = _bars(30, drift=0.005)
        sigs = [_signal("2026-01-02", code="AAPL", combo_weight=1.0, market="us")]
        t0 = PaperTrader({"AAPL": bars_a}, max_positions=5, hold=10, slippage_bp=0.0)
        t10 = PaperTrader({"AAPL": bars_b}, max_positions=5, hold=10, slippage_bp=10.0)
        s0 = t0.replay(sigs)
        s10 = t10.replay(sigs)
        assert s10["total_ret"] < s0["total_ret"]


class TestPerformanceMetrics:
    def test_max_dd_basic(self):
        eq = [100, 110, 105, 115, 90, 100]
        assert _max_dd(eq) == pytest.approx(1 - 90 / 115, abs=1e-9)

    def test_max_dd_empty(self):
        assert _max_dd([]) == 0.0

    def test_max_dd_monotonic(self):
        assert _max_dd([100, 101, 102]) == 0.0

    def test_std_basic(self):
        assert _std([1, 2, 3, 4, 5]) == pytest.approx(math.sqrt(2.5), abs=1e-9)

    def test_std_single(self):
        assert _std([42.0]) == 0.0

    def test_sharpe_zero_vol(self):
        """Zero-vol equity curve -> sharpe 0 (not NaN/inf)."""
        t = PaperTrader({"AAPL": []}, max_positions=5, hold=5, slippage_bp=0.0)
        perf = t._performance([1.0, 1.0, 1.0, 1.0], [])
        assert perf["sharpe"] == 0.0
        assert perf["annual_vol"] == 0.0
        assert not math.isnan(perf["sharpe"])
class TestProfitFactor:
    def test_avg_win_over_avg_loss(self):
        assert _profit_factor([10.0, -5.0]) == pytest.approx(2.0)
        assert _profit_factor([5.0, 15.0, -10.0]) == pytest.approx(1.0)
        assert _profit_factor([5.0, 25.0, -10.0]) == pytest.approx(1.5)

    def test_no_losses_none(self):
        assert _profit_factor([1.0, 2.0, 3.0]) is None

    def test_no_wins_zero(self):
        assert _profit_factor([-1.0, -2.0]) == 0.0

    def test_empty_none(self):
        assert _profit_factor([]) is None

    def test_exact_break_even_loses_zero(self):
        # zero losses -> undefined (None), keeps gate conservative
        assert _profit_factor([0.0, 5.0]) is None


class TestRiskIntegration:
    def _flat_bars(self, n=30, px0=100.0, drift=0.0):
        out = []
        p = px0
        for i in range(n):
            if i > 0:
                p = px0 * (1.0 + drift * i)
            out.append({"date": f"2026-01-{i + 1:02d}" if i < 22 else
                               f"2026-02-{i - 21:02d}",
                        "open": p, "close": p})
        return out

    def test_stop_loss_triggers_exit(self):
        """Position losing >8% is force-closed with exit_reason=stop_loss."""
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 100.0, "close": 100.0},
                {"date": "2026-01-03", "open": 95.0, "close": 95.0},
                {"date": "2026-01-04", "open": 88.0, "close": 88.0},
                {"date": "2026-01-05", "open": 90.0, "close": 90.0}]
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-01", code="AAPL", combo_weight=1.0)]
        # hold=10 means normal exit never happens before stop-loss fires;
        # entry on 01-02 at open 100, stop-loss level = 92
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["stop_loss_trades"] >= 1
        assert any(x["exit_reason"] == "stop_loss" for x in stats["trades"])

    def test_no_stop_loss_without_drop(self):
        """Flat/rising prices never trigger stop-loss."""
        bars = self._flat_bars(30, drift=0.0)
        prices = {"AAPL": bars}
        sigs = [_signal("2026-01-02", code="AAPL", combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["stop_loss_trades"] == 0


    def test_risk_blocked_when_over_phase_limit(self):
        """4th same-phase entry blocked by the 60% per-phase cap."""
        bars = self._flat_bars(60, drift=0.0)
        prices = {f"S{i}": bars for i in range(4)}
        # 3 uptrend entries x 20% = 60% (cap); the 4th is blocked
        sigs = [_signal("2026-01-02", code=f"S{i}", combo_weight=1.0,
                        combo_signal=0.9 - i * 0.01) for i in range(4)]
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["entries"] == 3
        assert stats["risk_blocked"] == 1

    def test_circuit_breaker_liquidates_all(self):
        """Portfolio -15% from peak closes all positions on the day."""
        bars = [{"date": "2026-01-01", "open": 100.0, "close": 100.0},
                {"date": "2026-01-02", "open": 100.0, "close": 100.0},
                {"date": "2026-01-03", "open": 100.0, "close": 100.0},
                {"date": "2026-01-04", "open": 70.0, "close": 70.0},  # -30%
                {"date": "2026-01-05", "open": 70.0, "close": 70.0}]
        prices = {f"S{i}": bars for i in range(3)}
        sigs = [_signal("2026-01-01", code=f"S{i}", combo_weight=1.0,
                        combo_signal=0.9 - i * 0.01) for i in range(3)]
        # 3 x 20% = 60% invested (phase cap); -30% price drop -> equity dd
        # ~18% > 15% -> circuit breaker liquidates all on 01-04
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0)
        stats = t.replay(sigs)
        assert stats["circuit_breakers"] >= 1
        assert stats["n_positions_open"] == 0
        assert any(x["exit_reason"] == "circuit_breaker" for x in stats["trades"])

    def test_coverage_pct_computed(self):
        """coverage_pct = signal days / trading days."""
        bars = self._flat_bars(10, drift=0.0)
        t = PaperTrader({"AAPL": bars}, max_positions=5, hold=5, slippage_bp=0.0)
        stats = t.replay([_signal("2026-01-01", code="AAPL")])
        assert stats["coverage_pct"] == pytest.approx(10.0)  # 1 signal day / 10 days

    def test_risk_off_reproduces_legacy(self):
        """use_risk=False does not add risk stats."""
        bars = self._flat_bars(30, drift=0.0)
        prices = {"S1": bars, "S2": bars}
        sigs = [_signal("2026-01-02", code="S1", combo_weight=1.0),
                _signal("2026-01-02", code="S2", combo_weight=1.0)]
        t = PaperTrader(prices, max_positions=5, hold=10, slippage_bp=0.0,
                        use_risk=False)
        stats = t.replay(sigs)
        assert stats["entries"] == 2
        assert stats.get("risk_blocked", 0) == 0


class TestO14AndO15PaperTrader:
    def test_o14_regime_scaling_reduces_bear_allocation(self):
        bars = [
            {"date": "2026-01-01", "open": 100.0, "close": 100.0},
            {"date": "2026-01-02", "open": 100.0, "close": 100.0},
            {"date": "2026-01-03", "open": 110.0, "close": 110.0},
            {"date": "2026-01-04", "open": 110.0, "close": 110.0},
        ]
        sig_bear = [{
            "date": "2026-01-01", "code": "AAPL", "combo_signal": 1.0,
            "combo_weight": 1.0, "market": "us", "phase": "uptrend_pullback",
            "market_regime": "bear",
        }]
        t_off = PaperTrader({"AAPL": bars}, max_positions=5, hold=2,
                            slippage_bp=0.0, use_regime_scaling=False)
        t_on = PaperTrader({"AAPL": bars}, max_positions=5, hold=2,
                           slippage_bp=0.0, use_regime_scaling=True)
        s_off = t_off.replay(sig_bear)
        s_on = t_on.replay(sig_bear)
        assert s_off["trades"][0]["weight"] == pytest.approx(1.0)
        assert s_on["trades"][0]["weight"] == pytest.approx(0.5)
        assert s_on["trades"][0]["market_regime"] == "bear"
        assert s_on["trades"][0]["regime_multiplier"] == pytest.approx(0.5)

    def test_o15_atr_stop_avoids_premature_whipsaw_on_volatile_stock(self):
        from paper_trader import evaluate_atr_neighborhood
        bars = [
            {"date": "2026-01-01", "open": 100.0, "close": 100.0, "high": 102.0, "low": 98.0},
            {"date": "2026-01-02", "open": 100.0, "close": 96.0, "high": 101.0, "low": 95.5},
            {"date": "2026-01-03", "open": 96.0, "close": 91.5, "high": 97.0, "low": 91.0},
            {"date": "2026-01-04", "open": 92.0, "close": 91.0, "high": 93.0, "low": 91.5},
            {"date": "2026-01-05", "open": 91.0, "close": 115.0, "high": 116.0, "low": 91.0},
            {"date": "2026-01-06", "open": 115.0, "close": 118.0, "high": 119.0, "low": 114.0},
        ]
        sigs = [_signal("2026-01-01", code="NVDA", combo_weight=1.0, market="us")]
        t_fixed = PaperTrader({"NVDA": bars}, max_positions=5, hold=4,
                              slippage_bp=0.0, stop_mode="fixed")
        t_atr = PaperTrader({"NVDA": bars}, max_positions=5, hold=4,
                            slippage_bp=0.0, stop_mode="atr", atr_stop_mult=2.5)
        s_fixed = t_fixed.replay(sigs)
        s_atr = t_atr.replay(sigs)

        assert s_fixed["stop_loss_trades"] == 1
        assert s_fixed["total_ret"] < 0
        assert s_atr["stop_loss_trades"] == 0
        assert s_atr["total_ret"] > 0
        assert s_atr["trades"][0]["stop_pct"] > 0.085

        nb = evaluate_atr_neighborhood({"NVDA": bars}, sigs, mults=(2.0, 2.5, 3.0),
                                       max_positions=5, hold=4, slippage_bp=0.0)
        assert "baseline_fixed" in nb
        assert len(nb["atr_neighborhood"]) == 3


