"""Causal anomaly tests: baseline exclusion, availability time, persistence."""

from __future__ import annotations

import numpy as np
import pandas as pd

from crypto_desk.anomalies.core import prior_robust_z
from crypto_desk.anomalies.funding import FundingParams, detect_funding_anomalies
from crypto_desk.anomalies.service import detect_all, list_anomalies
from crypto_desk.anomalies.volume import VolumeParams, detect_volume_anomalies
from crypto_desk.config import Settings
from crypto_desk.db import CANDLE_COLUMNS, FUNDING_COLUMNS
from crypto_desk.utils import funding_symbol_for

H = 3_600_000


def test_robust_z_baseline_excludes_current_value():
    rng = np.random.default_rng(7)
    base = 1.0 + rng.normal(0.0, 0.01, 60)
    s = pd.Series(list(base) + [0.5])
    z, med, scale = prior_robust_z(s, 30, 10)
    expected_median = float(np.median(base[30:60]))
    assert med.iloc[-1] == expected_median
    assert z.iloc[:10].isna().all()
    assert z.iloc[-1] < -10

    changed = s.copy()
    changed.iloc[-1] = 5.0
    z2, med2, scale2 = prior_robust_z(changed, 30, 10)
    assert med2.iloc[-1] == med.iloc[-1]
    assert scale2.iloc[-1] == scale.iloc[-1]
    assert z2.iloc[-1] > 10
    assert z2.iloc[-1] != z.iloc[-1]


def test_robust_z_handles_constant_baseline_and_short_history():
    s = pd.Series([1.0] * 10 + [2.0, 1.0])
    z, _, _ = prior_robust_z(s, 5, 5)
    assert z.iloc[-2] == 999.0
    assert z.iloc[-1] == 0.0
    short = pd.Series([1.0, 2.0, 3.0])
    z_short, _, _ = prior_robust_z(short, 5, 5)
    assert z_short.isna().all()


def _candles(n=260, seed=3, spike=True):
    rng = np.random.default_rng(seed)
    ts = [1_790_000_000_000 + i * H for i in range(n)]
    vol = rng.lognormal(mean=10.0, sigma=0.08, size=n)
    if spike:
        vol[-1] *= 20.0
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.2, n))
    return pd.DataFrame(
        {
            "ts": ts,
            "open": close,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": vol / close,
            "quote_volume": vol,
        }
    )


def test_volume_spike_detected_only_after_bar_close():
    df = _candles()
    params = VolumeParams(window=168, min_periods=48, z_threshold=3.5)
    out = detect_volume_anomalies(
        df, exchange="okx", symbol="BTC/USDT", timeframe="1h", params=params, now_ms=9_999
    )
    assert list(out["metric_ts"]) == [int(df["ts"].iloc[-1])]
    row = out.iloc[0]
    assert row["kind"] == "volume" and row["direction"] == "spike"
    assert row["score"] > 3.5
    assert row["available_at"] == int(df["ts"].iloc[-1]) + H
    assert row["metric_ts"] + H == row["available_at"]
    assert row["detected_at"] == 9999

    # No future data: before the spike bar closes, nothing about it is known.
    prefix = detect_volume_anomalies(
        df.iloc[:-1], exchange="okx", symbol="BTC/USDT", timeframe="1h", params=params, now_ms=9_999
    )
    assert prefix.empty

    # Deterministic ID and identical scores on rerun.
    again = detect_volume_anomalies(
        df, exchange="okx", symbol="BTC/USDT", timeframe="1h", params=params, now_ms=123456
    )
    assert again.iloc[0]["anomaly_id"] == row["anomaly_id"]
    assert again.iloc[0]["score"] == row["score"]


def test_volume_drought_direction_and_empty_input():
    df = _candles(spike=False)
    rng = np.random.default_rng(5)
    base = rng.lognormal(mean=10.0, sigma=0.05, size=259)
    df["volume"] = np.append(rng.lognormal(mean=10.0, sigma=0.05, size=259), base[-1] * 0.05) / df["close"]
    df["quote_volume"] = df["volume"] * df["close"]
    out = detect_volume_anomalies(df, exchange="okx", symbol="BTC/USDT", timeframe="1h")
    assert len(out) == 1
    assert out.iloc[0]["direction"] == "drought" and out.iloc[0]["score"] < -3.5
    empty = detect_volume_anomalies(pd.DataFrame(), exchange="okx", symbol="BTC/USDT", timeframe="1h")
    assert empty.empty


def _funding(n=80, last=0.002, seed=11):
    rng = np.random.default_rng(seed)
    rates = 0.0001 + rng.normal(0.0, 0.00005, n)
    rates[-1] = last
    ts = [1_790_000_000_000 + i * 8 * H for i in range(n)]
    return pd.DataFrame({"ts": ts, "rate": rates})


def test_funding_extreme_high_and_low_with_prior_baseline():
    params = FundingParams(window=60, min_periods=21, z_threshold=3.0)
    high = _funding(last=0.002)
    out = detect_funding_anomalies(
        high, exchange="okx", symbol="BTC/USDT:USDT", params=params, now_ms=5000
    )
    assert len(out) == 1
    row = out.iloc[0]
    assert row["direction"] == "high" and row["score"] > 3.0
    assert row["available_at"] == int(high["ts"].iloc[-1])
    assert row["baseline"] == float(high["rate"].iloc[-61:-1].median())

    low = _funding(last=-0.002)
    out_low = detect_funding_anomalies(
        low, exchange="okx", symbol="BTC/USDT:USDT", params=params, now_ms=5000
    )
    assert len(out_low) == 1 and out_low.iloc[0]["direction"] == "low"

    baseline_changed = high.copy()
    baseline_changed.loc[baseline_changed.index[-1], "rate"] = 0.0002
    clean = detect_funding_anomalies(
        baseline_changed, exchange="okx", symbol="BTC/USDT:USDT", params=params, now_ms=5000
    )
    assert clean.empty


def test_service_persists_idempotently_and_links_provenance(db):
    settings = Settings(exchange="okx", funding_exchange="okx", symbols=("BTC/USDT",))
    candles = _candles()
    candles["exchange"] = "okx"
    candles["symbol"] = "BTC/USDT"
    candles["timeframe"] = "1h"
    candles["trades"] = None
    candles["fetched_at"] = 1
    db.upsert_df("candles", candles, CANDLE_COLUMNS)

    funding = _funding()
    funding["exchange"] = "okx"
    funding["symbol"] = funding_symbol_for("BTC/USDT")
    funding["mark_price"] = None
    funding["fetched_at"] = 1
    db.upsert_df("funding_rates", funding, FUNDING_COLUMNS)

    first = detect_all(settings, db, now_ms=123_456)
    second = detect_all(settings, db, now_ms=123_456)
    assert first["volume"]["BTC/USDT"] == 1
    assert first["funding"]["BTC/USDT:USDT"] == 1
    assert first["total"] == 2
    assert second["total"] == first["total"]
    total_rows = int(db.scalar("SELECT COUNT(*) FROM anomalies"))
    assert total_rows == 2
    kinds = {r["kind"] for r in list_anomalies(db)}
    assert kinds == {"volume", "funding"}
    run = db.query("SELECT component, rows, status FROM ingestion_runs WHERE component = 'anomaly_detection' ORDER BY finished_at")
    assert len(run) == 2 and int(run.iloc[-1]["rows"]) == 2 and run.iloc[-1]["status"] == "ok"
