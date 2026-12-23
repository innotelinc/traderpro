"""Watchlist target allocation planner (adapted from Lean portfolio construction ideas).

Inverse-volatility weights from trailing daily returns, capped at 25% per symbol to match
the ticket's maximum order rule. Any weight that cannot be allocated stays in cash. This
is a descriptive planning aid for the paper ticket, not investment advice.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from .correlation import _date_closes, _log_returns, _stdev

MAX_WEIGHT = 0.25
MAX_SYMBOLS = 6
DEFAULT_LOOKBACK = 60
MIN_RETURNS = 15
NOTE = (
    "Target weights use inverse annualized volatility of trailing daily log returns, capped "
    "at 25% per symbol (the ticket's max order rule). Unallocated weight stays in cash. "
    "Planning aid only; not advice. Rebalance manually with paper ticket orders."
)


def _annualized_vol(closes: dict[str, float], lookback: int, cls: str) -> tuple[float | None, int]:
    days = sorted(closes)[-(lookback + 1):]
    if len(days) < MIN_RETURNS + 1:
        return None, max(0, len(days) - 1)
    returns = _log_returns([closes[d] for d in days])
    sd = _stdev(returns)
    if sd is None or sd <= 1e-9:
        return None, len(returns)
    periods = 365.0 if cls == "crypto" else 252.0
    return float(sd * math.sqrt(periods)), len(returns)


def _capped_inverse_vol(vols: dict[str, float], cap: float) -> tuple[dict[str, float], float]:
    """Water-fill inverse-vol weights with a per-symbol cap. Returns (weights, cash_weight)."""
    free = set(vols)
    remaining = 1.0
    out: dict[str, float] = {}
    while free:
        inv_total = sum(1.0 / vols[s] for s in free)
        if inv_total <= 0:
            break
        tentative = {s: remaining * (1.0 / vols[s]) / inv_total for s in free}
        over = [s for s in free if tentative[s] > cap + 1e-12]
        if not over:
            for s in free:
                out[s] = tentative[s]
            remaining = 0.0
            break
        for s in over:
            out[s] = cap
            remaining -= cap
            free.remove(s)
    cash_weight = max(0.0, remaining)
    return out, cash_weight


def build_allocation_plan(
    providers: Any,
    watchlist: list[dict[str, Any]] | None,
    *,
    max_symbols: int = MAX_SYMBOLS,
    lookback: int = DEFAULT_LOOKBACK,
    max_weight: float = MAX_WEIGHT,
) -> dict[str, Any]:
    items = list(watchlist or [])[: max(1, int(max_symbols))]
    rows: list[dict[str, Any]] = []
    reasons: list[str] = []
    vols: dict[str, float] = {}
    meta: dict[str, dict[str, Any]] = {}
    for item in items:
        symbol = str(item.get("symbol") or "")
        cls = str(item.get("asset_class") or "").lower()
        name = str(item.get("name") or symbol)
        row: dict[str, Any] = {
            "symbol": symbol, "name": name, "asset_class": cls, "ok": False,
            "annualized_volatility": None, "weight": None, "risk_contribution": None,
            "observations": 0, "source": None, "error": None,
        }
        try:
            if cls == "crypto":
                bars = providers.crypto_candles(symbol, "1d")
            elif cls in {"stock", "etf"}:
                bars = providers.stock_candles(symbol, "1d")
            else:
                raise ValueError(f"unsupported asset class: {cls or '(empty)'}")
        except Exception as exc:  # noqa: BLE001 - one bad symbol must not stop the plan
            row["error"] = f"{type(exc).__name__}: {exc}"[:160]
            rows.append(row)
            reasons.append(f"{symbol}: {row['error']}")
            continue
        vol, obs = _annualized_vol(_date_closes(bars), lookback, cls)
        row["observations"] = obs
        if vol is None:
            row["error"] = "not enough daily history or zero volatility"
            reasons.append(f"{symbol}: {row['error']}")
            rows.append(row)
            continue
        row.update({"ok": True, "annualized_volatility": round(vol, 6), "source": "public daily candles"})
        vols[symbol] = vol
        meta[symbol] = row
        rows.append(row)

    if not vols:
        return {
            "rows": rows, "allocated_weight": 0.0, "cash_weight": 1.0, "max_weight": max_weight,
            "lookback_days": lookback, "reasons": reasons, "notes": NOTE,
            "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }

    weights, cash_weight = _capped_inverse_vol(vols, float(max_weight))
    total_risk = sum(weights[s] * vols[s] for s in weights)
    for symbol, weight in weights.items():
        row = meta[symbol]
        row["weight"] = round(weight, 6)
        row["risk_contribution"] = round(weight * vols[symbol] / total_risk, 6) if total_risk > 0 else None
    rows.sort(key=lambda r: (0 if r["ok"] else 1, -(r["weight"] or 0.0), r["symbol"]))
    if cash_weight > 1e-6:
        reasons.append(f"Cash weight {cash_weight * 100:.1f}% remains because of the {max_weight * 100:.0f}% per-symbol cap.")
    allocated = sum(r["weight"] or 0.0 for r in rows if r["ok"])
    return {
        "rows": rows, "allocated_weight": round(allocated, 6), "cash_weight": round(cash_weight, 6),
        "max_weight": max_weight, "lookback_days": lookback, "reasons": reasons, "notes": NOTE,
        "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


__all__ = ["MAX_WEIGHT", "build_allocation_plan"]
