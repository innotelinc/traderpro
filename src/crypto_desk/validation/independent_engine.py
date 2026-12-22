"""Independent event-driven simulator used to cross-check the vectorized backtester.

This module deliberately imports nothing from crypto_desk.backtest. It re-implements the
fill, cash, and accounting rules in a separate loop so that a bug in one engine is caught
by comparing final equity, return, drawdown, fees, and closed-trade count. Risk evaluation
is shared on purpose: the risk layer is the independent control being evaluated.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..config import CostConfig
from ..risk.manager import RiskManager
from ..risk.policy import RiskPolicy, RiskRequest
from ..utils import date_utc, timeframe_to_ms

EPS = 1e-12


@dataclass(frozen=True)
class IndependentResult:
    final_equity: float
    total_return: float
    trades_closed: int
    fees_paid: float
    max_drawdown: float
    exposure: float
    bars: int
    extra: dict[str, Any]


def _independent_fill(
    reference_price: float,
    side: str,
    units: float,
    prior_dollar_volume: float | None,
    costs: CostConfig,
) -> tuple[float, float]:
    """Return (fill_price, fee) using a separately written cost calculation."""
    reference_notional = abs(float(units)) * float(reference_price)
    extra_bps = 0.0
    if prior_dollar_volume is not None and prior_dollar_volume > 0 and reference_notional > 0:
        fraction = min(1.0, reference_notional / float(prior_dollar_volume))
        extra_bps = min(float(costs.max_impact_bps), float(costs.impact_coeff_bps) * math.sqrt(fraction))
    slip_fraction = (max(0.0, float(costs.slippage_bps)) + max(0.0, extra_bps)) / 10_000.0
    if side == "buy":
        fill_price = float(reference_price) * (1.0 + slip_fraction)
    else:
        fill_price = float(reference_price) * (1.0 - slip_fraction)
    fee = abs(float(units)) * fill_price * (max(0.0, float(costs.fee_bps)) / 10_000.0)
    return fill_price, fee


def simulate_independent(
    bars: pd.DataFrame,
    signal: pd.Series | np.ndarray,
    *,
    symbol: str,
    timeframe: str,
    costs: CostConfig | None = None,
    policy: RiskPolicy | None = None,
    initial_equity: float = 1.0,
    rebalance_tolerance: float = 0.01,
) -> IndependentResult:
    """Event-driven simulation of one long-only symbol. No vectorized shortcuts."""
    costs = costs or CostConfig()
    policy = policy or RiskPolicy()
    required = ["ts", "open", "high", "low", "close", "volume"]
    if bars is None or bars.empty:
        raise ValueError("Cannot simulate an empty price frame")
    missing = [c for c in required if c not in bars.columns]
    if missing:
        raise ValueError(f"Price frame is missing columns: {missing}")
    if not bars["ts"].is_monotonic_increasing:
        raise ValueError("Price frame must be sorted by ts ascending")
    work = bars.reset_index(drop=True)
    sig = np.asarray(pd.Series(signal).reset_index(drop=True).astype(float).fillna(0.0).clip(0.0, 1.0))
    if len(sig) != len(work):
        raise ValueError("signal length must equal price frame length")

    ts_values = work["ts"].astype("int64").tolist()
    open_values = work["open"].astype(float).tolist()
    close_values = work["close"].astype(float).tolist()
    volume_values = (
        pd.to_numeric(work["quote_volume"], errors="coerce").tolist()
        if "quote_volume" in work.columns
        else [float("nan")] * len(work)
    )
    rv_values = (
        pd.to_numeric(work["rv_720"], errors="coerce").tolist()
        if "rv_720" in work.columns
        else [float("nan")] * len(work)
    )
    tf_ms = timeframe_to_ms(timeframe)
    risk = RiskManager(policy, initial_equity=initial_equity)

    cash = float(initial_equity)
    units = 0.0
    active_trade = False
    trades_closed = 0
    fees_paid = 0.0
    target_weight = 0.0
    previous_dollar_volume: float | None = None
    equities: list[float] = []
    exposures: list[float] = []

    for i in range(len(work)):
        open_price = open_values[i]
        close_price = close_values[i]
        ts_now = int(ts_values[i])

        if i > 0 and open_price > 0:
            equity_at_open = cash + units * open_price
            if equity_at_open > 0:
                weight_now = units * open_price / equity_at_open
                weight_goal = float(target_weight)
                rebalance = (
                    abs(weight_goal - weight_now) >= rebalance_tolerance - EPS
                    or (weight_goal <= EPS and units > 1e-12)
                    or (weight_goal > EPS and units <= 1e-12)
                )
                if rebalance:
                    goal_units = weight_goal * equity_at_open / open_price
                    change = goal_units - units
                    if change > 1e-12:
                        buy_units = change
                        # Respect the cash account including fees and size-dependent slippage.
                        for _ in range(8):
                            fill, fee = _independent_fill(open_price, "buy", buy_units, previous_dollar_volume, costs)
                            total_cost = buy_units * fill + fee
                            if total_cost <= cash + 1e-12:
                                break
                            buy_units *= max(0.0, min(0.999999, cash / total_cost))
                        if buy_units > 1e-12:
                            fill, fee = _independent_fill(open_price, "buy", buy_units, previous_dollar_volume, costs)
                            total_cost = buy_units * fill + fee
                            if total_cost <= cash + 1e-9:
                                cash -= total_cost
                                units += buy_units
                                fees_paid += fee
                                active_trade = True
                    elif change < -1e-12:
                        sell_units = min(-change, units)
                        if sell_units > 1e-12:
                            fill, fee = _independent_fill(open_price, "sell", sell_units, previous_dollar_volume, costs)
                            cash += sell_units * fill - fee
                            units_before = units
                            units -= sell_units
                            if units <= 1e-9 * max(1.0, units_before):
                                units = 0.0
                            fees_paid += fee
                            if units == 0.0 and active_trade:
                                trades_closed += 1
                                active_trade = False

        equity = cash + units * close_price
        if not math.isfinite(equity) or equity < 0:
            raise RuntimeError(f"Invalid independent equity at index {i}: {equity}")
        equities.append(equity)
        exposure_now = (units * close_price / equity) if equity > 0 else 0.0
        exposures.append(exposure_now)

        raw_desired = float(sig[i])
        desired = min(1.0, max(0.0, raw_desired)) if math.isfinite(raw_desired) else 0.0
        decision = risk.evaluate(
            RiskRequest(
                ts_ms=ts_now + tf_ms,
                equity=equity,
                current_weights={symbol: exposure_now},
                desired_weights={symbol: desired},
                volatilities={symbol: float(rv_values[i])},
                quote_age_seconds=0.0,
                bar_age_seconds=0.0,
                day_key=date_utc(ts_now + tf_ms),
            )
        )
        target_weight = float(decision.approved_weights.get(symbol, 0.0))

        dv = float(volume_values[i])
        previous_dollar_volume = dv if (math.isfinite(dv) and dv > 0) else None

    peak = -math.inf
    max_drawdown = 0.0
    for value in equities:
        if value > peak:
            peak = value
        if peak > 0:
            max_drawdown = max(max_drawdown, 1.0 - value / peak)
    final_equity = float(equities[-1]) if equities else float(initial_equity)
    mean_equity = float(np.mean(equities)) if equities else float(initial_equity)
    return IndependentResult(
        final_equity=final_equity,
        total_return=final_equity / initial_equity - 1.0 if initial_equity > 0 else 0.0,
        trades_closed=int(trades_closed),
        fees_paid=float(fees_paid),
        max_drawdown=float(max_drawdown),
        exposure=float(np.mean(exposures)) if exposures else 0.0,
        bars=len(equities),
        extra={"mean_equity": mean_equity, "engine": "independent_event_driven_v1"},
    )
