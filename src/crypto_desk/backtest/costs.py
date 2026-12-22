"""Transaction cost model: taker fee plus base slippage and square-root impact.

Impact uses the PREVIOUS bar's dollar volume because the current bar's full volume is not
known at its open. This avoids look-ahead in the fill model.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..config import CostConfig

BPS = 10_000.0


@dataclass(frozen=True)
class ExecutionCost:
    fill_price: float
    fee: float
    slippage_cost: float
    slippage_bps: float


def slippage_bps_for(order_notional: float, prior_quote_volume: float | None, costs: CostConfig) -> float:
    base = max(0.0, float(costs.slippage_bps))
    if (
        prior_quote_volume is None
        or not math.isfinite(float(prior_quote_volume))
        or float(prior_quote_volume) <= 0
        or order_notional <= 0
    ):
        return base
    participation = min(1.0, float(order_notional) / float(prior_quote_volume))
    impact = min(float(costs.max_impact_bps), float(costs.impact_coeff_bps) * math.sqrt(participation))
    return base + max(0.0, impact)


def execution_price(
    reference_price: float,
    side: str,
    quantity: float,
    prior_quote_volume: float | None,
    costs: CostConfig,
) -> ExecutionCost:
    """Return fill price, fee, slippage cost, and slippage in bps for a market order."""
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    if side not in {"buy", "sell"}:
        raise ValueError("side must be 'buy' or 'sell'")
    if not math.isfinite(reference_price) or reference_price <= 0:
        raise ValueError("reference_price must be finite and positive")
    order_notional = float(quantity) * float(reference_price)
    slip_bps = slippage_bps_for(order_notional, prior_quote_volume, costs)
    if side == "buy":
        fill_price = reference_price * (1.0 + slip_bps / BPS)
    else:
        fill_price = reference_price * (1.0 - slip_bps / BPS)
    fee = float(quantity) * fill_price * (max(0.0, float(costs.fee_bps)) / BPS)
    slippage_cost = float(quantity) * abs(fill_price - reference_price)
    return ExecutionCost(fill_price=fill_price, fee=fee, slippage_cost=slippage_cost, slippage_bps=slip_bps)


def round_trip_cost_fraction(costs: CostConfig) -> float:
    """Approximate cost of a full buy+sell round trip with zero impact, for quick checks."""
    one_way = (max(0.0, costs.fee_bps) + max(0.0, costs.slippage_bps)) / BPS
    return 1.0 - (1.0 - one_way) * (1.0 - one_way)
