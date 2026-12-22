"""Market-data ingestion workflow: fetch, validate, store, and log provenance."""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..config import Settings
from ..db import CANDLE_COLUMNS, FUNDING_COLUMNS, TICKER_COLUMNS, Database
from ..safety import PublicMarketClient
from ..utils import funding_symbol_for, new_id, timeframe_to_ms, utc_now_ms
from .client import MarketDataClient, MarketDataError
from .quality import quality_summary, run_quality_checks


def ingest_ohlcv(
    db: Database,
    client: MarketDataClient,
    *,
    symbol: str,
    timeframe: str,
    days: int,
    until_ms: int | None = None,
) -> int:
    started = utc_now_ms()
    run_id = new_id("run")
    since = started - int(days) * 86_400_000
    try:
        df = client.fetch_ohlcv_history(symbol, timeframe, since_ms=since, until_ms=until_ms, now_ms=started)
        checks = run_quality_checks(db, df, dataset="candles", run_id=run_id, now_ms=started)
        failed = [c for c in checks if c["status"] == "fail"]
        if failed:
            names = ", ".join(c["check_name"] for c in failed)
            raise MarketDataError(f"Data quality failed for {symbol} {timeframe}: {names}")
        stored = db.upsert_df("candles", df, CANDLE_COLUMNS)
        db.log_ingestion(
            component="ohlcv",
            source=client.exchange_id,
            symbol=symbol,
            timeframe=timeframe,
            status="ok",
            started_at=started,
            rows=stored,
            run_id=run_id,
            details={
                "requested_days": days,
                "first_ts": int(df["ts"].min()) if stored else None,
                "last_ts": int(df["ts"].max()) if stored else None,
                "quality": quality_summary(checks),
                "quote_volume": "derived as base volume * close when venue omits quote volume",
            },
        )
        return stored
    except Exception as exc:
        db.log_ingestion(
            component="ohlcv",
            source=client.exchange_id,
            symbol=symbol,
            timeframe=timeframe,
            status="error",
            started_at=started,
            rows=0,
            run_id=run_id,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise


def ingest_funding(
    db: Database,
    client: MarketDataClient,
    *,
    symbol: str,
    days: int,
    until_ms: int | None = None,
) -> int:
    started = utc_now_ms()
    run_id = new_id("run")
    since = started - int(days) * 86_400_000
    try:
        df = client.fetch_funding_history(symbol, since_ms=since, until_ms=until_ms, now_ms=started)
        checks = run_quality_checks(db, df, dataset="funding", run_id=run_id, now_ms=started)
        failed = [c for c in checks if c["status"] == "fail"]
        if failed:
            names = ", ".join(c["check_name"] for c in failed)
            raise MarketDataError(f"Data quality failed for funding {symbol}: {names}")
        stored = db.upsert_df("funding_rates", df, FUNDING_COLUMNS)
        db.log_ingestion(
            component="funding",
            source=client.exchange_id,
            symbol=symbol,
            status="ok",
            started_at=started,
            rows=stored,
            run_id=run_id,
            details={
                "requested_days": days,
                "first_ts": int(df["ts"].min()) if stored else None,
                "last_ts": int(df["ts"].max()) if stored else None,
                "quality": quality_summary(checks),
            },
        )
        return stored
    except Exception as exc:
        db.log_ingestion(
            component="funding",
            source=client.exchange_id,
            symbol=symbol,
            status="error",
            started_at=started,
            rows=0,
            run_id=run_id,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise


def ingest_ticker(db: Database, client: MarketDataClient, *, symbol: str) -> dict[str, Any]:
    started = utc_now_ms()
    try:
        row = client.snapshot_ticker(symbol, now_ms=started)
        db.upsert_rows("tickers", TICKER_COLUMNS, [row])
        db.log_ingestion(
            component="ticker",
            source=client.exchange_id,
            symbol=symbol,
            status="ok",
            started_at=started,
            rows=1,
            details={"ts": row["ts"], "bid": row["bid"], "ask": row["ask"], "last": row["last"]},
        )
        return row
    except Exception as exc:
        db.log_ingestion(
            component="ticker",
            source=client.exchange_id,
            symbol=symbol,
            status="error",
            started_at=started,
            rows=0,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise


def fetch_market_snapshot(
    settings: Settings,
    db: Database,
    *,
    client: MarketDataClient | None = None,
    funding_client: MarketDataClient | None = None,
    symbols: tuple[str, ...] | None = None,
    days: int | None = None,
    funding_days: int | None = None,
    include_funding: bool = True,
    include_tickers: bool = True,
) -> dict[str, Any]:
    """Fetch public OHLCV, funding, and ticker snapshots. Per-symbol errors are collected."""
    symbols = tuple(symbols or settings.symbols)
    days = int(days or settings.history_days)
    funding_days = int(funding_days or settings.funding_days)
    own_clients: list[MarketDataClient] = []
    if client is None:
        client = MarketDataClient(PublicMarketClient(settings.exchange))
        own_clients.append(client)
    if funding_client is None:
        if settings.funding_exchange == settings.exchange:
            funding_client = client
        else:
            funding_client = MarketDataClient(PublicMarketClient(settings.funding_exchange))
            own_clients.append(funding_client)

    summary: dict[str, Any] = {"candles": {}, "funding": {}, "tickers": {}, "errors": []}
    try:
        for symbol in symbols:
            try:
                summary["candles"][symbol] = ingest_ohlcv(
                    db, client, symbol=symbol, timeframe=settings.timeframe, days=days
                )
            except Exception as exc:  # noqa: BLE001 - collect and report per symbol
                summary["errors"].append({"kind": "candles", "symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            if include_tickers:
                try:
                    summary["tickers"][symbol] = ingest_ticker(db, client, symbol=symbol)
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append({"kind": "ticker", "symbol": symbol, "error": f"{type(exc).__name__}: {exc}"})
            if include_funding:
                fsym = funding_symbol_for(symbol) if settings.funding_exchange == "okx" else (
                    symbol if ":" in symbol else funding_symbol_for(symbol)
                )
                try:
                    summary["funding"][fsym] = ingest_funding(
                        db, funding_client, symbol=fsym, days=funding_days
                    )
                except Exception as exc:  # noqa: BLE001
                    summary["errors"].append({"kind": "funding", "symbol": fsym, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        for owned in own_clients:
            try:
                owned.close()
            except Exception:  # noqa: BLE001
                pass
    return summary


def verify_candles(
    db: Database,
    client: MarketDataClient,
    *,
    exchange: str,
    symbol: str,
    timeframe: str,
    bars: int = 10,
) -> dict[str, Any]:
    """Refetch recent closed candles from the venue and compare them with DuckDB.

    This is the independent data check: the stored rows must match public exchange data.
    """
    started = utc_now_ms()
    tf_ms = timeframe_to_ms(timeframe)
    raw = client.client.fetch_ohlcv(symbol, timeframe, limit=bars + 5)
    live_rows = {}
    for row in raw or []:
        ts = int(row[0])
        if ts + tf_ms <= started:
            live_rows[ts] = {
                "open": float(row[1]),
                "high": float(row[2]),
                "low": float(row[3]),
                "close": float(row[4]),
                "volume": float(row[5]),
            }
    live_ts = sorted(live_rows)[-bars:]
    stored = db.query(
        """
        SELECT ts, open, high, low, close, volume FROM candles
        WHERE exchange = ? AND symbol = ? AND timeframe = ? ORDER BY ts DESC LIMIT ?
        """,
        [exchange, symbol, timeframe, max(bars, len(live_ts))],
    )
    stored_by_ts = {int(r.ts): r for r in stored.itertuples(index=False)}
    mismatches: list[dict[str, Any]] = []
    missing: list[int] = []
    matched = 0
    tol = 1e-7
    for ts in live_ts:
        if ts not in stored_by_ts:
            missing.append(ts)
            continue
        rec = stored_by_ts[ts]
        diffs = {}
        for field in ("open", "high", "low", "close", "volume"):
            a = float(getattr(rec, field))
            b = float(live_rows[ts][field])
            denom = max(1.0, abs(b))
            if abs(a - b) / denom > tol:
                diffs[field] = {"db": a, "exchange": b}
        if diffs:
            mismatches.append({"ts": ts, "diffs": diffs})
        else:
            matched += 1
    ok = bool(live_ts) and not missing and not mismatches and matched == len(live_ts)
    result = {
        "exchange": exchange,
        "symbol": symbol,
        "timeframe": timeframe,
        "exchange_rows_checked": len(live_ts),
        "matched_rows": matched,
        "missing_in_db": missing,
        "mismatches": mismatches[:10],
        "ok": ok,
        "checked_at": started,
    }
    db.log_ingestion(
        component="verify_candles",
        source=exchange,
        symbol=symbol,
        timeframe=timeframe,
        status="ok" if ok else "warn",
        started_at=started,
        rows=matched,
        details={"exchange_rows_checked": len(live_ts), "missing": len(missing), "mismatches": len(mismatches)},
    )
    return result


__all__ = [
    "fetch_market_snapshot",
    "ingest_funding",
    "ingest_ohlcv",
    "ingest_ticker",
    "verify_candles",
]
