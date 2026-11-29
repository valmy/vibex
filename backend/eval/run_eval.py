"""CLI entry point for the VibeX evaluation harness.

Examples
--------
    # smoke test, no data files and no network:
    python -m eval.run_eval --strategy sma_cross --data synthetic

    # replay recorded VibeX decisions against real candles:
    python -m eval.run_eval --strategy recorded \
        --decisions decisions.jsonl --candles btcusdt-1h.csv

The recorded mode is the important one: it evaluates what the LLM actually
decided, using only information available at the time of each decision.
"""

from __future__ import annotations

import argparse
import bisect
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence

from .costs import CostModel
from .data import BARS_PER_YEAR, Candle, Snapshot, load_candles_csv, synthetic_candles
from .engine import DecisionFn, Signal, run_backtest, run_folds, signals_from_vibex
from .metrics import confidence_buckets, permutation_sharpe
from .split import make_folds


def build_strategy(
    name: str,
    candles: Sequence[Candle],
    capital: float,
    symbol: str,
    timeframe: str,
    decisions_path: str | None = None,
    seed: int = 20261129,
) -> DecisionFn:
    if name == "hold":
        return lambda snap: Signal(action="hold")

    if name == "buy_hold":
        return lambda snap: Signal(action="buy", allocation_usd=capital, leverage=1.0, confidence=100.0)

    if name == "sma_cross":
        def sma_cross(snap: Snapshot) -> Signal:
            from .data import features

            f = features(snap.candles)
            if not f or f["ema_20"] is None or f["ema_50"] is None:
                return Signal()
            side = 1 if f["ema_20"] > f["ema_50"] else -1
            return Signal(
                action="buy" if side > 0 else "sell",
                allocation_usd=capital * 0.20,
                leverage=1.0,
                confidence=min(95.0, 50 + abs(f["ema_20"] / f["ema_50"] - 1) * 2000),
                rationale="EMA20/EMA50 crossover baseline",
            )

        return sma_cross

    if name == "random":
        rng = random.Random(seed)

        def random_strategy(snap: Snapshot) -> Signal:
            action = rng.choice(["buy", "sell", "hold"])
            return Signal(
                action=action,
                allocation_usd=capital * 0.10 if action != "hold" else 0.0,
                confidence=float(rng.randint(40, 95)),
            )

        return random_strategy

    if name == "recorded":
        if not decisions_path:
            raise SystemExit("--decisions is required with --strategy recorded")
        rows, times = [], []
        path = Path(decisions_path)
        with path.open(encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise SystemExit(f"{path}:{lineno}: invalid JSON: {exc}")
                ts = payload.get("timestamp") or payload.get("time")
                if not ts:
                    raise SystemExit(f"{path}:{lineno}: missing timestamp")
                dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                rows.append((dt, signals_from_vibex(payload, symbol, capital)))
                times.append(dt)
        if not rows:
            raise SystemExit(f"{path}: no decision rows")
        rows.sort(key=lambda pair: pair[0])
        times.sort()

        def recorded(snap: Snapshot) -> Signal:
            # Last decision at or before this candle's close. Nothing from the
            # future can be returned, even if the JSONL was written later.
            pos = bisect.bisect_right(times, snap.candles[-1].time) - 1
            if pos < 0:
                return Signal()
            candidates = rows[pos][1]
            return candidates[0] if candidates else Signal()

        return recorded

    raise SystemExit(f"unknown strategy: {name}")


def evaluate(args: argparse.Namespace) -> dict:
    timeframe = args.timeframe
    if args.data == "synthetic":
        candles = synthetic_candles(bars=args.bars, seed=args.seed, timeframe=timeframe)
    else:
        candles = load_candles_csv(args.candles, timeframe=timeframe)
    if args.limit:
        candles = candles[-args.limit :]

    costs = CostModel(
        taker_fee_bps=args.fee_bps,
        base_slippage_bps=args.slippage_bps,
        impact_coeff=args.impact_coeff,
        funding_every_bars=args.funding_every,
        gas_usd_per_fill=args.gas_usd,
    )
    folds = make_folds(len(candles), n_folds=args.folds, horizon=args.horizon, min_train=args.min_train)
    decision_fn = build_strategy(
        args.strategy, candles, args.capital, args.symbol, timeframe, args.decisions, args.seed
    )

    fold_report = run_folds(
        candles,
        folds,
        decision_fn,
        costs,
        initial_capital=args.capital,
        max_hold_bars=args.max_hold_bars,
        symbol=args.symbol,
        timeframe=timeframe,
    )

    # A representative fold gives an equity curve and confidence calibration.
    rep = folds[0]
    rep_result = run_backtest(
        candles,
        rep.test_start,
        rep.test_end,
        decision_fn,
        costs,
        initial_capital=args.capital,
        max_hold_bars=args.max_hold_bars,
        symbol=args.symbol,
        timeframe=timeframe,
    )
    bpy = BARS_PER_YEAR.get(timeframe, 8760)
    report: dict = {
        "config": {
            "strategy": args.strategy,
            "data": args.data if args.data == "synthetic" else str(args.candles),
            "decisions": str(args.decisions) if args.decisions else None,
            "symbol": args.symbol,
            "timeframe": timeframe,
            "bars": len(candles),
            "seed": args.seed,
            "folds": [
                {
                    "fold": f.fold,
                    "train": [f.train_start, f.train_end],
                    "test": [f.test_start, f.test_end],
                    "embargo": [f.embargo_start, f.embargo_end],
                }
                for f in folds
            ],
            "cost_model": {
                "taker_fee_bps": costs.taker_fee_bps,
                "base_slippage_bps": costs.base_slippage_bps,
                "impact_coeff": costs.impact_coeff,
                "funding_every_bars": costs.funding_every_bars,
                "gas_usd_per_fill": costs.gas_usd_per_fill,
            },
        },
        "folds": fold_report,
        "representative_fold": {
            "summary": rep_result.summary(bpy),
            "confidence_buckets": confidence_buckets(rep_result.trades),
        },
    }

    if args.permutations:
        # Null test: shuffle the direction labels while keeping sizing, costs
        # and the same decision times. A wrapper supplies fixed sizing so a
        # shuffled 'buy' is actually executable.
        wrapper: DecisionFn = lambda snap: Signal(
            action="buy", allocation_usd=args.capital * 0.10, leverage=1.0, confidence=50.0
        )
        actions = []
        for i in rep.test_indices:
            sig = decision_fn(Snapshot(i, candles[: i + 1], args.symbol, timeframe))
            actions.append(sig.side)

        def run_labels(labels: Sequence[int]):
            return run_backtest(
                candles,
                rep.test_start,
                rep.test_end,
                wrapper,
                costs,
                initial_capital=args.capital,
                max_hold_bars=args.max_hold_bars,
                action_override=labels,
                symbol=args.symbol,
                timeframe=timeframe,
            )

        report["permutation_test"] = permutation_sharpe(
            run_labels, actions, n=args.permutations, seed=args.seed, bars_per_year=bpy
        )

    return report


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Purged walk-forward evaluation for VibeX decisions")
    p.add_argument("--strategy", default="sma_cross", choices=["hold", "buy_hold", "sma_cross", "random", "recorded"])
    p.add_argument("--data", default="synthetic", choices=["synthetic", "csv"])
    p.add_argument("--candles", default="", help="CSV path when --data csv")
    p.add_argument("--decisions", default="", help="JSONL of recorded VibeX decisions")
    p.add_argument("--symbol", default="BTCUSDT")
    p.add_argument("--timeframe", default="1h", choices=list(BARS_PER_YEAR))
    p.add_argument("--bars", type=int, default=2000)
    p.add_argument("--limit", type=int, default=0, help="use only the last N candles")
    p.add_argument("--seed", type=int, default=20261129)
    p.add_argument("--capital", type=float, default=10000.0)
    p.add_argument("--folds", type=int, default=4)
    p.add_argument("--horizon", type=int, default=24, help="purge/embargo in bars")
    p.add_argument("--min-train", type=int, default=200)
    p.add_argument("--max-hold-bars", type=int, default=24)
    p.add_argument("--fee-bps", type=float, default=4.0)
    p.add_argument("--slippage-bps", type=float, default=2.0)
    p.add_argument("--impact-coeff", type=float, default=0.01)
    p.add_argument("--funding-every", type=int, default=8)
    p.add_argument("--gas-usd", type=float, default=0.0)
    p.add_argument("--permutations", type=int, default=0)
    p.add_argument("--out", default="", help="directory for report.json and equity.csv")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.data == "csv" and not args.candles:
        raise SystemExit("--candles is required with --data csv")
    report = evaluate(args)
    print(json.dumps(report, indent=2, default=str))
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
