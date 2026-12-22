"""Volume anomaly detector using a causal robust z-score on log dollar volume."""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

from ..utils import json_dumps, stable_hash, timeframe_to_ms, utc_now_ms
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
class VolumeParams:
    window: int = 168          # prior hourly bars (7 days)
    min_periods: int = 48      # 2 days before the first possible signal
    z_threshold: float = 3.5
    method: str = "prior_median_mad_log_quote_volume_v1"


def detect_volume_anomalies(
    candles: pd.DataFrame,
    *,
    exchange: str,
    symbol: str,
    timeframe: str,
    params: VolumeParams | None = None,
    now_ms: int | None = None,
) -> pd.DataFrame:
    """Return spike/drought rows. `available_at` is the bar close, never earlier.

    `candles` must contain closed bars only (the ingestion layer enforces this). The
    detector uses no data after bar i to score bar i.
    """
    params = params or VolumeParams()
    now = int(now_ms if now_ms is not None else utc_now_ms())
    cols = ["ts", "close", "volume", "quote_volume"]
    if candles is None or candles.empty or any(c not in candles.columns for c in cols):
        return pd.DataFrame(columns=ANOMALY_COLUMNS)
    df = candles.loc[:, cols].sort_values("ts").reset_index(drop=True)
    close = df["close"].astype(float)
    volume = df["volume"].astype(float)
    quote = df["quote_volume"].astype(float)
    dollar = quote.where(quote > 0, volume * close)
    x = np.log1p(dollar.where(dollar > 0))
    z, median_log, _ = prior_robust_z(x, params.window, params.min_periods)
    baseline = np.expm1(median_log)
    tf_ms = timeframe_to_ms(timeframe)
    mask = z.notna() & (z.abs() >= params.z_threshold)
    rows = []
    for i in df.index[mask]:
        score = float(z.iloc[i])
        rows.append(
            {
                "anomaly_id": "anom_" + stable_hash(["volume", exchange, symbol, params.method, int(df["ts"].iloc[i])], 20),
                "detected_at": now,
                "available_at": int(df["ts"].iloc[i]) + tf_ms,
                "metric_ts": int(df["ts"].iloc[i]),
                "exchange": exchange,
                "symbol": symbol,
                "kind": "volume",
                "direction": "spike" if score > 0 else "drought",
                "value": float(dollar.iloc[i]),
                "score": score,
                "baseline": float(baseline.iloc[i]),
                "threshold": float(params.z_threshold),
                "method": params.method,
                "params_json": json_dumps(asdict(params)),
            }
        )
    return pd.DataFrame(rows, columns=ANOMALY_COLUMNS)
