"""Performance metrics computed only from recorded equity curves and trade rows."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


def _finite(value: float | None) -> float | None:
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def compute_metrics(
    equity_curve: pd.DataFrame,
    trades: list[dict[str, Any]],
    *,
    periods_per_year: float,
    initial_equity: float,
    fees_paid: float,
    slippage_paid: float,
    traded_notional: float,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute return, risk, and trade metrics from simulated results. No synthetic fills."""
    equity = equity_curve["equity"].to_numpy(dtype=float)
    benchmark = equity_curve["benchmark"].to_numpy(dtype=float)
    n = len(equity)
    final_equity = float(equity[-1]) if n else float(initial_equity)
    total_return = final_equity / initial_equity - 1.0 if initial_equity > 0 else 0.0
    n_intervals = max(n - 1, 0)
    if n_intervals > 0 and equity[:-1].min() > 0:
        bar_returns = np.diff(equity) / equity[:-1]
    else:
        bar_returns = np.array([], dtype=float)

    if n_intervals > 0 and final_equity > 0 and initial_equity > 0:
        cagr = (final_equity / initial_equity) ** (periods_per_year / n_intervals) - 1.0
    else:
        cagr = 0.0

    if bar_returns.size > 1:
        std = float(np.std(bar_returns, ddof=1))
        mean = float(np.mean(bar_returns))
        volatility = std * math.sqrt(periods_per_year)
        sharpe = (mean / std * math.sqrt(periods_per_year)) if std > 1e-15 else 0.0
        downside = np.minimum(bar_returns, 0.0)
        downside_dev = float(np.sqrt(np.mean(np.square(downside))))
        sortino = (mean / downside_dev * math.sqrt(periods_per_year)) if downside_dev > 1e-15 else 0.0
    else:
        volatility = 0.0
        sharpe = 0.0
        sortino = 0.0

    running_peak = np.maximum.accumulate(equity) if n else np.array([])
    if n and running_peak.min() > 0:
        drawdowns = 1.0 - equity / running_peak
        max_drawdown = float(np.max(drawdowns))
    else:
        max_drawdown = 0.0
    calmar = (cagr / abs(max_drawdown)) if max_drawdown > 1e-15 else 0.0

    closed = [t for t in trades if t.get("status") == "closed"]
    wins = [t for t in closed if float(t.get("pnl") or 0.0) > 0]
    gross_profit = float(sum(float(t.get("pnl") or 0.0) for t in closed if float(t.get("pnl") or 0.0) > 0))
    gross_loss = float(-sum(float(t.get("pnl") or 0.0) for t in closed if float(t.get("pnl") or 0.0) < 0))
    hit_rate = (len(wins) / len(closed)) if closed else 0.0
    if gross_loss > 0:
        profit_factor: float | None = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = None  # no losing trades: undefined / infinite, do not invent a number
    else:
        profit_factor = 0.0

    mean_equity = float(np.mean(equity)) if n else initial_equity
    turnover = float(traded_notional) / mean_equity if mean_equity > 0 else 0.0
    exposure = float(equity_curve["exposure"].mean()) if n and "exposure" in equity_curve else 0.0
    benchmark_return = float(benchmark[-1] / initial_equity - 1.0) if n and initial_equity > 0 else 0.0

    metrics: dict[str, Any] = {
        "bars": int(n),
        "initial_equity": float(initial_equity),
        "final_equity": final_equity,
        "total_return": float(total_return),
        "cagr": float(cagr),
        "sharpe": float(sharpe),
        "sortino": float(sortino),
        "max_drawdown": float(max_drawdown),
        "calmar": float(calmar),
        "volatility": float(volatility),
        "hit_rate": float(hit_rate),
        "profit_factor": _finite(profit_factor),
        "trades_closed": int(len(closed)),
        "turnover": float(turnover),
        "exposure": float(exposure),
        "fees_paid": float(fees_paid),
        "slippage_paid": float(slippage_paid),
        "benchmark_return": benchmark_return,
        "final_benchmark_equity": float(benchmark[-1]) if n else float(initial_equity),
    }
    if extra:
        metrics["extra"] = extra
    return metrics
