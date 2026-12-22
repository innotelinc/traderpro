"""Opt-in live checks against public exchanges. Run with RUN_NETWORK_TESTS=1."""

from __future__ import annotations

import os

import pytest

from crypto_desk.data.client import MarketDataClient
from crypto_desk.safety import PublicMarketClient
from crypto_desk.utils import utc_now_ms

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_NETWORK_TESTS") != "1",
    reason="Set RUN_NETWORK_TESTS=1 to call public exchange endpoints",
)


def test_live_okx_public_candles_funding_and_ticker():
    raw = PublicMarketClient("okx")
    try:
        assert raw.credential_state() == {"apiKey": False, "secret": False, "password": False, "uid": False}
        client = MarketDataClient(raw)
        now = utc_now_ms()
        candles = client.fetch_ohlcv_history("BTC/USDT", "1h", since_ms=now - 10 * 86_400_000, now_ms=now)
        assert len(candles) >= 200
        assert candles["ts"].is_monotonic_increasing and candles["ts"].is_unique
        assert (candles["ts"] + 3_600_000 <= now).all()
        assert (candles["high"] >= candles["low"]).all()
        assert (candles["volume"] > 0).all()

        funding = client.fetch_funding_history("BTC/USDT:USDT", since_ms=now - 20 * 86_400_000, now_ms=now)
        assert len(funding) >= 40
        assert funding["ts"].is_monotonic_increasing
        assert funding["rate"].abs().max() < 0.05

        ticker = client.snapshot_ticker("BTC/USDT", now_ms=now)
        assert 0 < ticker["bid"] <= ticker["ask"]
        assert ticker["last"] > 0
    finally:
        raw.close()
