"""Causal feature engineering.

Every feature for a candle is computed from information available at that candle's close
(open timestamp + timeframe). Rolling baselines are shifted by one step, so the current
bar is never part of its own baseline. Funding and news are merged with merge_asof on
timestamps that are <= the candle close.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from ..anomalies.core import prior_robust_z
from ..utils import periods_per_year, timeframe_to_ms

SMA_WINDOWS = (10, 20, 30, 50, 100, 200)
RV_WINDOWS = (24, 72, 168, 720)
DONCHIAN_WINDOWS = (12, 24, 48, 72)
RSI_PERIODS = (7, 14)
VOLUME_Z_WINDOWS = (24, 72)
MOMENTUM_WINDOWS = (4, 12)
FUNDING_WINDOWS = (72, 168)
ATR_PERIOD = 14


def _rsi(close: pd.Series, period: int) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    rsi = rsi.where(avg_loss != 0, 100.0)
    rsi = rsi.where(~((avg_loss == 0) & (avg_gain == 0)), 50.0)
    enough = pd.Series(np.arange(len(close)) >= period, index=close.index)
    return rsi.where(enough).rename(f"rsi_{period}")


def _atr(df: pd.DataFrame, period: int = ATR_PERIOD) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            df["high"] - df["low"],
            (df["high"] - prev_close).abs(),
            (df["low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period, min_periods=period).mean().rename(f"atr_{period}")


def build_features(
    candles: pd.DataFrame,
    *,
    timeframe: str,
    funding: pd.DataFrame | None = None,
    sentiment_buckets: pd.DataFrame | None = None,
    funding_lookback: int = 720,
) -> pd.DataFrame:
    """Return candles plus causal features. Input candles may contain closed bars only."""
    required = ["ts", "open", "high", "low", "close", "volume"]
    if candles is None or candles.empty:
        return pd.DataFrame(columns=required + ["quote_volume"])
    missing = [c for c in required if c not in candles.columns]
    if missing:
        raise ValueError(f"Candle frame is missing columns: {missing}")
    df = candles.copy()
    df["ts"] = df["ts"].astype("int64")
    df = df.sort_values("ts").drop_duplicates("ts", keep="last").reset_index(drop=True)
    for col in ("open", "high", "low", "close", "volume"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    if "quote_volume" not in df.columns:
        df["quote_volume"] = df["volume"] * df["close"]
    df["quote_volume"] = pd.to_numeric(df["quote_volume"], errors="coerce").astype(float)

    tf_ms = timeframe_to_ms(timeframe)
    ppy = periods_per_year(timeframe)
    decision_ts = df["ts"] + tf_ms  # the candle is closed and its features exist at this time

    # --- price / trend / volatility -------------------------------------------------
    close = df["close"]
    df["ret_1"] = close.pct_change(fill_method=None)
    for n in SMA_WINDOWS:
        df[f"sma_{n}"] = close.rolling(n, min_periods=n).mean()
    for n in RV_WINDOWS:
        df[f"rv_{n}"] = df["ret_1"].rolling(n, min_periods=n).std(ddof=0) * np.sqrt(ppy)
    for n in DONCHIAN_WINDOWS:
        df[f"donchian_high_{n}"] = df["high"].shift(1).rolling(n, min_periods=n).max()
        df[f"donchian_low_{n}"] = df["low"].shift(1).rolling(n, min_periods=n).min()
    df[f"atr_{ATR_PERIOD}"] = _atr(df, ATR_PERIOD)
    for period in RSI_PERIODS:
        df[f"rsi_{period}"] = _rsi(close, period)
    for n in MOMENTUM_WINDOWS:
        df[f"mom_{n}"] = close.pct_change(n, fill_method=None)

    # --- volume anomaly feature (baseline is strictly prior bars) --------------------
    dollar = df["quote_volume"].where(df["quote_volume"] > 0, df["volume"] * close)
    log_dollar = np.log1p(dollar.where(dollar > 0))
    for n in VOLUME_Z_WINDOWS:
        z, _, _ = prior_robust_z(log_dollar, n, max(6, n // 2))
        df[f"volume_z_{n}"] = z

    # --- funding (settled rates, merged at or before candle close) -------------------
    df["funding_rate"] = np.nan
    for w in FUNDING_WINDOWS:
        df[f"funding_mean_{w}"] = np.nan
        df[f"funding_z_{w}"] = np.nan
    if funding is not None and not funding.empty and {"ts", "rate"}.issubset(funding.columns):
        fd = funding.loc[:, ["ts", "rate"]].copy()
        fd["ts"] = pd.to_numeric(fd["ts"], errors="coerce")
        fd["rate"] = pd.to_numeric(fd["rate"], errors="coerce")
        fd = fd.dropna().sort_values("ts").drop_duplicates("ts", keep="last")
        if not fd.empty:
            fd = fd.rename(columns={"ts": "funding_ts", "rate": "funding_rate"})
            left = pd.DataFrame({"decision_ts": decision_ts})
            merged = pd.merge_asof(
                left.sort_values("decision_ts"),
                fd.sort_values("funding_ts"),
                left_on="decision_ts",
                right_on="funding_ts",
                direction="backward",
                allow_exact_matches=True,
            )
            df["funding_rate"] = merged["funding_rate"].to_numpy()
        rate = df["funding_rate"]
        prior_rate = rate.shift(1)
        for w in FUNDING_WINDOWS:
            min_periods = max(8, w // 3)
            mean = prior_rate.rolling(w, min_periods=min_periods).mean()
            std = prior_rate.rolling(w, min_periods=min_periods).std(ddof=0)
            df[f"funding_mean_{w}"] = mean
            df[f"funding_z_{w}"] = (rate - mean) / std.where(std > 1e-12)

    # --- news sentiment buckets (visible only after the bucket end) -----------------
    df["news_sentiment"] = np.nan
    df["news_count"] = 0
    if (
        sentiment_buckets is not None
        and not sentiment_buckets.empty
        and {"bucket_end_ts", "mean_sentiment", "n_articles"}.issubset(sentiment_buckets.columns)
    ):
        nb = sentiment_buckets.loc[:, ["bucket_end_ts", "mean_sentiment", "n_articles"]].copy()
        nb["bucket_end_ts"] = pd.to_numeric(nb["bucket_end_ts"], errors="coerce")
        nb["mean_sentiment"] = pd.to_numeric(nb["mean_sentiment"], errors="coerce")
        nb["n_articles"] = pd.to_numeric(nb["n_articles"], errors="coerce")
        nb = nb.dropna(subset=["bucket_end_ts"]).sort_values("bucket_end_ts").drop_duplicates("bucket_end_ts", keep="last")
        if not nb.empty:
            nb = nb.rename(
                columns={
                    "bucket_end_ts": "news_available_ts",
                    "mean_sentiment": "news_sentiment",
                    "n_articles": "news_count",
                }
            )
            left = pd.DataFrame({"decision_ts": decision_ts})
            merged = pd.merge_asof(
                left.sort_values("decision_ts"),
                nb.sort_values("news_available_ts"),
                left_on="decision_ts",
                right_on="news_available_ts",
                direction="backward",
                allow_exact_matches=True,
            )
            df["news_sentiment"] = merged["news_sentiment"].to_numpy()
            counts = merged["news_count"].fillna(0.0).to_numpy()
            df["news_count"] = counts.astype(int)

    return df


FEATURE_COLUMNS = (
    ["ret_1"]
    + [f"sma_{n}" for n in SMA_WINDOWS]
    + [f"rv_{n}" for n in RV_WINDOWS]
    + [f"donchian_high_{n}" for n in DONCHIAN_WINDOWS]
    + [f"donchian_low_{n}" for n in DONCHIAN_WINDOWS]
    + [f"atr_{ATR_PERIOD}"]
    + [f"rsi_{n}" for n in RSI_PERIODS]
    + [f"mom_{n}" for n in MOMENTUM_WINDOWS]
    + [f"volume_z_{n}" for n in VOLUME_Z_WINDOWS]
    + ["funding_rate"]
    + [f"funding_mean_{w}" for w in FUNDING_WINDOWS]
    + [f"funding_z_{w}" for w in FUNDING_WINDOWS]
    + ["news_sentiment", "news_count"]
)
