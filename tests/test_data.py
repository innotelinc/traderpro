"""Offline tests for market-data normalization, quality checks, and ingestion."""

from __future__ import annotations

import pandas as pd
import pytest

from crypto_desk.data.client import MarketDataClient, MarketDataError
from crypto_desk.data.market import ingest_ohlcv, verify_candles
from crypto_desk.data.quality import run_quality_checks

H = 3_600_000


class FakePublic:
    """Minimal paginated public endpoint for tests."""

    def __init__(self, ohlcv_rows=None, funding_rows=None, ticker=None):
        self.exchange_id = "fake"
        self.ohlcv_rows = ohlcv_rows or []
        self.funding_rows = funding_rows or []
        self.ticker = ticker or {}
        self.calls = 0

    def fetch_ohlcv(self, symbol, timeframe, since=None, limit=None):
        self.calls += 1
        rows = [r for r in self.ohlcv_rows if since is None or r[0] >= since]
        return rows[: int(limit or 100)]

    def fetch_funding_rate_history(self, symbol, since=None, limit=None):
        rows = [r for r in self.funding_rows if since is None or r["timestamp"] >= since]
        return rows[: int(limit or 100)]

    def fetch_ticker(self, symbol):
        return self.ticker

    def close(self):
        pass


def _ohlcv_rows(n=6, start=0):
    return [[start + i * H, 100 + i, 102 + i, 99 + i, 101 + i, 10 + i] for i in range(n)]


def test_ohlcv_pagination_dedupes_and_drops_open_bar():
    rows = _ohlcv_rows(6) + [_ohlcv_rows(6)[-1]]  # duplicate newest row
    fake = FakePublic(ohlcv_rows=rows)
    client = MarketDataClient(fake, page_limit=3)
    now = 6 * H + 30 * 60_000  # bar at 5h is open (closes at 6h); 6h bar has not closed
    df = client.fetch_ohlcv_history("BTC/USDT", "1h", since_ms=0, now_ms=now)
    assert list(df.columns) == [
        "exchange", "symbol", "timeframe", "ts", "open", "high", "low", "close",
        "volume", "quote_volume", "trades", "fetched_at",
    ]
    assert df["ts"].tolist() == [0, H, 2 * H, 3 * H, 4 * H, 5 * H]
    assert df["ts"].is_monotonic_increasing
    assert df["ts"].is_unique
    assert (df["ts"] + H <= now).all()
    assert df.iloc[0]["quote_volume"] == pytest.approx(df.iloc[0]["volume"] * df.iloc[0]["close"])
    assert fake.calls >= 2


def test_ohlcv_pagination_limit_is_not_silent():
    fake = FakePublic(ohlcv_rows=_ohlcv_rows(6))
    client = MarketDataClient(fake, page_limit=2)
    with pytest.raises(MarketDataError, match="max_calls"):
        client.fetch_ohlcv_history("BTC/USDT", "1h", since_ms=0, max_calls=1, now_ms=10 * H)
    # With enough pages the same request completes normally.
    df = client.fetch_ohlcv_history("BTC/USDT", "1h", since_ms=0, max_calls=10, now_ms=10 * H)
    assert len(df) == 6


def test_ohlcv_respects_until_cutoff():
    fake = FakePublic(ohlcv_rows=_ohlcv_rows(8))
    client = MarketDataClient(fake, page_limit=3)
    df = client.fetch_ohlcv_history("BTC/USDT", "1h", since_ms=0, until_ms=4 * H, now_ms=10 * H)
    assert df["ts"].tolist() == [0, H, 2 * H, 3 * H]


def test_funding_history_normalized_and_bounded():
    rows = [
        {"timestamp": i * 8 * H, "fundingRate": 0.0001 * i, "info": {"fundingRate": "x"}}
        for i in range(6)
    ]
    fake = FakePublic(funding_rows=rows)
    client = MarketDataClient(fake)
    df = client.fetch_funding_history("BTC/USDT:USDT", since_ms=0, until_ms=40 * H, now_ms=100 * H)
    assert list(df.columns) == ["exchange", "symbol", "ts", "rate", "mark_price", "fetched_at"]
    assert df["ts"].tolist() == [0, 8 * H, 16 * H, 24 * H, 32 * H, 40 * H]
    assert df["rate"].iloc[-1] == pytest.approx(0.0005)


def test_ticker_requires_real_bid_ask_and_valid_book():
    good = {"timestamp": 1234, "bid": 99.9, "ask": 100.1, "last": 100.0, "baseVolume": 5}
    row = MarketDataClient(FakePublic(ticker=good)).snapshot_ticker("BTC/USDT", now_ms=2000)
    assert row["bid"] == 99.9 and row["ask"] == 100.1 and row["ts"] == 1234
    crossed = dict(good, bid=101.0, ask=100.0)
    with pytest.raises(MarketDataError):
        MarketDataClient(FakePublic(ticker=crossed)).snapshot_ticker("BTC/USDT")
    missing = {"bid": None, "ask": 100.0, "last": 100.0}
    with pytest.raises(MarketDataError):
        MarketDataClient(FakePublic(ticker=missing)).snapshot_ticker("BTC/USDT")


def test_quality_checks_report_valid_and_broken_candles(db):
    df = pd.DataFrame(
        [
            {"exchange": "fake", "symbol": "BTC/USDT", "timeframe": "1h", "ts": i * H,
             "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10.0,
             "quote_volume": 1010.0, "trades": None, "fetched_at": 6 * H}
            for i in range(6)
        ]
    )
    checks = run_quality_checks(db, df, dataset="candles", now_ms=7 * H)
    statuses = {c["check_name"]: c["status"] for c in checks}
    assert statuses["gap_check"] == "pass"
    assert statuses["ohlc_bounds"] == "pass"
    assert statuses["closed_bars_only"] == "pass"

    broken = df.drop(index=3).copy()
    broken.loc[broken.index[0], "high"] = 90.0  # high below low/open/close
    checks = run_quality_checks(db, broken, dataset="candles", now_ms=7 * H)
    statuses = {c["check_name"]: c["status"] for c in checks}
    assert statuses["ohlc_bounds"] == "fail"
    assert statuses["gap_check"] == "fail"
    stored = db.query("SELECT COUNT(*) AS n FROM data_quality WHERE dataset = 'candles'")
    assert int(stored["n"].iloc[0]) == len(checks) * 2


def test_empty_dataset_fails_quality(db):
    checks = run_quality_checks(db, pd.DataFrame(), dataset="candles")
    assert checks[0]["check_name"] == "non_empty"
    assert checks[0]["status"] == "fail"


class StubMarketClient:
    exchange_id = "fake"

    def __init__(self, df):
        self.df = df

    def fetch_ohlcv_history(self, symbol, timeframe, since_ms, until_ms=None, now_ms=None):
        return self.df.copy()


def test_ingest_ohlcv_stores_rows_and_provenance(db):
    df = pd.DataFrame(
        [
            {"exchange": "fake", "symbol": "BTC/USDT", "timeframe": "1h", "ts": i * H,
             "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10.0,
             "quote_volume": 1010.0, "trades": None, "fetched_at": i * H}
            for i in range(1, 50)
        ]
    )
    # Timestamps are anchored near now so freshness/closed checks pass.
    from crypto_desk.utils import utc_now_ms
    base = (utc_now_ms() // H) * H - 60 * H
    df["ts"] = [base + i * H for i in range(len(df))]
    n = ingest_ohlcv(db, StubMarketClient(df), symbol="BTC/USDT", timeframe="1h", days=2)
    assert n == 49
    assert int(db.scalar("SELECT COUNT(*) FROM candles")) == 49
    run = db.query("SELECT component, status, rows, source FROM ingestion_runs").iloc[0]
    assert run["component"] == "ohlcv" and run["status"] == "ok" and int(run["rows"]) == 49
    assert run["source"] == "fake"


def test_ingest_rejects_bad_ohlc_and_logs_error(db):
    base = (1_800_000_000_000 // H) * H
    bad = [
        {"exchange": "fake", "symbol": "BTC/USDT", "timeframe": "1h", "ts": base + i * H,
         "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10.0,
         "quote_volume": 1010.0, "trades": None, "fetched_at": base}
        for i in range(10)
    ]
    bad[2]["high"] = 1.0
    df = pd.DataFrame(bad)
    with pytest.raises(Exception, match="Data quality failed"):
        ingest_ohlcv(db, StubMarketClient(df), symbol="BTC/USDT", timeframe="1h", days=2)
    assert int(db.scalar("SELECT COUNT(*) FROM candles")) == 0
    run = db.query("SELECT status, error FROM ingestion_runs").iloc[0]
    assert run["status"] == "error" and "Data quality failed" in run["error"]


class VerifyStub:
    def __init__(self, rows):
        self.exchange_id = "fake"
        self.client = FakePublic(ohlcv_rows=rows)


def test_verify_candles_matches_and_detects_tampering(db):
    from crypto_desk.utils import utc_now_ms
    base = (utc_now_ms() // H) * H - 20 * H
    rows = [[base + i * H, 100 + i, 102 + i, 99 + i, 101 + i, 10 + i] for i in range(10)]
    df = pd.DataFrame(
        [
            {"exchange": "fake", "symbol": "BTC/USDT", "timeframe": "1h", "ts": int(r[0]),
             "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5],
             "quote_volume": r[4] * r[5], "trades": None, "fetched_at": base}
            for r in rows
        ]
    )
    db.upsert_df("candles", df, list(df.columns))
    stub = VerifyStub(rows)
    result = verify_candles(db, stub, exchange="fake", symbol="BTC/USDT", timeframe="1h", bars=5)
    assert result["ok"] is True
    assert result["matched_rows"] == 5

    db.execute("UPDATE candles SET close = close + 1 WHERE ts = ?", [int(rows[-1][0])])
    result = verify_candles(db, stub, exchange="fake", symbol="BTC/USDT", timeframe="1h", bars=5)
    assert result["ok"] is False
    assert result["mismatches"][0]["diffs"]["close"]["exchange"] == rows[-1][4]
