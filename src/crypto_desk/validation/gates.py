"""Explicit, pre-declared gates for out-of-sample strategy validation."""

from __future__ import annotations

import math
from typing import Any

from ..config import ValidationConfig


def _finite_or_none(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def evaluate_gates(
    *,
    metrics: dict[str, Any],
    benchmark_return: float,
    independent_match: bool,
    bars: int,
    config: ValidationConfig | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all holdout gates. A strategy passes only when every gate passes."""
    cfg = config or ValidationConfig()
    total_return = _finite_or_none(metrics.get("total_return"))
    sharpe = _finite_or_none(metrics.get("sharpe"))
    max_drawdown = _finite_or_none(metrics.get("max_drawdown"))
    trades = int(metrics.get("trades_closed") or 0)
    bench = _finite_or_none(benchmark_return)

    gates: list[dict[str, Any]] = []

    def add(name: str, passed: bool, value: Any, threshold: Any, detail: str) -> None:
        gates.append(
            {
                "name": name,
                "passed": bool(passed),
                "value": value,
                "threshold": threshold,
                "detail": detail,
            }
        )

    add(
        "sufficient_holdout",
        int(bars) >= int(cfg.min_holdout_bars),
        int(bars),
        int(cfg.min_holdout_bars),
        "Holdout must contain enough closed bars.",
    )
    add(
        "independent_engine_match",
        bool(independent_match),
        bool(independent_match),
        True,
        "Separate event-driven simulator must match vectorized backtest within tolerance.",
    )
    add(
        "min_oos_trades",
        trades >= int(cfg.min_oos_trades),
        trades,
        int(cfg.min_oos_trades),
        "Too few closed trades are not evidence of an edge.",
    )
    add(
        "positive_oos_return",
        total_return is not None and total_return > 0.0,
        total_return,
        0.0,
        "Return must be positive after fees, slippage, and impact.",
    )
    add(
        "sharpe_above_threshold",
        sharpe is not None and sharpe >= float(cfg.min_oos_sharpe),
        sharpe,
        float(cfg.min_oos_sharpe),
        "Annualized Sharpe ratio must clear the minimum.",
    )
    add(
        "drawdown_within_limit",
        max_drawdown is not None and max_drawdown <= float(cfg.max_oos_drawdown),
        max_drawdown,
        float(cfg.max_oos_drawdown),
        "Maximum drawdown must stay inside the limit.",
    )
    add(
        "beats_benchmark",
        total_return is not None and bench is not None and total_return > bench,
        {"strategy": total_return, "benchmark": bench},
        "strategy > buy-and-hold after costs",
        "Strategy must beat a cost-adjusted buy-and-hold over the same holdout.",
    )
    return gates


def gates_passed(gates: list[dict[str, Any]]) -> bool:
    return bool(gates) and all(bool(g.get("passed")) for g in gates)
