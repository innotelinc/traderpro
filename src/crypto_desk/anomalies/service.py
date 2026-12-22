"""Run anomaly detectors on stored data and persist results."""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..db import Database
from ..utils import funding_symbol_for, json_dumps, new_id, utc_now_ms
from .funding import ANOMALY_COLUMNS, FundingParams, detect_funding_anomalies
from .volume import VolumeParams, detect_volume_anomalies


def _replace_for_series(
    db: Database,
    *,
    kind: str,
    exchange: str,
    symbol: str,
    method: str,
    frame,
) -> int:
    with db.session() as con:
        con.execute(
            "DELETE FROM anomalies WHERE kind = ? AND exchange = ? AND symbol = ? AND method = ?",
            [kind, exchange, symbol, method],
        )
        if frame is not None and not frame.empty:
            con.register("_anomaly_frame", frame[ANOMALY_COLUMNS])
            con.execute(f"INSERT OR REPLACE INTO anomalies ({', '.join(ANOMALY_COLUMNS)}) SELECT {', '.join(ANOMALY_COLUMNS)} FROM _anomaly_frame")
            con.unregister("_anomaly_frame")
    return 0 if frame is None else int(len(frame))


def detect_all(
    settings: Settings,
    db: Database,
    *,
    symbols: tuple[str, ...] | None = None,
    volume_params: VolumeParams | None = None,
    funding_params: FundingParams | None = None,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Recompute volume and funding anomalies for configured symbols."""
    started = int(now_ms if now_ms is not None else utc_now_ms())
    vparams = volume_params or VolumeParams()
    fparams = funding_params or FundingParams()
    symbols = tuple(symbols or settings.symbols)
    counts: dict[str, Any] = {
        "volume": {}, "funding": {}, "total": 0, "volume_total": 0, "funding_total": 0, "skipped": [],
    }
    for symbol in symbols:
        candles = db.query(
            """
            SELECT ts, open, high, low, close, volume, quote_volume
            FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ? ORDER BY ts
            """,
            [settings.exchange, symbol, settings.timeframe],
        )
        v = detect_volume_anomalies(
            candles,
            exchange=settings.exchange,
            symbol=symbol,
            timeframe=settings.timeframe,
            params=vparams,
            now_ms=started,
        )
        n_v = _replace_for_series(
            db, kind="volume", exchange=settings.exchange, symbol=symbol, method=vparams.method, frame=v
        )
        counts["volume"][symbol] = n_v
        counts["volume_total"] += n_v
        counts["total"] += n_v
        if candles.empty:
            counts["skipped"].append({"symbol": symbol, "kind": "volume", "reason": "no candles"})

        fsym = (
            funding_symbol_for(symbol)
            if settings.funding_exchange == "okx"
            else (symbol if ":" in symbol else funding_symbol_for(symbol))
        )
        funding = db.query(
            "SELECT ts, rate FROM funding_rates WHERE exchange = ? AND symbol = ? ORDER BY ts",
            [settings.funding_exchange, fsym],
        )
        f = detect_funding_anomalies(
            funding,
            exchange=settings.funding_exchange,
            symbol=fsym,
            params=fparams,
            now_ms=started,
        )
        n_f = _replace_for_series(
            db, kind="funding", exchange=settings.funding_exchange, symbol=fsym, method=fparams.method, frame=f
        )
        counts["funding"][fsym] = n_f
        counts["funding"][symbol] = n_f
        counts["funding_total"] += n_f
        counts["total"] += n_f
        if funding.empty:
            counts["skipped"].append({"symbol": fsym, "kind": "funding", "reason": "no funding history"})

    db.log_ingestion(
        component="anomaly_detection",
        source="duckdb",
        status="ok",
        started_at=started,
        rows=int(counts["total"]),
        details=json_dumps({"volume": {k: v for k, v in counts["volume"].items()},
                            "funding": counts["funding"], "skipped": counts["skipped"]}),
    )
    return counts


def list_anomalies(db: Database, *, kind: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    sql = "SELECT * FROM anomalies"
    params: list[Any] = []
    if kind:
        sql += " WHERE kind = ?"
        params.append(kind)
    sql += " ORDER BY COALESCE(available_at, metric_ts) DESC, score DESC LIMIT ?"
    params.append(int(limit))
    frame = db.query(sql, params)
    return frame.to_dict(orient="records")
