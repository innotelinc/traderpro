"""Offline tests for the watchlist correlation monitor."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

import pytest

from crypto_desk.terminal.correlation import build_correlation_snapshot
from crypto_desk.terminal.providers import PublicDataError

BASE_MS = int(datetime(2027, 1, 4, tzinfo=timezone.utc).timestamp() * 1000)  # Monday
DAY_MS = 86_400_000


def _stdev(values: list[float]) -> float:
    mean = sum(values) / len(values)
    return math.sqrt(sum((x - mean) ** 2 for x in values) / (len(values) - 1))


def _bars_from_returns(returns: list[float], start: float = 100.0, base_ms: int = BASE_MS) -> list[dict]:
    bars = [{"ts": base_ms, "close": start}]
    price = start
    for i, ret in enumerate(returns):
        price *= math.exp(ret)
        bars.append({"ts": base_ms + (i + 1) * DAY_MS, "close": price})
    return bars


AAA_RETURNS = [0.01, -0.02, 0.015, -0.01, 0.02, -0.015, 0.005, 0.012, -0.008, 0.011, 0.003, -0.004]
BBB_RETURNS = [v * 1.2 for v in AAA_RETURNS]
CCC_RETURNS = [-v for v in AAA_RETURNS]


class CorrProviders:
    def __init__(self) -> None:
        self.returns = {
            "AAA/USDT": AAA_RETURNS,
            "BBB": BBB_RETURNS,
            "CCC": CCC_RETURNS,
            "FLAT": [0.0] * 15,
        }
        self.fail = {"BAD"}

    def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict]:
        assert timeframe == "1d"
        return _bars_from_returns(self.returns[symbol])

    def stock_candles(self, symbol: str, timeframe: str = "1d") -> list[dict]:
        assert timeframe == "1d"
        if symbol in self.fail:
            raise PublicDataError("no daily candles for BAD")
        return _bars_from_returns(self.returns[symbol])


def _row(symbol: str, asset_class: str = "stock", name: str | None = None) -> dict:
    return {"symbol": symbol, "asset_class": asset_class, "name": name or symbol, "added_at": None}


def test_correlation_matrix_volatility_and_high_overlap():
    watchlist = [
        _row("AAA/USDT", "crypto", "Alpha coin"),
        _row("BBB", "stock", "Beta Corp"),
        _row("CCC", "etf", "Gamma ETF"),
    ]
    snap = build_correlation_snapshot(CorrProviders(), watchlist)
    assert snap["timeframe"] == "1d" and snap["lookback"] == 45
    assert snap["observations"] == 12
    assert [s["symbol"] for s in snap["symbols"]] == ["AAA/USDT", "BBB", "CCC"]
    assert all(s["ok"] for s in snap["symbols"])
    assert snap["symbols"][0]["annualized_volatility"] == pytest.approx(math.sqrt(365.0) * _stdev(AAA_RETURNS), rel=1e-3)
    assert snap["symbols"][1]["annualized_volatility"] == pytest.approx(math.sqrt(252.0) * _stdev(BBB_RETURNS), rel=1e-3)

    matrix = snap["matrix"]
    assert matrix[0][0] == matrix[1][1] == matrix[2][2] == 1.0
    assert matrix[0][1] == pytest.approx(1.0, abs=1e-4)
    assert matrix[1][0] == matrix[0][1]
    assert matrix[0][2] == pytest.approx(-1.0, abs=1e-3)
    assert snap["average_correlation"] == pytest.approx(-1.0 / 3.0, abs=1e-3)
    assert snap["overlap_label"] == "Low overlap"
    assert [(p["a"], p["b"]) for p in snap["high_pairs"]] == [("AAA/USDT", "BBB")]
    assert snap["high_pairs"][0]["correlation"] == pytest.approx(1.0, abs=1e-4)
    assert snap["high_pairs"][0]["observations"] == 12
    assert "common UTC dates" in snap["notes"] and "not advice" in snap["notes"]


def test_correlation_aligns_mixed_calendars_by_utc_date():
    start = datetime(2027, 1, 4, tzinfo=timezone.utc)  # Monday
    days = 91
    crypto_returns = [0.012 if i % 4 == 0 else -0.006 if i % 4 == 1 else 0.004 if i % 4 == 2 else 0.009 for i in range(days)]
    crypto_bars: list[dict] = []
    day_closes: dict[str, tuple[datetime, float]] = {}
    price = 100.0
    for i in range(days + 1):
        day = start + timedelta(days=i)
        if i > 0:
            price *= math.exp(crypto_returns[i - 1])
        crypto_bars.append({"ts": int(day.timestamp() * 1000), "close": price})
        day_closes[day.strftime("%Y-%m-%d")] = (day, price)
    stock_bars = [bar for bar in crypto_bars if datetime.fromtimestamp(bar["ts"] / 1000, tz=timezone.utc).weekday() < 5]
    weekly_bars = [bar for bar in crypto_bars if datetime.fromtimestamp(bar["ts"] / 1000, tz=timezone.utc).weekday() == 0]
    mondays = [day for day, _price in day_closes.values() if day.weekday() == 0]

    class MixedProviders:
        def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict]:
            return crypto_bars

        def stock_candles(self, symbol: str, timeframe: str = "1d") -> list[dict]:
            return stock_bars if symbol == "STK" else weekly_bars

    snap = build_correlation_snapshot(
        MixedProviders(),
        [_row("CRY/USDT", "crypto"), _row("STK", "stock"), _row("WKL", "stock")],
    )
    assert all(s["ok"] for s in snap["symbols"])
    # Every pair shares Mondays only, so the return count is Mondays minus one, not the bar count.
    assert snap["observations"] == len(mondays) - 1
    assert snap["observations"] < snap["lookback"]
    assert snap["max_observations"] == snap["lookback"]  # crypto vs weekday stock uses the full 45-day window
    assert snap["pairs"] and all(p["correlation"] == pytest.approx(1.0, abs=1e-4) for p in snap["pairs"])
    assert snap["overlap_label"] == "High overlap"
    assert snap["symbols"][0]["observations"] == snap["lookback"]  # crypto returns cap at the 45-day window
    assert snap["symbols"][1]["observations"] == snap["lookback"]
    assert snap["symbols"][2]["observations"] == len(weekly_bars) - 1
    assert snap["average_correlation"] == pytest.approx(1.0, abs=1e-4)


def test_correlation_handles_feed_gaps_flat_series_and_symbol_cap():
    providers = CorrProviders()
    providers.returns["SHORT"] = [0.01, -0.01, 0.005]
    watchlist = [
        _row("AAA/USDT", "crypto"),
        _row("BAD", "stock"),
        _row("FLAT", "stock"),
        _row("SHORT", "stock"),
        _row("BBB", "stock"),
        _row("CCC", "etf"),
        _row("EXTRA", "stock"),
    ]
    snap = build_correlation_snapshot(providers, watchlist)
    assert len(snap["symbols"]) == 6  # capped at max_symbols
    by_sym = {s["symbol"]: s for s in snap["symbols"]}
    assert by_sym["BAD"]["ok"] is False and "no daily candles" in by_sym["BAD"]["error"]
    assert by_sym["FLAT"]["ok"] is False and "flat" in by_sym["FLAT"]["error"]
    assert by_sym["SHORT"]["ok"] is False and "at least 10" in by_sym["SHORT"]["error"]
    assert snap["observations"] == 12
    matrix = snap["matrix"]
    bad_idx = [s["symbol"] for s in snap["symbols"]].index("BAD")
    assert matrix[bad_idx] == [None] * 6
    assert all(row[bad_idx] is None for row in matrix)
    assert len(snap["pairs"]) == 3  # AAA, BBB, CCC are the only usable symbols
    assert any("3 symbol(s) had no usable history" in reason for reason in snap["reasons"])


def test_correlation_returns_unavailable_with_too_few_symbols():
    snap = build_correlation_snapshot(CorrProviders(), [_row("AAA/USDT", "crypto")])
    assert snap["average_correlation"] is None and snap["overlap_label"] == "Unavailable"
    assert snap["high_pairs"] == [] and snap["pairs"] == []
    assert snap["matrix"] == [[1.0]]
    assert any("at least two" in reason for reason in snap["reasons"])
