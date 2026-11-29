"""DEX-aware transaction cost model.

Every number here is a *model parameter*, not a claim about a venue's published
fee schedule. Set them from the exchange's actual fee tier and from measured
execution data before trusting any result. The defaults are deliberately
plausible placeholders so a first run shows non-zero cost drag.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .data import Candle, median


@dataclass(frozen=True)
class CostModel:
    taker_fee_bps: float = 4.0
    """Fee charged on notional, in basis points. Replace with your venue's tier."""

    base_slippage_bps: float = 2.0
    """Half-spread crossed at market order, in basis points."""

    impact_coeff: float = 0.01
    """Square-root market impact: impact_bps = coeff * 10000 * sqrt(notional / ADV)."""

    funding_every_bars: int = 8
    """Funding settlements per 8 one-hour bars. Set to 0 to disable."""

    gas_usd_per_fill: float = 0.0
    """On-chain settlement cost per entry/exit. Zero if the venue is gasless."""

    maintenance_margin_rate: float = 0.005
    """Used only for the liquidation price approximation."""

    def median_adv(self, visible: list[Candle]) -> float:
        recent = visible[-200:]
        if not recent:
            return 0.0
        return median([c.volume * c.close for c in recent])

    def slippage_bps(self, notional: float, adv_usd: float) -> float:
        if adv_usd <= 0 or notional <= 0:
            return self.base_slippage_bps
        impact = self.impact_coeff * 10000.0 * (notional / adv_usd) ** 0.5
        return self.base_slippage_bps + impact

    def fee(self, notional: float) -> float:
        return notional * self.taker_fee_bps / 10000.0

    def funding(self, notional: float, rate: float, side: int) -> float:
        """Signed cash flow: positive = paid out, negative = received."""
        return notional * rate * side

    def liquidation_price(self, entry: float, leverage: float, side: int) -> float:
        """Conservative approximate liq price for an isolated-margin position."""
        buffer = max(1.0 / leverage - self.maintenance_margin_rate, 0.001)
        return entry * (1 - buffer) if side > 0 else entry * (1 + buffer)


@dataclass
class CostLedger:
    fees: float = 0.0
    slippage: float = 0.0
    funding: float = 0.0
    gas: float = 0.0

    def as_dict(self) -> dict[str, float]:
        return {
            "fees_usd": round(self.fees, 4),
            "slippage_usd": round(self.slippage, 4),
            "funding_usd": round(self.funding, 4),
            "gas_usd": round(self.gas, 4),
            "total_usd": round(self.fees + self.slippage + self.funding + self.gas, 4),
        }
