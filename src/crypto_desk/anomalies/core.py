"""Causal robust z-score helpers shared by anomaly detectors."""

from __future__ import annotations

import numpy as np
import pandas as pd


def _mad(values: np.ndarray) -> float:
    median = np.median(values)
    return float(np.median(np.abs(values - median)))


def prior_robust_z(
    values: pd.Series, window: int, min_periods: int
) -> tuple[pd.Series, pd.Series, pd.Series]:
    """Robust z-score against the strictly prior `window` observations.

    The baseline at index i uses values [i-window, i-1] and never includes value i.
    Scale is 1.4826 * MAD. If MAD is zero, the prior standard deviation is used. If the
    prior window is perfectly constant, a different current value gets a saturated score
    of +/-999 and an equal value gets 0. Returns (z, median, scale).
    """
    if window < 2:
        raise ValueError("window must be >= 2")
    if min_periods < 2:
        raise ValueError("min_periods must be >= 2")
    min_periods = min(int(min_periods), int(window))
    x = pd.to_numeric(values, errors="coerce").astype(float)
    prior = x.shift(1)
    median = prior.rolling(window, min_periods=min_periods).median()
    mad = prior.rolling(window, min_periods=min_periods).apply(_mad, raw=True)
    std = prior.rolling(window, min_periods=min_periods).std(ddof=0)
    robust_scale = 1.4826 * mad
    scale = robust_scale.where(robust_scale > 1e-15, std)
    scale = scale.where(scale > 1e-15)
    z = (x - median) / scale

    degenerate = median.notna() & scale.isna() & x.notna()
    z = z.mask(degenerate & (x > median), 999.0)
    z = z.mask(degenerate & (x < median), -999.0)
    z = z.mask(degenerate & (x == median), 0.0)
    z = z.where(median.notna())
    return z.rename("z"), median.rename("baseline"), scale.rename("scale")
