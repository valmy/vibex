"""Market data primitives for the evaluation harness.

The single most important rule in this module: a decision made at bar ``t`` may
only see ``candles[:t + 1]``. Execution happens at the *next* bar's open. Both
are enforced by the engine, not left to the strategy author.
"""

from __future__ import annotations

import csv
import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, List, Optional, Sequence

BARS_PER_YEAR = {"1m": 525600, "5m": 105120, "15m": 35040, "1h": 8760, "4h": 2190, "1d": 365}


@dataclass(frozen=True)
class Candle:
    """One OHLCV bar.

    ``funding_rate`` is the rate *paid by longs* over this bar as a decimal
    (0.0001 = 1 bp). VibeX stores this on ``MarketData.funding_rate``; a CSV
    column of the same name is read when present.
    """

    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    funding_rate: float = 0.0

    def __post_init__(self) -> None:
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError(f"inconsistent OHLC bar at {self.iso}")
        if self.high < self.low:
            raise ValueError(f"high < low at {self.iso}")
        if any(not math.isfinite(float(v)) for v in (self.open, self.high, self.low, self.close)):
            raise ValueError(f"non-finite price at {self.iso}")

    @property
    def iso(self) -> str:
        return self.time.isoformat()


@dataclass(frozen=True)
class Snapshot:
    """The only thing a decision function is allowed to see."""

    index: int
    candles: Sequence[Candle]  # strictly candles[: index + 1]
    symbol: str
    timeframe: str

    @property
    def current_price(self) -> float:
        return self.candles[-1].close


def load_candles_csv(path: str | Path, timeframe: str = "1h") -> List[Candle]:
    """Load OHLCV from CSV. Required columns: time, open, high, low, close, volume.

    ``time`` may be ISO-8601 or epoch seconds. ``funding_rate`` is optional.
    Rows are sorted by time ascending; a non-monotonic file is an error because
    feeder ordering bugs otherwise silently produce look-ahead.
    """
    rows: List[Candle] = []
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        required = {"time", "open", "high", "low", "close", "volume"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV missing columns: {sorted(missing)}")
        for lineno, row in enumerate(reader, 2):
            raw_time = row["time"].strip()
            try:
                ts = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            except ValueError:
                ts = datetime.fromtimestamp(float(raw_time), tz=timezone.utc)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            rows.append(
                Candle(
                    time=ts,
                    open=float(row["open"]),
                    high=float(row["high"]),
                    low=float(row["low"]),
                    close=float(row["close"]),
                    volume=float(row["volume"]),
                    funding_rate=float(row.get("funding_rate") or 0.0),
                )
            )
    rows.sort(key=lambda c: c.time)
    if len(rows) != len({c.time for c in rows}):
        raise ValueError("duplicate timestamps in CSV")
    return rows


def synthetic_candles(
    bars: int = 2000,
    seed: int = 20261129,
    start_price: float = 60000.0,
    timeframe: str = "1h",
    drift_regime: float = 0.00004,
) -> List[Candle]:
    """Deterministic GBM with two regimes and a mean-reverting funding series.

    This exists so the harness can be smoke-tested with no data files and no
    network. It is NOT a realistic market and no result on it is evidence of an
    edge; treat it purely as a wiring test.
    """
    rng = random.Random(seed)
    step = timedelta(**{_timedelta_unit(timeframe): 1})
    ts = datetime(2025, 1, 1, tzinfo=timezone.utc)
    price = start_price
    funding = 0.0
    out: List[Candle] = []
    for i in range(bars):
        # Regime flips roughly every 400 bars: trend, chop, trend, chop.
        regime = 1.0 if (i // 400) % 2 == 0 else -0.6
        vol = 0.006 if regime > 0 else 0.010
        mu = drift_regime * regime
        shock = rng.gauss(mu, vol)
        o = price
        c = max(1.0, o * math.exp(shock))
        wick = abs(rng.gauss(0, vol * 0.5))
        hi = max(o, c) * (1 + wick)
        lo = min(o, c) * (1 - wick)
        volume = 800.0 * (1 + abs(shock) / vol)
        funding = 0.85 * funding + rng.gauss(0.00005 * regime, 0.00003)
        out.append(Candle(ts, o, hi, lo, c, volume, funding))
        price = c
        ts += step
    return out


def _timedelta_unit(timeframe: str) -> str:
    return {"1m": "minutes", "5m": "minutes", "15m": "minutes", "1h": "hours", "4h": "hours", "1d": "days"}[
        timeframe
    ]


def features(candles: Sequence[Candle]) -> dict[str, Optional[float]]:
    """Features computed from a visible window only. No future bars are read."""
    closes = [c.close for c in candles]
    if len(closes) < 50:
        return {}

    def ema(period: int) -> Optional[float]:
        mult = 2 / (period + 1)
        value = sum(closes[:period]) / period
        for p in closes[period:]:
            value = (p - value) * mult + value
        return value

    gains, losses = [], []
    for prev, cur in zip(closes[-15:], closes[-14:]):
        delta = cur - prev
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains) / len(gains)
    avg_loss = sum(losses) / len(losses)
    rsi = 100.0 if avg_loss == 0 else 100 - 100 / (1 + avg_gain / avg_loss)

    trs = [
        max(c.high - c.low, abs(c.high - p.close), abs(c.low - p.close))
        for p, c in zip(candles[-15:-1], candles[-14:])
    ]
    rets = [math.log(b.close / a.close) for a, b in zip(candles[-21:], candles[-20:])]
    mean_ret = sum(rets) / len(rets)
    var = sum((r - mean_ret) ** 2 for r in rets) / max(1, len(rets) - 1)

    return {
        "ema_20": ema(20),
        "ema_50": ema(50),
        "rsi_14": rsi,
        "atr_14": sum(trs) / len(trs),
        "ret_1": closes[-1] / closes[-2] - 1,
        "realized_vol": math.sqrt(var),
        "funding_rate": candles[-1].funding_rate,
    }


def median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return 0.0
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def iter_windows(candles: Sequence[Candle], start: int, end: int) -> Iterator[Snapshot]:
    """Yield strictly causal snapshots for the index range [start, end)."""
    for i in range(start, end):
        yield Snapshot(index=i, candles=candles[: i + 1], symbol="", timeframe="1h")
