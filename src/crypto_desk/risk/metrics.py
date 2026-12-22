"""Portfolio risk measurements: historical VaR/CVaR, concentration, portfolio volatility."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd


def historical_var_cvar(returns: pd.Series | np.ndarray, confidence: float = 0.95) -> dict[str, float | None]:
    """Historical VaR and CVaR as positive loss fractions. NaN values are dropped."""
    series = pd.to_numeric(pd.Series(returns), errors="coerce").dropna().to_numpy(dtype=float)
    if series.size == 0:
        return {"var": None, "cvar": None}
    if not (0.0 < confidence < 1.0):
        raise ValueError("confidence must be between 0 and 1")
    alpha = 1.0 - confidence
    quantile = float(np.quantile(series, alpha))
    tail = series[series <= quantile]
    cvar = float(tail.mean()) if tail.size else quantile
    return {"var": max(0.0, -quantile), "cvar": max(0.0, -cvar)}


def concentration(weights: dict[str, float]) -> dict[str, float]:
    vals = np.array([max(0.0, float(v)) for v in weights.values()], dtype=float)
    total = float(vals.sum())
    if total <= 0:
        return {"gross": 0.0, "max_weight": 0.0, "hhi": 0.0}
    norm = vals / total
    return {
        "gross": total,
        "max_weight": float(norm.max()),
        "hhi": float(np.square(norm).sum()),
    }


def portfolio_volatility(
    weights: dict[str, float],
    annual_vols: dict[str, float],
    correlations: pd.DataFrame | None = None,
) -> float | None:
    """Annualized portfolio volatility from weights, vols, and an optional correlation matrix."""
    keys = sorted(k for k, w in weights.items() if abs(float(w)) > 0)
    if not keys:
        return 0.0
    w = np.array([float(weights[k]) for k in keys], dtype=float)
    v = np.array([float(annual_vols.get(k, float("nan"))) for k in keys], dtype=float)
    if not np.all(np.isfinite(v)):
        return None
    if correlations is None:
        corr = np.eye(len(keys))
    else:
        corr = correlations.reindex(index=keys, columns=keys).fillna(0.0).to_numpy(dtype=float, copy=True)
        np.fill_diagonal(corr, 1.0)
    cov = np.outer(v, v) * corr
    var = float(w @ cov @ w)
    return math.sqrt(max(0.0, var))
