"""Paper broker: simulates fills. It has no exchange client and cannot place real orders."""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..config import CostConfig


@dataclass(frozen=True)
class PaperQuote:
    fill_price: float
    fee: float
    slippage_cost: float
    slippage_bps: float
    notional: float


class PaperBroker:
    """Simulated execution at the public ask (buy) or bid (sell) plus costs."""

    def __init__(self, costs: CostConfig | None = None) -> None:
        self.costs = costs or CostConfig()

    def quote(
        self,
        side: str,
        quantity: float,
        bid: float,
        ask: float,
        *,
        reference_quote_volume: float | None = None,
    ) -> PaperQuote:
        if side not in {"buy", "sell"}:
            raise ValueError("side must be 'buy' or 'sell'")
        qty = float(quantity)
        bid = float(bid)
        ask = float(ask)
        if not math.isfinite(qty) or qty <= 0:
            raise ValueError("quantity must be finite and positive")
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0 and ask >= bid):
            raise ValueError(f"Invalid top of book: bid={bid!r} ask={ask!r}")
        costs = self.costs
        reference = ask if side == "buy" else bid
        reference_notional = qty * reference
        base = max(0.0, float(costs.slippage_bps))
        impact = 0.0
        if reference_quote_volume is not None and reference_quote_volume > 0:
            participation = min(1.0, reference_notional / float(reference_quote_volume))
            impact = min(float(costs.max_impact_bps), float(costs.impact_coeff_bps) * math.sqrt(participation))
        slip_bps = base + max(0.0, impact)
        if side == "buy":
            fill_price = reference * (1.0 + slip_bps / 10_000.0)
        else:
            fill_price = reference * (1.0 - slip_bps / 10_000.0)
        fee = qty * fill_price * (max(0.0, float(costs.fee_bps)) / 10_000.0)
        slippage_cost = qty * abs(fill_price - reference)
        return PaperQuote(
            fill_price=float(fill_price),
            fee=float(fee),
            slippage_cost=float(slippage_cost),
            slippage_bps=float(slip_bps),
            notional=float(qty * fill_price),
        )
