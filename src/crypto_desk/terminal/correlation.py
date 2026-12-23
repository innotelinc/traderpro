"""Watchlist correlation monitor adapted from Lean / OpenBB / FinceptTerminal ideas.

Descriptive only: trailing daily log-return correlations and volatility for up to six
watchlist symbols from public candles. Returns are aligned on common UTC dates, so mixed
crypto (24/7) and stock/ETF (weekday) series compare the same calendar periods.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

MAX_SYMBOLS = 6
DEFAULT_LOOKBACK = 45
MIN_RETURNS = 10
HIGH_CORRELATION = 0.80
NOTE = (
    "Correlation of trailing daily log returns for the first watchlist symbols, aligned on "
    "common UTC dates. High overlap means less diversification. Descriptive only, not advice."
)


def _date_closes(bars: Any) -> dict[str, float]:
    """Map UTC date (YYYY-MM-DD) to the last valid close on that date."""
    out: dict[str, float] = {}
    for bar in bars or []:
        if not isinstance(bar, dict):
            continue
        try:
            close = float(bar.get("close"))
            ts = float(bar.get("ts"))
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(close) and close > 0 and math.isfinite(ts) and ts > 0):
            continue
        ts_ms = ts * 1000.0 if ts < 1e11 else ts
        day = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        out[day] = close
    return out


def _log_returns(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]


def _stdev(values: list[float]) -> float | None:
    n = len(values)
    if n < 2:
        return None
    mean = sum(values) / n
    variance = sum((value - mean) ** 2 for value in values) / (n - 1)
    return math.sqrt(variance) if variance > 0 else 0.0


def _correlation(a: list[float], b: list[float]) -> float | None:
    n = min(len(a), len(b))
    if n < 2:
        return None
    x, y = a[-n:], b[-n:]
    mean_x = sum(x) / n
    mean_y = sum(y) / n
    var_x = sum((value - mean_x) ** 2 for value in x)
    var_y = sum((value - mean_y) ** 2 for value in y)
    if var_x <= 0 or var_y <= 0:
        return None
    cov = sum((vx - mean_x) * (vy - mean_y) for vx, vy in zip(x, y))
    return max(-1.0, min(1.0, cov / math.sqrt(var_x * var_y)))


def _pair_returns(
    a_closes: dict[str, float], b_closes: dict[str, float], limit: int
) -> tuple[list[float], list[float], int] | None:
    common = sorted(set(a_closes) & set(b_closes))
    common = common[-(limit + 1):]
    if len(common) < MIN_RETURNS + 1:
        return None
    a_vals = [a_closes[day] for day in common]
    b_vals = [b_closes[day] for day in common]
    return _log_returns(a_vals), _log_returns(b_vals), len(common) - 1


def build_correlation_snapshot(
    providers: Any,
    watchlist: list[dict[str, Any]] | None,
    *,
    max_symbols: int = MAX_SYMBOLS,
    lookback: int = DEFAULT_LOOKBACK,
) -> dict[str, Any]:
    """Return a compact correlation matrix and overlap summary for the watchlist."""
    limit = max(MIN_RETURNS, min(int(lookback), 120))
    max_count = max(1, min(int(max_symbols), 12))
    rows = [row for row in (watchlist or []) if isinstance(row, dict)][:max_count]

    symbols: list[dict[str, Any]] = []
    series: list[tuple[int, dict[str, float]]] = []
    for row in rows:
        sym = str(row.get("symbol") or "").strip().upper()
        cls = str(row.get("asset_class") or "").strip().lower()
        name = str(row.get("name") or sym).strip() or sym
        idx = len(symbols)
        entry: dict[str, Any] = {
            "symbol": sym,
            "name": name,
            "asset_class": cls,
            "ok": False,
            "observations": 0,
            "daily_volatility": None,
            "annualized_volatility": None,
            "error": None,
        }
        try:
            if not sym:
                raise ValueError("missing symbol")
            if cls == "crypto":
                bars = providers.crypto_candles(sym, "1d")
            else:
                bars = providers.stock_candles(sym, "1d")
            closes_by_day = _date_closes(bars)
            days = sorted(closes_by_day)
            returns = _log_returns([closes_by_day[day] for day in days])[-limit:]
            if len(returns) < MIN_RETURNS:
                raise ValueError(f"needs at least {MIN_RETURNS} daily returns on distinct UTC dates")
            stdev = _stdev(returns)
            if stdev is None or stdev <= 0:
                raise ValueError("flat price series")
            annualization = math.sqrt(365.0) if cls == "crypto" else math.sqrt(252.0)
            entry.update({
                "ok": True,
                "observations": len(returns),
                "daily_volatility": round(stdev, 6),
                "annualized_volatility": round(stdev * annualization, 4),
            })
            series.append((idx, closes_by_day))
        except Exception as exc:  # noqa: BLE001 - report per-symbol feed gaps instead of failing the card
            entry["error"] = (str(exc) or type(exc).__name__)[:160]
        symbols.append(entry)

    matrix: list[list[float | None]] = [[None] * len(symbols) for _ in symbols]
    for idx, _closes in series:
        matrix[idx][idx] = 1.0

    pairs: list[dict[str, Any]] = []
    pair_observations: list[int] = []
    for a_pos in range(len(series)):
        i, a_closes = series[a_pos]
        for b_pos in range(a_pos + 1, len(series)):
            j, b_closes = series[b_pos]
            aligned = _pair_returns(a_closes, b_closes, limit)
            if aligned is None:
                continue
            ra, rb, used = aligned
            corr = _correlation(ra, rb)
            if corr is None:
                continue
            rounded = round(corr, 4)
            matrix[i][j] = rounded
            matrix[j][i] = rounded
            pairs.append({
                "a": symbols[i]["symbol"],
                "b": symbols[j]["symbol"],
                "correlation": rounded,
                "observations": used,
            })
            pair_observations.append(used)

    pairs.sort(key=lambda p: (-p["correlation"], p["a"], p["b"]))
    average = round(sum(p["correlation"] for p in pairs) / len(pairs), 4) if pairs else None
    high_pairs = [p for p in pairs if p["correlation"] >= HIGH_CORRELATION]
    if average is None:
        overlap_label = "Unavailable"
    elif average >= 0.70:
        overlap_label = "High overlap"
    elif average >= 0.40:
        overlap_label = "Moderate overlap"
    else:
        overlap_label = "Low overlap"

    reasons: list[str] = []
    if len(symbols) < 2:
        reasons.append("Add at least two watchlist symbols with public daily candles.")
    if len(series) < 2 and len(symbols) >= 2:
        reasons.append("Fewer than two symbols returned enough aligned daily candle history.")
    elif len(symbols) >= 2 and not pairs:
        reasons.append("Symbols did not share enough common UTC dates for a correlation window.")
    if series and len(series) < len(symbols):
        missing = sum(1 for item in symbols if not item["ok"])
        reasons.append(f"{missing} symbol(s) had no usable history and are left blank.")

    return {
        "timeframe": "1d",
        "lookback": limit,
        "min_returns": MIN_RETURNS,
        "high_correlation_threshold": HIGH_CORRELATION,
        "max_symbols": max_count,
        "symbols": symbols,
        "matrix": matrix,
        "observations": min(pair_observations) if pair_observations else 0,
        "max_observations": max(pair_observations) if pair_observations else 0,
        "pairs": pairs[:12],
        "high_pairs": high_pairs[:12],
        "average_correlation": average,
        "overlap_label": overlap_label,
        "reasons": reasons,
        "notes": NOTE,
    }


__all__ = ["build_correlation_snapshot", "MAX_SYMBOLS", "DEFAULT_LOOKBACK", "MIN_RETURNS", "HIGH_CORRELATION"]
