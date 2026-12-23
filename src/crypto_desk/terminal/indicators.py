"""Small, dependency-light technical indicators used by the terminal and Sniper scanner.

All indicators are causal: a value at bar i uses bars 0..i only. No external TA library.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np


def _finite_array(values: Any) -> np.ndarray:
    arr = np.asarray(list(values), dtype=float)
    if arr.size == 0:
        return arr
    return np.where(np.isfinite(arr), arr, np.nan)


def sma(values: Any, period: int) -> np.ndarray:
    """Simple moving average with NaN padding before the first full window."""
    arr = _finite_array(values)
    out = np.full(arr.shape, np.nan, dtype=float)
    if period <= 0 or arr.size < period:
        return out
    cs = np.cumsum(np.insert(arr, 0, 0.0))
    window_sum = cs[period:] - cs[:-period]
    out[period - 1 :] = window_sum / float(period)
    return out


def rsi(closes: Any, period: int = 14) -> np.ndarray:
    """Wilder RSI. First value appears at index ``period``; warmup values are NaN."""
    arr = _finite_array(closes)
    out = np.full(arr.shape, np.nan, dtype=float)
    n = arr.size
    if period <= 0 or n <= period:
        return out
    delta = np.diff(arr)
    gains = np.clip(delta, 0.0, None)
    losses = np.clip(-delta, 0.0, None)
    avg_gain = float(gains[:period].mean())
    avg_loss = float(losses[:period].mean())

    def _value(gain: float, loss: float) -> float:
        if gain == 0.0 and loss == 0.0:
            return 50.0
        if loss == 0.0:
            return 100.0
        if gain == 0.0:
            return 0.0
        return 100.0 - 100.0 / (1.0 + gain / loss)

    out[period] = _value(avg_gain, avg_loss)
    for i in range(period + 1, n):
        avg_gain = (avg_gain * (period - 1) + float(gains[i - 1])) / period
        avg_loss = (avg_loss * (period - 1) + float(losses[i - 1])) / period
        out[i] = _value(avg_gain, avg_loss)
    return out


def atr(highs: Any, lows: Any, closes: Any, period: int = 14) -> np.ndarray:
    """Simple average true range with NaN padding before the first full window."""
    high = _finite_array(highs)
    low = _finite_array(lows)
    close = _finite_array(closes)
    n = close.size
    out = np.full(n, np.nan, dtype=float)
    if period <= 0 or n < max(period, 2) or high.size != n or low.size != n:
        return out
    tr = np.empty(n, dtype=float)
    tr[0] = high[0] - low[0]
    prev_close = close[:-1]
    tr[1:] = np.maximum.reduce(
        [high[1:] - low[1:], np.abs(high[1:] - prev_close), np.abs(low[1:] - prev_close)]
    )
    cs = np.cumsum(np.insert(tr, 0, 0.0))
    out[period - 1 :] = (cs[period:] - cs[:-period]) / float(period)
    return out


def _clean(values: Any) -> list[float]:
    out: list[float] = []
    for v in values:
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(x):
            out.append(x)
    return out


def _last_valid(arr: np.ndarray, offset: int = 0) -> float | None:
    valid = np.where(np.isfinite(arr))[0]
    if valid.size == 0:
        return None
    idx = int(valid[-1]) - offset
    if idx < 0 or idx >= arr.size:
        return None
    value = float(arr[idx])
    return value if math.isfinite(value) else None


def percentile_rank(values: Any, value: float) -> float | None:
    clean = _clean(values)
    if not clean or not math.isfinite(value):
        return None
    return sum(1 for x in clean if x <= value) / float(len(clean))


def compute_indicators(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute causal indicator scalars and series from standardized OHLCV bars.

    Each bar has keys: ts, open, high, low, close, volume, and optional quote_volume.
    Returns {"ok": False, "error": ...} when the history is too short or invalid.
    """
    if not bars or len(bars) < 2:
        return {"ok": False, "error": "need at least 2 bars"}
    rows = sorted(bars, key=lambda r: int(r.get("ts") or 0))
    ts = np.asarray([int(r.get("ts") or 0) for r in rows], dtype=float)
    o = _finite_array([r.get("open") for r in rows])
    h = _finite_array([r.get("high") for r in rows])
    l = _finite_array([r.get("low") for r in rows])
    c = _finite_array([r.get("close") for r in rows])
    v = _finite_array([r.get("volume") for r in rows])
    if not np.all(np.isfinite(c[-2:])) or c[-1] <= 0 or c[-2] <= 0:
        return {"ok": False, "error": "invalid close prices"}
    if not np.all(np.isfinite(h[-2:])) or not np.all(np.isfinite(l[-2:])):
        return {"ok": False, "error": "invalid high/low prices"}

    qv_raw = [r.get("quote_volume") for r in rows]
    qv = np.asarray([float(x) if x not in (None, "") and math.isfinite(float(x)) else 0.0 for x in qv_raw], dtype=float)
    if qv.size != c.size or not np.all(np.isfinite(qv)):
        qv = np.zeros(c.size, dtype=float)
    v_clean = np.where(np.isfinite(v), v, 0.0)
    dollar_volume = np.where(qv > 0, qv, c * v_clean)
    o_clean = np.where(np.isfinite(o), o, c)

    sma20_s = sma(c, 20)
    sma50_s = sma(c, 50)
    sma200_s = sma(c, 200)
    rsi_s = rsi(c, 14)
    atr_s = atr(h, l, c, 14)
    atr_pct_s = np.where((c > 0) & np.isfinite(atr_s), atr_s / c, np.nan)
    sma20_prev = _last_valid(sma20_s, offset=10)
    sma50_prev = _last_valid(sma50_s, offset=10)

    n = c.size
    prior_high20 = float(np.nanmax(h[-21:-1])) if n >= 21 else float(np.nanmax(h[:-1]))
    prior_low20 = float(np.nanmin(l[-21:-1])) if n >= 21 else float(np.nanmin(l[:-1]))
    prior_vol = v_clean[-21:-1] if n >= 21 else v_clean[:-1]
    avg_vol = float(np.mean(prior_vol)) if prior_vol.size else 0.0
    vol_ratio = float(v_clean[-1] / avg_vol) if avg_vol > 0 else 0.0
    avg_dollar_vol = float(np.mean(dollar_volume[-20:])) if dollar_volume.size >= 20 else float(np.mean(dollar_volume))
    atr_pct_window = atr_pct_s[-60:] if n >= 60 else atr_pct_s
    latest_atr_pct = float(atr_pct_s[-1]) if np.isfinite(atr_pct_s[-1]) else None
    atr_percentile = percentile_rank(atr_pct_window[np.isfinite(atr_pct_window)], latest_atr_pct) if latest_atr_pct is not None else None

    return {
        "ok": True,
        "n_bars": n,
        "ts": ts,
        "open": o_clean,
        "high": h,
        "low": l,
        "close": c,
        "volume": v_clean,
        "quote_volume": dollar_volume,
        "sma20": sma20_s,
        "sma50": sma50_s,
        "sma200": sma200_s,
        "rsi": rsi_s,
        "atr": atr_s,
        "close_now": float(c[-1]),
        "prev_close": float(c[-2]),
        "change_pct": float(c[-1] / c[-2] - 1.0),
        "sma20_now": _last_valid(sma20_s),
        "sma50_now": _last_valid(sma50_s),
        "sma200_now": _last_valid(sma200_s),
        "sma20_slope": (sma20_s[-1] / sma20_prev - 1.0) if sma20_prev not in (None, 0) and np.isfinite(sma20_s[-1]) else None,
        "sma50_slope": (sma50_s[-1] / sma50_prev - 1.0) if sma50_prev not in (None, 0) and np.isfinite(sma50_s[-1]) else None,
        "rsi_now": _last_valid(rsi_s),
        "atr_now": _last_valid(atr_s),
        "atr_pct": latest_atr_pct,
        "atr_percentile": atr_percentile,
        "vol_ratio": vol_ratio,
        "avg_dollar_volume": avg_dollar_vol,
        "prior_high20": prior_high20,
        "prior_low20": prior_low20,
        "bar_open": float(o_clean[-1]),
        "bar_high": float(h[-1]),
        "bar_low": float(l[-1]),
    }


def series_or_none(arr: np.ndarray) -> list[float | None]:
    return [float(x) if np.isfinite(x) else None for x in np.asarray(arr, dtype=float)]


__all__ = ["atr", "compute_indicators", "percentile_rank", "rsi", "series_or_none", "sma"]
