"""Automated data-quality checks. Results are stored in DuckDB with the ingestion run."""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..db import Database
from ..utils import json_dumps, new_id, timeframe_to_ms, utc_now_ms


def run_quality_checks(
    db: Database,
    df: pd.DataFrame,
    *,
    dataset: str,
    run_id: str | None = None,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Check one normalized dataset and persist pass/warn/fail rows."""
    now = int(now_ms if now_ms is not None else utc_now_ms())
    run_id = run_id or new_id("run")
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, value: float, details: Any = None) -> None:
        checks.append(
            {
                "check_id": new_id("dq"),
                "run_id": run_id,
                "dataset": dataset,
                "exchange": None,
                "symbol": None,
                "timeframe": None,
                "ts": now,
                "check_name": name,
                "status": status,
                "value": float(value),
                "details_json": json_dumps(details or {}),
            }
        )

    if df is None or df.empty:
        add("non_empty", "fail", 0, {"message": "No rows returned"})
        _persist(db, checks)
        return checks

    first = df.iloc[0]
    for check in checks:
        check["exchange"] = first.get("exchange")
        check["symbol"] = first.get("symbol")
        check["timeframe"] = first.get("timeframe")

    n = len(df)
    add("non_empty", "pass", n)

    if dataset == "candles":
        ts = df["ts"].astype("int64")
        tf_ms = timeframe_to_ms(str(first.get("timeframe")))
        duplicates = int(ts.duplicated().sum())
        add("unique_timestamps", "pass" if duplicates == 0 else "fail", duplicates)
        sorted_ok = bool(ts.is_monotonic_increasing)
        add("sorted_timestamps", "pass" if sorted_ok else "fail", 0 if sorted_ok else 1)

        high = df["high"].astype(float)
        low = df["low"].astype(float)
        open_ = df["open"].astype(float)
        close = df["close"].astype(float)
        volume = df["volume"].astype(float)
        bounds_ok = (
            (high >= open_)
            & (high >= close)
            & (high >= low)
            & (low <= open_)
            & (low <= close)
        )
        violations = int((~bounds_ok).sum())
        add("ohlc_bounds", "pass" if violations == 0 else "fail", violations)
        non_positive = int(((open_ <= 0) | (high <= 0) | (low <= 0) | (close <= 0)).sum())
        add("positive_prices", "pass" if non_positive == 0 else "fail", non_positive)
        negative_volume = int((volume < 0).sum())
        add("non_negative_volume", "pass" if negative_volume == 0 else "fail", negative_volume)

        if n > 1:
            min_ts, max_ts = int(ts.min()), int(ts.max())
            expected = (max_ts - min_ts) // tf_ms + 1
            missing = int(max(0, expected - n))
            share = missing / expected if expected else 0.0
            gap_status = "pass" if missing == 0 else ("warn" if share <= 0.02 else "fail")
            add("gap_check", gap_status, missing, {"expected_bars": int(expected), "missing_bars": missing})
        else:
            add("gap_check", "pass", 0)

        closed_ok = bool(((ts + tf_ms) <= now).all())
        add("closed_bars_only", "pass" if closed_ok else "fail", 0 if closed_ok else 1)
        latest_close = int(ts.max()) + tf_ms
        age_hours = max(0.0, (now - latest_close) / 3_600_000)
        stale_limit_hours = max(2.0, 2.0 * tf_ms / 3_600_000)
        add("freshness", "pass" if age_hours <= stale_limit_hours else "warn", age_hours)

    elif dataset == "funding":
        ts = df["ts"].astype("int64")
        duplicates = int(ts.duplicated().sum())
        add("unique_timestamps", "pass" if duplicates == 0 else "fail", duplicates)
        sorted_ok = bool(ts.is_monotonic_increasing)
        add("sorted_timestamps", "pass" if sorted_ok else "fail", 0 if sorted_ok else 1)
        rates = df["rate"].astype(float)
        bad = int((~rates.map(lambda x: abs(x) < 0.05)).sum())
        add("plausible_funding_rates", "pass" if bad == 0 else "warn", bad)
        gaps = []
        stamps = sorted(ts.tolist())
        for a, b in zip(stamps, stamps[1:]):
            gaps.append(int((b - a) / 3_600_000))
        usual = sorted(set(gaps)) if gaps else []
        add(
            "settlement_spacing_hours",
            "pass" if all(g == 8 for g in gaps) else "warn",
            len(gaps),
            {"observed_hours": usual[:10]},
        )

    _persist(db, checks)
    return checks


def _persist(db: Database, checks: list[dict[str, Any]]) -> None:
    if not checks:
        return
    db.upsert_rows(
        "data_quality",
        [
            "check_id",
            "run_id",
            "dataset",
            "exchange",
            "symbol",
            "timeframe",
            "ts",
            "check_name",
            "status",
            "value",
            "details_json",
        ],
        checks,
    )


def quality_summary(checks: list[dict[str, Any]]) -> str:
    if not checks:
        return "no checks"
    counts: dict[str, int] = {}
    for check in checks:
        counts[check["status"]] = counts.get(check["status"], 0) + 1
    return ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
