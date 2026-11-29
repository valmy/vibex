"""Tests for the evaluation harness.

Run with either pytest or plain unittest - no app dependencies required:
    cd backend && python3 -m unittest tests.unit.test_eval_harness -v
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from eval.costs import CostModel
from eval.data import Candle, Snapshot, synthetic_candles
from eval.engine import Signal, run_backtest, signals_from_vibex
from eval.metrics import permutation_sharpe
from eval.split import make_folds, validate_folds


def bars(n: int, price: float = 100.0, step: float = 1.0) -> list[Candle]:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    out = []
    for i in range(n):
        o = price + step * i
        out.append(
            Candle(
                time=start + timedelta(hours=i),
                open=o,
                high=o + 1,
                low=o - 1,
                close=o + 0.5,
                volume=1000.0,
            )
        )
    return out


class SplitTests(unittest.TestCase):
    def test_purge_and_embargo(self):
        folds = make_folds(1000, n_folds=4, horizon=24, min_train=200)
        self.assertEqual(len(folds), 4)
        validate_folds(folds, 24)
        for f in folds:
            self.assertLessEqual(f.train_end, f.test_start - 24)
            self.assertEqual(f.embargo_start, f.test_end)

    def test_impossible_geometry_raises(self):
        with self.assertRaises(ValueError):
            make_folds(100, n_folds=4, horizon=24, min_train=200)


class CausalityTests(unittest.TestCase):
    def test_snapshot_never_contains_future_bars(self):
        data = bars(300)
        seen = []

        def strategy(snap: Snapshot) -> Signal:
            seen.append((snap.index, len(snap.candles), snap.candles[-1].time))
            return Signal()

        run_backtest(data, 200, 250, strategy, CostModel(), max_hold_bars=5)
        self.assertTrue(seen)
        for index, length, last_time in seen:
            self.assertEqual(length, index + 1)
            self.assertEqual(last_time, data[index].time)

    def test_fill_happens_at_next_bar_open(self):
        data = bars(300)
        no_costs = CostModel(taker_fee_bps=0, base_slippage_bps=0, impact_coeff=0, funding_every_bars=0)
        result = run_backtest(
            data,
            100,
            120,
            lambda snap: Signal(action="buy", allocation_usd=1000, leverage=1, confidence=50),
            no_costs,
            max_hold_bars=100,
        )
        self.assertEqual(result.trades[0].entry_price, data[101].open)

    def test_linear_market_pnl(self):
        data = bars(300, step=1.0)
        no_costs = CostModel(taker_fee_bps=0, base_slippage_bps=0, impact_coeff=0, funding_every_bars=0)
        result = run_backtest(
            data,
            100,
            120,
            lambda snap: Signal(action="buy", allocation_usd=1000, leverage=1, confidence=50),
            no_costs,
            max_hold_bars=100,
        )
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, "end_of_test")
        self.assertAlmostEqual(trade.pnl, 1000 * (data[119].close - data[101].open) / data[101].open, places=6)


class CostTests(unittest.TestCase):
    def test_costs_reduce_equity(self):
        data = synthetic_candles(600, seed=3)
        fn = lambda snap: Signal(action="buy", allocation_usd=1000, leverage=1, confidence=60)
        cheap = run_backtest(
            data, 300, 500, fn, CostModel(0, 0, 0, 0, 0), max_hold_bars=20
        )
        pricey = run_backtest(
            data, 300, 500, fn, CostModel(20, 8, 0.05, 8, 1.0), max_hold_bars=20
        )
        self.assertLess(pricey.equity[-1], cheap.equity[-1])
        self.assertGreater(pricey.costs.as_dict()["total_usd"], 0)

    def test_liquidation_caps_loss_at_margin(self):
        data = bars(300)
        costly = CostModel(0, 0, 0, 0, 0)
        result = run_backtest(
            data,
            100,
            130,
            lambda snap: Signal(action="sell", allocation_usd=1000, leverage=20, confidence=70),
            costly,
            max_hold_bars=100,
        )
        self.assertTrue(any(t.exit_reason == "liquidation" for t in result.trades))
        self.assertGreaterEqual(min(t.pnl for t in result.trades), -1000.0)


class AdapterTests(unittest.TestCase):
    def test_vibex_recorded_shape(self):
        payload = {
            "timestamp": "2026-01-01T00:00:00+00:00",
            "asset_decisions": [
                {
                    "asset": "BTCUSDT",
                    "action": "buy",
                    "allocation_usd": 250.0,
                    "leverage": 2.0,
                    "confidence": 73.0,
                    "tp_price": 110.0,
                    "sl_price": 95.0,
                    "rationale": "trend",
                },
                {"asset": "ETHUSDT", "action": "sell", "allocation_usd": 100},
            ],
        }
        sigs = signals_from_vibex(payload, "BTCUSDT", 10_000)
        self.assertEqual(len(sigs), 1)
        self.assertEqual(sigs[0].action, "buy")
        self.assertEqual(sigs[0].allocation_usd, 250.0)
        self.assertEqual(sigs[0].leverage, 2.0)

    def test_close_position_maps_to_flat(self):
        payload = {"asset_decisions": [{"asset": "BTCUSDT", "action": "close_position", "allocation_usd": 0}]}
        self.assertEqual(signals_from_vibex(payload, "BTCUSDT", 10_000)[0].side, 0)


class StatisticsTests(unittest.TestCase):
    def test_determinism(self):
        data = synthetic_candles(500, seed=11)
        folds = make_folds(len(data), n_folds=3, horizon=12, min_train=150)
        fn = lambda snap: Signal(action="buy", allocation_usd=500, leverage=1, confidence=50)
        a = run_backtest(data, folds[0].test_start, folds[0].test_end, fn, CostModel())
        b = run_backtest(data, folds[0].test_start, folds[0].test_end, fn, CostModel())
        self.assertEqual(a.equity, b.equity)

    def test_permutation_returns_probability(self):
        data = synthetic_candles(400, seed=5)
        fn = lambda snap: Signal(action="buy", allocation_usd=500, leverage=1, confidence=50)
        out = permutation_sharpe(
            lambda labels: run_backtest(data, 200, 300, fn, CostModel(), action_override=labels),
            [1] * 10,
            n=10,
        )
        self.assertGreaterEqual(out["empirical_p_one_sided"], 0.0)
        self.assertLessEqual(out["empirical_p_one_sided"], 1.0)


if __name__ == "__main__":
    unittest.main()
