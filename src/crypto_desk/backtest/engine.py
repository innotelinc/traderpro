"""Vectorized-time-step backtest engine with next-bar-open execution.

Rules that prevent look-ahead:
  * Signals are decided at bar i close from causal features.
  * Orders execute at bar i+1 open, never at the close that produced the signal.
  * Impact uses bar i-1 quote volume, known before bar i+1 opens.
  * Risk sizing at bar i close uses only data through bar i.
Risk controls are delegated to the separate risk package.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import pandas as pd

from ..config import CostConfig
from ..risk.manager import RiskManager
from ..risk.policy import RiskPolicy, RiskRequest
from ..utils import date_utc, periods_per_year, timeframe_to_ms
from .costs import execution_price
from .metrics import compute_metrics

EPS = 1e-12


@dataclass
class BacktestResult:
    symbol: str
    exchange: str
    timeframe: str
    metrics: dict[str, Any]
    equity_curve: pd.DataFrame
    trades: list[dict[str, Any]]
    strategy_id: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    dataset_hash: str | None = None


def _falseish(value: Any) -> bool:
    return not (isinstance(value, (int, float)) and math.isfinite(float(value)))


def run_backtest(
    df: pd.DataFrame,
    signal: pd.Series | np.ndarray,
    *,
    symbol: str,
    exchange: str,
    timeframe: str,
    costs: CostConfig | None = None,
    policy: RiskPolicy | None = None,
    initial_equity: float = 1.0,
    rebalance_tolerance: float = 0.01,
    strategy_id: str | None = None,
    dataset_hash: str | None = None,
) -> BacktestResult:
    """Simulate one long-only spot symbol. `signal` is the desired 0/1 exposure at each close."""
    costs = costs or CostConfig()
    policy = policy or RiskPolicy()
    required = ["ts", "open", "high", "low", "close", "volume"]
    if df is None or df.empty:
        raise ValueError("Cannot backtest an empty price frame")
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Price frame is missing columns: {missing}")
    if not df["ts"].is_monotonic_increasing:
        raise ValueError("Price frame must be sorted by ts ascending")
    work = df.reset_index(drop=True)
    sig = pd.Series(signal).reset_index(drop=True).astype(float)
    if len(sig) != len(work):
        raise ValueError("signal length must equal price frame length")
    sig = sig.fillna(0.0).clip(0.0, 1.0).to_numpy()

    n = len(work)
    tf_ms = timeframe_to_ms(timeframe)
    ppy = periods_per_year(timeframe)
    ts_arr = work["ts"].astype("int64").to_numpy()
    open_arr = work["open"].to_numpy(dtype=float)
    close_arr = work["close"].to_numpy(dtype=float)
    if "quote_volume" in work.columns:
        qv_arr = pd.to_numeric(work["quote_volume"], errors="coerce").to_numpy(dtype=float)
    else:
        qv_arr = np.full(n, np.nan)
    vol_arr = (
        pd.to_numeric(work["rv_720"], errors="coerce").to_numpy(dtype=float)
        if "rv_720" in work.columns
        else np.full(n, np.nan)
    )
    if (open_arr <= 0).any() or (close_arr <= 0).any() or not np.isfinite(open_arr).all() or not np.isfinite(close_arr).all():
        raise ValueError("open/close prices must be finite and positive")

    fee_rate = max(0.0, float(costs.fee_bps)) / 10_000.0
    risk = RiskManager(policy, initial_equity=initial_equity)
    cash = float(initial_equity)
    qty = 0.0
    plan_weight = 0.0
    plan_reason = ""
    fees_paid = 0.0
    slippage_paid = 0.0
    traded_notional = 0.0
    trades: list[dict[str, Any]] = []
    open_trade: dict[str, Any] | None = None
    risk_halted = False

    rows: list[dict[str, Any]] = []

    # Buy-and-hold benchmark with the same fee and base slippage, entered at bar 0 open.
    bench_fill = open_arr[0] * (1.0 + max(0.0, costs.slippage_bps) / 10_000.0)
    bench_qty = initial_equity / (bench_fill * (1.0 + fee_rate)) if bench_fill > 0 else 0.0
    bench_cash = initial_equity - bench_qty * bench_fill * (1.0 + fee_rate)
    if abs(bench_cash) < 1e-12:
        bench_cash = 0.0

    for i in range(n):
        ts_i = int(ts_arr[i])
        o = float(open_arr[i])
        c = float(close_arr[i])
        prior_qv = None
        if i > 0 and math.isfinite(qv_arr[i - 1]) and qv_arr[i - 1] > 0:
            prior_qv = float(qv_arr[i - 1])

        # --- execute the plan decided at the previous bar close, at this bar's open ---
        if i > 0 and o > 0:
            equity_open = cash + qty * o
            if equity_open > 0:
                current_weight_open = qty * o / equity_open
                target_weight = float(plan_weight)
                must_trade = (
                    abs(target_weight - current_weight_open) >= rebalance_tolerance - EPS
                    or (target_weight <= EPS and qty > 1e-12)
                    or (target_weight > EPS and qty <= 1e-12)
                )
                if must_trade:
                    target_qty = target_weight * equity_open / o
                    delta = target_qty - qty
                    if delta > 1e-12:
                        # Cap buys by available cash including fee and slippage. Iterate because
                        # the fill price itself depends on order size through market impact.
                        for _ in range(8):
                            quote = execution_price(o, "buy", delta, prior_qv, costs)
                            cost = delta * quote.fill_price * (1.0 + fee_rate)
                            if cost <= cash + 1e-12:
                                break
                            delta *= max(0.0, min(0.999999, cash / cost))
                        if delta > 1e-12:
                            quote = execution_price(o, "buy", delta, prior_qv, costs)
                            notional = delta * quote.fill_price
                            total_cost = notional + quote.fee
                            if notional > 0 and total_cost <= cash + 1e-9:
                                cash -= total_cost
                                if abs(cash) < 1e-12:
                                    cash = 0.0
                                qty += delta
                                fees_paid += quote.fee
                                slippage_paid += quote.slippage_cost
                                traded_notional += notional
                                if open_trade is None:
                                    open_trade = {
                                        "entry_ts": ts_i,
                                        "entry_bar_index": i,
                                        "entry_price": quote.fill_price,
                                        "total_buy_qty": delta,
                                        "total_buy_notional": notional,
                                        "total_buy_cost": total_cost,
                                        "qty_open": delta,
                                        "cost_basis_remaining": total_cost,
                                        "realized_partial": 0.0,
                                        "fees_total": quote.fee,
                                        "total_sell_qty": 0.0,
                                        "total_sell_gross": 0.0,
                                    }
                                else:
                                    open_trade["total_buy_qty"] += delta
                                    open_trade["total_buy_notional"] += notional
                                    open_trade["total_buy_cost"] += total_cost
                                    open_trade["qty_open"] += delta
                                    open_trade["cost_basis_remaining"] += total_cost
                                    open_trade["fees_total"] += quote.fee
                                    open_trade["entry_price"] = (
                                        open_trade["total_buy_notional"] / open_trade["total_buy_qty"]
                                    )
                    elif delta < -1e-12:
                        sell_qty = min(-delta, qty)
                        if sell_qty > 1e-12:
                            quote = execution_price(o, "sell", sell_qty, prior_qv, costs)
                            gross = sell_qty * quote.fill_price
                            net = gross - quote.fee
                            cash += net
                            qty_before = qty
                            qty -= sell_qty
                            if qty <= 1e-9 * max(1.0, qty_before):
                                qty = 0.0
                            fees_paid += quote.fee
                            slippage_paid += quote.slippage_cost
                            traded_notional += gross
                            if open_trade is not None:
                                closing = qty <= EPS
                                basis_sold = (
                                    open_trade["cost_basis_remaining"]
                                    if closing
                                    else open_trade["cost_basis_remaining"] * (sell_qty / open_trade["qty_open"])
                                )
                                open_trade["cost_basis_remaining"] -= basis_sold
                                open_trade["qty_open"] = qty
                                open_trade["realized_partial"] += net - basis_sold
                                open_trade["fees_total"] += quote.fee
                                open_trade["total_sell_qty"] += sell_qty
                                open_trade["total_sell_gross"] += gross
                                if closing:
                                    pnl = float(open_trade["realized_partial"])
                                    total_cost = float(open_trade["total_buy_cost"])
                                    trades.append(
                                        {
                                            "entry_ts": int(open_trade["entry_ts"]),
                                            "exit_ts": ts_i,
                                            "entry_price": float(open_trade["entry_price"]),
                                            "exit_price": float(open_trade["total_sell_gross"] / open_trade["total_sell_qty"]),
                                            "quantity": float(open_trade["total_buy_qty"]),
                                            "fees": float(open_trade["fees_total"]),
                                            "pnl": pnl,
                                            "return_pct": pnl / total_cost if total_cost > 0 else 0.0,
                                            "bars_held": int(i - open_trade["entry_bar_index"]),
                                            "exit_reason": plan_reason if plan_reason in {"risk_exit", "signal_exit"} else "signal_exit",
                                            "status": "closed",
                                        }
                                    )
                                    open_trade = None
                        # Make sure dust cannot hold a trade open after full liquidation.
                        if qty == 0.0 and open_trade is not None:
                            open_trade = None

        # --- mark to market at this bar's close ---------------------------------------
        equity = cash + qty * c
        if not math.isfinite(equity) or equity < 0:
            raise RuntimeError(f"Invalid equity at bar {i}: {equity}")
        current_weight_close = (qty * c / equity) if equity > 0 else 0.0

        # --- independent risk layer decides the exposure for the NEXT bar's open ------
        desired = float(sig[i]) if math.isfinite(float(sig[i])) else 0.0
        desired = min(1.0, max(0.0, desired))
        decision = risk.evaluate(
            RiskRequest(
                ts_ms=ts_i + tf_ms,
                equity=equity,
                current_weights={symbol: current_weight_close},
                desired_weights={symbol: desired},
                volatilities={symbol: float(vol_arr[i])},
                quote_age_seconds=0.0,
                bar_age_seconds=0.0,
                day_key=date_utc(ts_i + tf_ms),
            )
        )
        plan_weight = float(decision.approved_weights.get(symbol, 0.0))
        if not decision.approved:
            plan_reason = "blocked"
        elif desired > EPS and plan_weight <= EPS:
            plan_reason = "risk_exit"
        elif desired <= EPS and plan_weight <= EPS:
            plan_reason = "signal_exit"
        else:
            plan_reason = "rebalance"
        risk_halted = bool(decision.halted)

        bench_equity = bench_cash + bench_qty * c
        rows.append(
            {
                "ts": ts_i,
                "equity": float(equity),
                "cash": float(cash),
                "position_qty": float(qty),
                "close": float(c),
                "exposure": float(current_weight_close),
                "target_weight": float(plan_weight),
                "benchmark": float(bench_equity),
            }
        )

    # Mark an open position to market at the last close for the trade audit trail.
    if open_trade is not None and qty > 0:
        last_close = float(close_arr[-1])
        unrealized = (
            float(open_trade["realized_partial"])
            + qty * last_close
            - float(open_trade["cost_basis_remaining"])
        )
        total_cost = float(open_trade["total_buy_cost"])
        trades.append(
            {
                "entry_ts": int(open_trade["entry_ts"]),
                "exit_ts": None,
                "entry_price": float(open_trade["entry_price"]),
                "exit_price": last_close,
                "quantity": float(open_trade["total_buy_qty"]),
                "fees": float(open_trade["fees_total"]),
                "pnl": float(unrealized),
                "return_pct": float(unrealized / total_cost) if total_cost > 0 else 0.0,
                "bars_held": int(n - 1 - open_trade["entry_bar_index"]),
                "exit_reason": "open_at_end",
                "status": "open",
            }
        )

    curve = pd.DataFrame(rows)
    metrics = compute_metrics(
        curve,
        trades,
        periods_per_year=ppy,
        initial_equity=float(initial_equity),
        fees_paid=fees_paid,
        slippage_paid=slippage_paid,
        traded_notional=traded_notional,
        extra={
            "risk_halted": risk_halted,
            "rebalance_tolerance": float(rebalance_tolerance),
            "cost_model": {
                "fee_bps": float(costs.fee_bps),
                "slippage_bps": float(costs.slippage_bps),
                "impact_coeff_bps": float(costs.impact_coeff_bps),
                "max_impact_bps": float(costs.max_impact_bps),
                "impact_volume": "previous bar quote volume",
            },
        },
    )
    config = {
        "symbol": symbol,
        "exchange": exchange,
        "timeframe": timeframe,
        "costs": costs.__dict__,
        "risk_policy": policy.to_dict(),
        "rebalance_tolerance": float(rebalance_tolerance),
        "execution": "signal_at_close_execute_next_open",
    }
    return BacktestResult(
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        metrics=metrics,
        equity_curve=curve,
        trades=trades,
        strategy_id=strategy_id,
        config=config,
        dataset_hash=dataset_hash,
    )
