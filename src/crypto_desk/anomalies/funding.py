"""Funding anomaly detector using a causal robust z-score over settled funding rates."""

from __future__ import annotations

from dataclasses import asdict, dataclass

import pandas as pd

from ..utils import json_dumps, stable_hash, utc_now_ms
from .core import prior_robust_z

ANOMALY_COLUMNS = [
    "anomaly_id",
    "detected_at",
    "available_at",
    "metric_ts",
    "exchange",
    "symbol",
    "kind",
    "direction",
    "value",
    "score",
    "baseline",
    "threshold",
    "method",
    "params_json",
]


@dataclass(frozen=True)
class FundingParams:
    window: int = 90           # prior settlements (~30 days at 8h spacing)
    min_periods: int = 21      # ~7 days before the first possible signal
    z_threshold: float = 3.0
    method: str = "prior_median_mad_funding_v1"


def detect_funding_anomalies(
    funding: pd.DataFrame,
    *,
    exchange: str,
    symbol: str,
    params: FundingParams | None = None,
    now_ms: int | None = None,
) -> pd.DataFrame:
    """Flag extreme settled funding rates. `available_at` equals the settlement timestamp.

    Positive extreme = crowded longs (high funding). Negative extreme = crowded shorts.
    """
    params = params or FundingParams()
    now = int(now_ms if now_ms is not None else utc_now_ms())
    if funding is None or funding.empty or "ts" not in funding.columns or "rate" not in funding.columns:
        return pd.DataFrame(columns=ANOMALY_COLUMNS)
    df = funding.loc[:, ["ts", "rate"]].sort_values("ts").drop_duplicates("ts").reset_index(drop=True)
    rates = df["rate"].astype(float)
    z, median_rate, _ = prior_robust_z(rates, params.window, params.min_periods)
    mask = z.notna() & (z.abs() >= params.z_threshold)
    rows = []
    for i in df.index[mask]:
        score = float(z.iloc[i])
        rows.append(
            {
                "anomaly_id": "anom_" + stable_hash(["funding", exchange, symbol, params.method, int(df["ts"].iloc[i])], 20),
                "detected_at": now,
                "available_at": int(df["ts"].iloc[i]),
                "metric_ts": int(df["ts"].iloc[i]),
                "exchange": exchange,
                "symbol": symbol,
                "kind": "funding",
                "direction": "high" if score > 0 else "low",
                "value": float(rates.iloc[i]),
                "score": score,
                "baseline": float(median_rate.iloc[i]),
                "threshold": float(params.z_threshold),
                "method": params.method,
                "params_json": json_dumps(asdict(params)),
            }
        )
    return pd.DataFrame(rows, columns=ANOMALY_COLUMNS)
