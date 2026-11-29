"""Event-driven simulator with strict causal ordering.

Order of events at bar i:
    1. check stop / target / liquidation / time exit on bar i
    2. settle funding for bar i
    3. mark equity at bar i's close
    4. ask the decision function, passing ONLY candles[: i + 1]
    5. if flat and the signal is an entry, fill at bar i+1's OPEN with costs

That next-open fill is the single most common place a backtest cheats. It is
enforced here: a signal computed from bar i's close can never trade at bar i's
close.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from .costs import CostLedger, CostModel
from .data import BARS_PER_YEAR, Candle, Snapshot
from .metrics import BacktestResult, Trade
from .split import Fold

DecisionFn = Callable[[Snapshot], "Signal"]


def _bars_per_year(timeframe: str) -> int:
    return BARS_PER_YEAR.get(timeframe, 8760)


@dataclass(frozen=True)
class Signal:
    action: str = "hold"  # buy | sell | hold | close
    allocation_usd: float = 0.0  # margin, not notional
    leverage: float = 1.0
    confidence: float = 0.0  # 0..100
    tp_price: Optional[float] = None
    sl_price: Optional[float] = None
    rationale: str = ""

    @property
    def side(self) -> int:
        return {"buy": 1, "sell": -1}.get(self.action, 0)


def signals_from_vibex(
    payload: dict, symbol: str, capital: float, default_leverage: float = 1.0
) -> list[Signal]:
    """Adapt a recorded VibeX decision row to harness signals.

    Accepts the DB shape (``asset_decisions``) or the canonical schema shape
    (``decisions``), plus the legacy single-asset ``action``/``symbol`` shape.
    Feed this your exported decisions JSONL to replay what the LLM actually
    said, rather than what you wish it had said. Allocation is in dollars; if a
    row carries ``allocation_pct`` (0-1) instead, that is converted explicitly
    rather than guessed from the magnitude of ``allocation_usd``.
    """
    raw = payload.get("asset_decisions") or payload.get("decisions")
    if raw is None and payload.get("action"):
        raw = [
            {
                "asset": payload.get("symbol", symbol),
                "action": payload.get("action"),
                "allocation_usd": payload.get("allocation_usd", 0.0),
                "tp_price": payload.get("tp_price"),
                "sl_price": payload.get("sl_price"),
                "confidence": payload.get("confidence", 0.0),
                "rationale": payload.get("rationale", ""),
            }
        ]
    raw = raw or []
    out = []
    for item in raw:
        if str(item.get("asset", symbol)).upper() != symbol.upper():
            continue
        action = str(item.get("action", "hold")).lower()
        if action not in {"buy", "sell", "hold", "close_position", "adjust_position"}:
            action = "hold"
        if action in {"close_position", "adjust_position"}:
            action = "hold"
        fraction = item.get("allocation_pct", item.get("allocation_fraction"))
        allocation = float(fraction) * capital if fraction is not None else float(
            item.get("allocation_usd") or 0.0
        )
        out.append(
            Signal(
                action=action,
                allocation_usd=allocation,
                leverage=float(item.get("leverage") or default_leverage),
                confidence=float(item.get("confidence") or 0.0),
                tp_price=item.get("tp_price"),
                sl_price=item.get("sl_price"),
                rationale=str(item.get("rationale") or ""),
            )
        )
    return out or [Signal()]


def run_backtest(
    candles: Sequence[Candle],
    start: int,
    end: int,
    decision_fn: DecisionFn,
    costs: CostModel,
    initial_capital: float = 10_000.0,
    max_hold_bars: int = 24,
    action_override: Optional[Sequence[int]] = None,
    symbol: str = "",
    timeframe: str = "1h",
) -> BacktestResult:
    """Simulate one contiguous test segment. Fresh capital per call."""
    if end > len(candles):
        raise ValueError("end exceeds candle count")
    cash = initial_capital
    position: Optional[dict] = None
    result = BacktestResult(initial_capital=initial_capital)
    ledger = result.costs

    bh_entry, bh_fee, bh_qty = None, 0.0, 0.0
    decision_count = 0

    for i in range(start, end):
        bar = candles[i]

        # --- 1. exits -----------------------------------------------------
        if position is not None:
            exit_price, reason = _check_exit(
                bar, position, i, max_hold_bars, costs.maintenance_margin_rate
            )
            if exit_price is not None:
                pnl, exit_fee = _settle_exit(bar, position, exit_price, costs, candles[: i + 1])
                cash += pnl - exit_fee
                ledger.fees += exit_fee
                ledger.gas += costs.gas_usd_per_fill
                result.trades.append(
                    Trade(
                        entry_index=position["entry_index"],
                        exit_index=i,
                        side=position["side"],
                        margin=position["margin"],
                        notional=position["notional"],
                        entry_price=position["entry_price"],
                        exit_price=exit_price,
                        pnl=pnl
                        - exit_fee
                        - position["entry_fee"]
                        - position["entry_gas"]
                        - costs.gas_usd_per_fill,
                        confidence=position["confidence"],
                        exit_reason=reason,
                    )
                )
                position = None

        # --- 2. funding ----------------------------------------------------
        if (
            position is not None
            and costs.funding_every_bars
            and (i + 1) % costs.funding_every_bars == 0
        ):
            flow = costs.funding(position["notional"], bar.funding_rate, position["side"])
            cash -= flow
            ledger.funding += flow

        # --- 3. mark to market --------------------------------------------
        unreal = 0.0
        if position is not None:
            qty = position["notional"] / position["entry_price"]
            unreal = position["side"] * qty * (bar.close - position["entry_price"])
            result.bars_exposed += 1
        result.equity.append(cash + unreal)

        # --- benchmark: same fee/slippage, bought at the first next open ---
        if bh_entry is None and i + 1 < len(candles):
            adv = costs.median_adv(list(candles[: i + 1]))
            slip = costs.slippage_bps(initial_capital, adv) / 10000.0
            bh_entry = candles[i + 1].open * (1 + slip)
            bh_fee = costs.fee(initial_capital)
            bh_qty = initial_capital / bh_entry
            ledger.fees += 0.0  # benchmark cost is reported separately below
        if bh_entry is not None:
            bh_mark = bh_qty * bar.close - bh_fee
            if i == end - 1:
                bh_mark -= costs.fee(bh_qty * bar.close)
            result.buy_hold_equity.append(bh_mark)
        else:
            result.buy_hold_equity.append(initial_capital)

        # --- 4. decision (causal) ------------------------------------------
        if i + 1 >= len(candles):
            continue
        snap = Snapshot(index=i, candles=candles[: i + 1], symbol=symbol, timeframe=timeframe)
        signal = decision_fn(snap)
        result.decisions_seen += 1

        side = signal.side
        if action_override is not None and decision_count < len(action_override):
            side = int(action_override[decision_count])
        decision_count += 1

        # --- 5. fill at NEXT bar's open ------------------------------------
        if side == 0 or position is not None:
            continue
        margin = min(max(signal.allocation_usd, 0.0), max(cash, 0.0))
        if margin < 1.0:
            continue
        leverage = min(max(signal.leverage, 1.0), 20.0)
        notional = margin * leverage
        adv = costs.median_adv(list(candles[: i + 1]))
        slip_bps = costs.slippage_bps(notional, adv)
        entry_price = candles[i + 1].open * (1 + side * slip_bps / 10000.0)
        entry_fee = costs.fee(notional)
        cash -= entry_fee + costs.gas_usd_per_fill
        ledger.fees += entry_fee
        ledger.gas += costs.gas_usd_per_fill
        ledger.slippage += notional * slip_bps / 10000.0
        position = {
            "side": side,
            "entry_price": entry_price,
            "entry_index": i + 1,
            "open_index": i,
            "margin": margin,
            "notional": notional,
            "leverage": leverage,
            "tp": signal.tp_price,
            "sl": signal.sl_price,
            "confidence": signal.confidence,
            "entry_fee": entry_fee,
            "entry_gas": costs.gas_usd_per_fill,
        }
        result.signals_taken += 1

    # If still open at the end, mark the final trade at the last close so a
    # strategy cannot look better by holding a losing position past the test.
    if position is not None:
        pnl, exit_fee = _settle_exit(
            candles[end - 1], position, candles[end - 1].close, costs, list(candles[:end])
        )
        result.trades.append(
            Trade(
                entry_index=position["entry_index"],
                exit_index=end - 1,
                side=position["side"],
                margin=position["margin"],
                notional=position["notional"],
                entry_price=position["entry_price"],
                exit_price=candles[end - 1].close,
                pnl=pnl - exit_fee - position["entry_fee"] - position["entry_gas"],
                confidence=position["confidence"],
                exit_reason="end_of_test",
            )
        )
        result.equity[-1] += pnl - exit_fee
        ledger.fees += exit_fee
    return result


def _check_exit(
    bar: Candle, pos: dict, i: int, max_hold_bars: int, mmr: float
) -> tuple[Optional[float], str]:
    side, entry = pos["side"], pos["entry_price"]
    lev = pos["leverage"]
    if side > 0:
        liq = entry * (1 - max(1 / lev - mmr, 0.001))
        if bar.low <= liq:
            return min(liq, bar.open), "liquidation"
        if pos["sl"] and bar.low <= pos["sl"]:
            return min(pos["sl"], bar.open), "stop_loss"
        if pos["tp"] and bar.high >= pos["tp"]:
            return max(pos["tp"], bar.open), "take_profit"
    else:
        liq = entry * (1 + max(1 / lev - mmr, 0.001))
        if bar.high >= liq:
            return max(liq, bar.open), "liquidation"
        if pos["sl"] and bar.high >= pos["sl"]:
            return max(pos["sl"], bar.open), "stop_loss"
        if pos["tp"] and bar.low <= pos["tp"]:
            return min(pos["tp"], bar.open), "take_profit"
    if i - pos["open_index"] >= max_hold_bars:
        return bar.close, "time_exit"
    return None, ""


def _settle_exit(
    bar: Candle, pos: dict, raw_price: float, costs: CostModel, visible: Sequence[Candle]
) -> tuple[float, float]:
    adv = costs.median_adv(list(visible))
    slip = costs.slippage_bps(pos["notional"], adv) / 10000.0
    price = raw_price * (1 - pos["side"] * slip)
    qty = pos["notional"] / pos["entry_price"]
    pnl = pos["side"] * qty * (price - pos["entry_price"])
    # Isolated margin: the most a position can lose is its posted margin.
    pnl = max(pnl, -pos["margin"])
    return pnl, costs.fee(qty * price)


def run_folds(
    candles: Sequence[Candle],
    folds: Sequence[Fold],
    decision_fn: DecisionFn,
    costs: CostModel,
    initial_capital: float = 10_000.0,
    max_hold_bars: int = 24,
    symbol: str = "",
    timeframe: str = "1h",
) -> dict:
    """Run each fold independently and aggregate. No capital carries across folds."""
    per_fold = []
    all_trades = []
    total_costs = CostLedger()
    rets: list[float] = []
    for fold in folds:
        r = run_backtest(
            candles,
            fold.test_start,
            fold.test_end,
            decision_fn,
            costs,
            initial_capital=initial_capital,
            max_hold_bars=max_hold_bars,
            symbol=symbol,
            timeframe=timeframe,
        )
        per_fold.append({"fold": fold.fold, **r.summary(_bars_per_year(timeframe))})
        all_trades.extend(r.trades)
        eq = r.equity
        rets.extend(eq[i] / eq[i - 1] - 1 for i in range(1, len(eq)) if eq[i - 1] > 0)
        for field_name in ("fees", "slippage", "funding", "gas"):
            setattr(
                total_costs,
                field_name,
                getattr(total_costs, field_name) + getattr(r.costs, field_name),
            )
    pooled = BacktestResult(
        initial_capital=initial_capital * len(folds),
        trades=all_trades,
        costs=total_costs,
        decisions_seen=sum(f["decisions_seen"] for f in per_fold),
        signals_taken=sum(f["signals_taken"] for f in per_fold),
    )
    # Pooled Sharpe uses the concatenated per-fold bar returns (capital resets
    # at each fold, so concatenate returns, not equity levels).
    mean = sum(rets) / len(rets) if rets else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / max(1, len(rets) - 1)) if rets else 0.0
    bpy = _bars_per_year(timeframe)
    pooled_sharpe = mean / sd * math.sqrt(bpy) if sd > 0 else 0.0
    return {
        "folds": per_fold,
        "pooled": {
            "trades": len(all_trades),
            "win_rate_pct": round(
                100 * sum(1 for t in all_trades if t.pnl > 0) / len(all_trades), 2
            )
            if all_trades
            else 0.0,
            "total_pnl_usd": round(sum(t.pnl for t in all_trades), 2),
            "pooled_sharpe": round(pooled_sharpe, 3),
            "decisions_seen": pooled.decisions_seen,
            "signals_taken": pooled.signals_taken,
            "costs": total_costs.as_dict(),
        },
    }
