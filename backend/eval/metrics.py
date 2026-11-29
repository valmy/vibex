"""Performance statistics for the evaluation harness.

Keep these intentionally simple and transparent. A metric you cannot recompute
in twenty lines is a metric you cannot trust when the backtest looks good.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

from .costs import CostLedger


@dataclass
class Trade:
    entry_index: int
    exit_index: int
    side: int
    margin: float
    notional: float
    entry_price: float
    exit_price: float
    pnl: float
    confidence: float
    exit_reason: str


@dataclass
class BacktestResult:
    equity: list[float] = field(default_factory=list)
    trades: list[Trade] = field(default_factory=list)
    costs: CostLedger = field(default_factory=CostLedger)
    bars_exposed: int = 0
    initial_capital: float = 0.0
    buy_hold_equity: list[float] = field(default_factory=list)
    decisions_seen: int = 0
    signals_taken: int = 0

    def summary(self, bars_per_year: int = 8760) -> dict[str, object]:
        eq = self.equity
        if len(eq) < 2:
            return {"error": "need at least two equity observations"}

        rets = [eq[i] / eq[i - 1] - 1 for i in range(1, len(eq)) if eq[i - 1] > 0]
        total = eq[-1] / eq[0] - 1 if eq[0] > 0 else 0.0
        years = len(eq) / bars_per_year
        cagr = (eq[-1] / eq[0]) ** (1 / years) - 1 if years > 0 and eq[0] > 0 else 0.0

        mean = sum(rets) / len(rets) if rets else 0.0
        sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1))
        downside = [r for r in rets if r < 0]
        dsd = math.sqrt(sum(r * r for r in downside) / len(downside)) if downside else 0.0
        sharpe = mean / sd * math.sqrt(bars_per_year) if sd > 0 else 0.0
        sortino = mean / dsd * math.sqrt(bars_per_year) if dsd > 0 else 0.0

        peak, max_dd = eq[0], 0.0
        for value in eq:
            peak = max(peak, value)
            if peak > 0:
                max_dd = min(max_dd, value / peak - 1)
        calmar = cagr / abs(max_dd) if max_dd < 0 else 0.0

        wins = [t for t in self.trades if t.pnl > 0]
        losses = [t for t in self.trades if t.pnl <= 0]
        gross_profit = sum(t.pnl for t in wins)
        gross_loss = abs(sum(t.pnl for t in losses))
        pf = gross_profit / gross_loss if gross_loss > 0 else float("inf") if gross_profit > 0 else 0.0

        bh = self.buy_hold_equity
        bh_total = bh[-1] / bh[0] - 1 if len(bh) > 1 and bh[0] > 0 else 0.0
        confidence = [t.confidence for t in self.trades]
        brier = (
            sum((c / 100 - (1 if t.pnl > 0 else 0)) ** 2 for c, t in zip(confidence, self.trades))
            / len(self.trades)
            if self.trades
            else None
        )

        return {
            "bars": len(eq),
            "initial_capital": round(self.initial_capital, 2),
            "final_equity": round(eq[-1], 2),
            "total_return_pct": round(total * 100, 3),
            "cagr_pct": round(cagr * 100, 3),
            "sharpe": round(sharpe, 3),
            "sortino": round(sortino, 3),
            "max_drawdown_pct": round(max_dd * 100, 3),
            "calmar": round(calmar, 3),
            "trades": len(self.trades),
            "win_rate_pct": round(100 * len(wins) / len(self.trades), 2) if self.trades else 0.0,
            "profit_factor": round(pf, 3) if math.isfinite(pf) else "inf",
            "expectancy_usd": round(sum(t.pnl for t in self.trades) / len(self.trades), 2)
            if self.trades
            else 0.0,
            "exposure_pct": round(100 * self.bars_exposed / len(eq), 2),
            "buy_hold_return_pct": round(bh_total * 100, 3),
            "excess_return_pct": round((total - bh_total) * 100, 3),
            "confidence_brier": round(brier, 4) if brier is not None else None,
            "decisions_seen": self.decisions_seen,
            "signals_taken": self.signals_taken,
            "costs": self.costs.as_dict(),
        }


def confidence_buckets(trades: Sequence[Trade], bounds: Sequence[int] = (0, 40, 60, 80, 101)) -> dict:
    """Realized hit rate by stated confidence band. A calibrated LLM is monotone here."""
    out: dict[str, dict[str, float | int]] = {}
    for lo, hi in zip(bounds, bounds[1:]):
        bucket = [t for t in trades if lo <= t.confidence < hi]
        label = f"{lo}-{hi - 1}"
        out[label] = {
            "n": len(bucket),
            "hit_rate_pct": round(100 * sum(1 for t in bucket if t.pnl > 0) / len(bucket), 2)
            if bucket
            else 0.0,
            "mean_pnl": round(sum(t.pnl for t in bucket) / len(bucket), 2) if bucket else 0.0,
        }
    return out


def permutation_sharpe(
    run_fn,
    actions: Sequence[int],
    n: int = 100,
    seed: int = 7,
    bars_per_year: int = 8760,
) -> dict[str, float | int]:
    """Null distribution: shuffle the direction labels, keep the cost model.

    If the observed Sharpe sits inside this distribution, the 'edge' is noise
    under this test. ``run_fn(actions)`` must return a BacktestResult.
    """
    import random

    observed = run_fn(list(actions)).summary(bars_per_year)["sharpe"]
    rng = random.Random(seed)
    null: list[float] = []
    for _ in range(n):
        shuffled = list(actions)
        rng.shuffle(shuffled)
        null.append(float(run_fn(shuffled).summary(bars_per_year)["sharpe"]))
    null.sort()
    if not null:
        return {"observed": observed, "n": 0}
    return {
        "observed": round(float(observed), 3),
        "n": n,
        "null_median": round(null[len(null) // 2], 3),
        "null_p95": round(null[min(len(null) - 1, int(0.95 * len(null)))], 3),
        "empirical_p_one_sided": round(sum(1 for s in null if s >= observed) / len(null), 4),
    }
