"""Load research frames from DuckDB and attach causal features."""

from __future__ import annotations

import hashlib
from typing import Any

import pandas as pd

from .config import Settings
from .db import Database
from .strategies.features import build_features
from .utils import funding_symbol_for


def load_candles(
    db: Database,
    *,
    exchange: str,
    symbol: str,
    timeframe: str,
    end_ms: int | None = None,
) -> pd.DataFrame:
    sql = """
        SELECT exchange, symbol, timeframe, ts, open, high, low, close, volume, quote_volume, trades, fetched_at
        FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ?
    """
    params: list[Any] = [exchange, symbol, timeframe]
    if end_ms is not None:
        sql += " AND ts <= ?"
        params.append(int(end_ms))
    sql += " ORDER BY ts"
    return db.query(sql, params)


def load_funding(db: Database, *, exchange: str, spot_symbol: str) -> pd.DataFrame:
    swap_symbol = funding_symbol_for(spot_symbol)
    return db.query(
        "SELECT ts, rate, mark_price FROM funding_rates WHERE exchange = ? AND symbol = ? ORDER BY ts",
        [exchange, swap_symbol],
    )


def load_sentiment_buckets(db: Database) -> pd.DataFrame:
    return db.query(
        "SELECT bucket_ts, bucket_end_ts, n_articles, mean_sentiment, positive, negative, neutral "
        "FROM sentiment_buckets ORDER BY bucket_ts"
    )


def load_feature_frame(
    db: Database,
    settings: Settings,
    *,
    symbol: str,
    exchange: str | None = None,
    funding_exchange: str | None = None,
    end_ms: int | None = None,
) -> pd.DataFrame:
    exchange = exchange or settings.exchange
    funding_exchange = funding_exchange or settings.funding_exchange
    candles = load_candles(db, exchange=exchange, symbol=symbol, timeframe=settings.timeframe, end_ms=end_ms)
    if candles.empty:
        return candles
    funding = load_funding(db, exchange=funding_exchange, spot_symbol=symbol)
    buckets = load_sentiment_buckets(db)
    return build_features(candles, timeframe=settings.timeframe, funding=funding, sentiment_buckets=buckets)


FINGERPRINT_COLUMNS = (
    "ts", "open", "high", "low", "close", "volume", "quote_volume",
    "funding_rate", "news_sentiment", "news_count",
)


def _fingerprint_token(value: Any) -> str:
    if value is None:
        return ""
    try:
        if bool(pd.isna(value)):
            return "nan"
    except (TypeError, ValueError):
        pass
    return repr(float(value))


def frame_fingerprint(df: pd.DataFrame) -> str:
    """Stable hash of market input rows plus merged funding and sentiment inputs.

    Raw candles hash price/volume/time columns; feature frames also hash `funding_rate`,
    `news_sentiment`, and `news_count`, so changing any strategy input changes the fingerprint.
    """
    if df is None or df.empty:
        return hashlib.sha256(b"empty").hexdigest()[:24]
    use = [c for c in FINGERPRINT_COLUMNS if c in df.columns]
    hasher = hashlib.sha256()
    for row in df[use].itertuples(index=False, name=None):
        parts = [str(int(v)) if col == "ts" else _fingerprint_token(v) for col, v in zip(use, row)]
        hasher.update("|".join(parts).encode())
        hasher.update(b"\n")
    return hasher.hexdigest()[:24]
