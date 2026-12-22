"""Normalized public market-data client built on the safe CCXT wrapper."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from ..safety import PublicMarketClient
from ..utils import timeframe_to_ms, utc_now_ms


class MarketDataError(RuntimeError):
    """Raised when public market data is missing or malformed."""


def _finite_positive(value: Any, name: str) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise MarketDataError(f"Missing or non-numeric {name}: {value!r}") from exc
    if not math.isfinite(out) or out <= 0:
        raise MarketDataError(f"{name} must be finite and positive, got {value!r}")
    return out


class MarketDataClient:
    """Fetches closed OHLCV bars, funding history, and live tickers from public endpoints."""

    def __init__(self, client: PublicMarketClient, page_limit: int = 300) -> None:
        self.client = client
        self.page_limit = int(page_limit)
        self.exchange_id = client.exchange_id

    def close(self) -> None:
        self.client.close()

    def fetch_ohlcv_history(
        self,
        symbol: str,
        timeframe: str,
        since_ms: int,
        until_ms: int | None = None,
        max_calls: int = 60,
        now_ms: int | None = None,
    ) -> pd.DataFrame:
        """Paginate forward and return only fully closed bars.

        A candle is usable only after its close time (open ts + timeframe). Open candles are
        dropped, so a signal computed from this frame never sees an unfinished bar.
        """
        tf_ms = timeframe_to_ms(timeframe)
        now = int(now_ms if now_ms is not None else utc_now_ms())
        hard_end = int(until_ms) if until_ms is not None else now
        cutoff = min(now, hard_end)
        cursor = int(since_ms)
        collected: dict[int, list[Any]] = {}
        exhausted_call_limit = True
        for _ in range(max_calls):
            rows = self.client.fetch_ohlcv(symbol, timeframe, since=cursor, limit=self.page_limit)
            if not rows:
                exhausted_call_limit = False
                break
            timestamps = []
            added = 0
            for row in rows:
                if len(row) < 6:
                    continue
                ts = int(row[0])
                timestamps.append(ts)
                if ts not in collected:
                    collected[ts] = row
                    added += 1
            if not timestamps:
                exhausted_call_limit = False
                break
            newest = max(timestamps)
            # The newest bar may still be open; keep paging only if it is closed.
            if newest + tf_ms > cutoff:
                exhausted_call_limit = False
                break
            next_cursor = newest + tf_ms
            if next_cursor <= cursor or added == 0:
                exhausted_call_limit = False
                break
            cursor = next_cursor
        else:
            exhausted_call_limit = bool(collected) and max(collected) + tf_ms <= cutoff
        if exhausted_call_limit and collected:
            raise MarketDataError(
                f"OHLCV pagination hit max_calls={max_calls} for {symbol} {timeframe} before "
                f"the requested range ended at {cutoff}; raise max_calls or shorten the history window"
            )
        fetched_at = now
        records = []
        for ts in sorted(collected):
            row = collected[ts]
            if ts < since_ms or ts + tf_ms > cutoff:
                continue
            open_, high, low, close, volume = (float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5]))
            if not all(math.isfinite(x) for x in (open_, high, low, close, volume)):
                continue
            # CCXT's normalized OHLCV has no quote volume for OKX. Derive a dollar-volume
            # estimate from real base volume and close. Base volume stays the raw venue value.
            quote_volume = volume * close
            records.append(
                {
                    "exchange": self.exchange_id,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "ts": ts,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                    "quote_volume": quote_volume,
                    "trades": None,
                    "fetched_at": fetched_at,
                }
            )
        columns = [
            "exchange",
            "symbol",
            "timeframe",
            "ts",
            "open",
            "high",
            "low",
            "close",
            "volume",
            "quote_volume",
            "trades",
            "fetched_at",
        ]
        return pd.DataFrame(records, columns=columns)

    def fetch_funding_history(
        self,
        symbol: str,
        since_ms: int,
        until_ms: int | None = None,
        max_calls: int = 40,
        now_ms: int | None = None,
    ) -> pd.DataFrame:
        """Paginate public funding-rate history. Rates settle every 8h on OKX swaps."""
        now = int(now_ms if now_ms is not None else utc_now_ms())
        cutoff = min(now, int(until_ms)) if until_ms is not None else now
        cursor = int(since_ms)
        collected: dict[int, dict[str, Any]] = {}
        for _ in range(max_calls):
            rows = self.client.fetch_funding_rate_history(symbol, since=cursor, limit=100)
            if not rows:
                break
            added = 0
            newest = cursor
            for row in rows:
                ts = int(row["timestamp"])
                newest = max(newest, ts)
                if ts not in collected:
                    collected[ts] = row
                    added += 1
            next_cursor = newest + 1
            if next_cursor <= cursor or added == 0 or newest >= cutoff - 8 * 3_600_000:
                break
            cursor = next_cursor
        records = []
        for ts in sorted(collected):
            if ts > cutoff:
                continue
            row = collected[ts]
            rate = row.get("fundingRate")
            if rate is None:
                rate = (row.get("info") or {}).get("fundingRate")
            try:
                rate_f = float(rate)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(rate_f):
                continue
            mark = row.get("markPrice")
            if mark is None:
                mark = (row.get("info") or {}).get("markPrice")
            try:
                mark_f = float(mark) if mark is not None else None
            except (TypeError, ValueError):
                mark_f = None
            records.append(
                {
                    "exchange": self.exchange_id,
                    "symbol": symbol,
                    "ts": ts,
                    "rate": rate_f,
                    "mark_price": mark_f if mark_f and math.isfinite(mark_f) else None,
                    "fetched_at": now,
                }
            )
        return pd.DataFrame(records, columns=["exchange", "symbol", "ts", "rate", "mark_price", "fetched_at"])

    def snapshot_ticker(self, symbol: str, now_ms: int | None = None) -> dict[str, Any]:
        """Return a validated top-of-book snapshot. Requires real bid, ask, and last."""
        fetched_at = int(now_ms if now_ms is not None else utc_now_ms())
        ticker = self.client.fetch_ticker(symbol)
        bid = _finite_positive(ticker.get("bid"), "bid")
        ask = _finite_positive(ticker.get("ask"), "ask")
        last = _finite_positive(ticker.get("last"), "last")
        if ask < bid:
            raise MarketDataError(f"Crossed book for {symbol}: bid={bid} ask={ask}")
        ts = ticker.get("timestamp")
        ts = int(ts) if ts else fetched_at
        return {
            "exchange": self.exchange_id,
            "symbol": symbol,
            "ts": ts,
            "bid": bid,
            "ask": ask,
            "last": last,
            "base_volume": float(ticker.get("baseVolume") or 0.0) or None,
            "quote_volume": float(ticker.get("quoteVolume") or 0.0) or None,
            "fetched_at": fetched_at,
        }
