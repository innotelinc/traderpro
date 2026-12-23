"""Offline tests for the cashflow-inspired option quote-quality and wheel planner."""

from __future__ import annotations

import pytest

from crypto_desk.terminal.options import summarize_crypto_chain, summarize_stock_chain, summarize_yahoo_stock_chain

DAY_MS = 86_400_000
NOW_MS = 1_800_000_000_000


def _stock_payload(
    contracts: list[dict],
    *,
    now_ms: int = NOW_MS,
    spot: float = 100.0,
    dte_days: int = 30,
    updated: float | None = None,
) -> dict:
    exp_s = (now_ms + dte_days * DAY_MS) / 1000.0
    updated_s = (now_ms - 3_600_000) / 1000.0 if updated is None else updated
    payload = {
        "s": "ok",
        "strike": [c["strike"] for c in contracts],
        "side": [c["side"] for c in contracts],
        "expiration": [exp_s] * len(contracts),
        "bid": [c["bid"] for c in contracts],
        "ask": [c["ask"] for c in contracts],
        "last": [c.get("last", (c["bid"] + c["ask"]) / 2.0) for c in contracts],
        "volume": [c.get("volume", 10) for c in contracts],
        "openInterest": [c.get("open_interest") for c in contracts],
        "iv": [c.get("iv", 0.30) for c in contracts],
        "delta": [c.get("delta") for c in contracts],
        "gamma": [0.01] * len(contracts),
        "theta": [-0.02] * len(contracts),
        "vega": [0.08] * len(contracts),
        "optionSymbol": [c["contract"] for c in contracts],
        "underlyingPrice": [spot] * len(contracts),
    }
    if updated != -1:
        payload["updated"] = [updated_s] * len(contracts)
    return payload


def test_quote_quality_levels_counts_and_flags():
    contracts = [
        {"contract": "AAPL-GOOD-C110", "side": "call", "strike": 110, "bid": 1.00, "ask": 1.05, "open_interest": 100, "volume": 10, "delta": 0.25},
        {"contract": "AAPL-GOOD-P90", "side": "put", "strike": 90, "bid": 2.00, "ask": 2.10, "open_interest": 80, "volume": 20, "delta": -0.25},
        {"contract": "AAPL-FAIR-C105", "side": "call", "strike": 105, "bid": 1.00, "ask": 1.20, "open_interest": 30, "volume": 5, "delta": 0.35},
        {"contract": "AAPL-POOR-P95", "side": "put", "strike": 95, "bid": 0.50, "ask": 1.00, "open_interest": 10, "volume": 10, "delta": -0.30},
    ]
    out = summarize_stock_chain("AAPL", _stock_payload(contracts), now_ms=NOW_MS)
    assert out["error"] is None and len(out["contracts"]) == 4
    by_name = {c["contract"]: c for c in out["contracts"]}

    good = by_name["AAPL-GOOD-C110"]["quality"]
    assert good["level"] == "good" and good["label"] == "Good quote"
    assert good["score"] == 100 and good["top_pick_eligible"] is True and good["flags"] == []
    assert good["spread_pct"] == pytest.approx(0.05 / 1.025, abs=1e-3)

    fair = by_name["AAPL-FAIR-C105"]["quality"]
    assert fair["level"] == "fair" and fair["top_pick_eligible"] is False
    assert fair["score"] == 77  # moderate spread (-8) and thin OI (-15)
    assert any("moderate" in f for f in fair["flags"])
    assert any("thin for a top setup" in f for f in fair["flags"])

    poor = by_name["AAPL-POOR-P95"]["quality"]
    assert poor["level"] == "poor" and poor["top_pick_eligible"] is False
    assert poor["score"] == 10  # low OI (-55) and wide spread (-35)
    assert any("wide" in f for f in poor["flags"])
    assert any("under 20" in f for f in poor["flags"])

    summary = out["quote_quality"]
    assert summary["level"] == "poor" and summary["label"] == "Poor quotes"
    assert summary["counts"] == {"good": 2, "fair": 1, "poor": 1}
    assert summary["top_pick_eligible"] is False
    assert summary["score"] == 72
    assert any("wide" in f for f in summary["flags"])


def test_quote_quality_stale_unknown_age_missing_oi_and_invalid_quote():
    stale = summarize_stock_chain(
        "AAPL",
        _stock_payload(
            [{"contract": "STALE-C100", "side": "call", "strike": 100, "bid": 1.0, "ask": 1.05, "open_interest": 100, "delta": 0.5}],
            updated=(NOW_MS - 21 * 3_600_000) / 1000.0,
        ),
        now_ms=NOW_MS,
    )
    stale_q = stale["contracts"][0]["quality"]
    assert stale_q["level"] == "poor" and stale_q["score"] == 40 and stale_q["top_pick_eligible"] is False
    assert any("stale" in f and "21h" in f for f in stale_q["flags"])

    payload_no_age = _stock_payload(
        [{"contract": "NOAGE-C100", "side": "call", "strike": 100, "bid": 1.0, "ask": 1.05, "open_interest": 100, "delta": 0.5}]
    )
    payload_no_age.pop("updated", None)
    no_age = summarize_stock_chain("AAPL", payload_no_age, now_ms=NOW_MS)
    q = no_age["contracts"][0]["quality"]
    assert q["level"] == "fair" and q["score"] == 85 and q["top_pick_eligible"] is False
    assert "Quote age is unknown" in q["flags"]

    missing_oi = summarize_stock_chain(
        "AAPL",
        _stock_payload(
            [{"contract": "NOOI-C100", "side": "call", "strike": 100, "bid": 1.0, "ask": 1.05, "open_interest": None, "delta": 0.5}]
        ),
        now_ms=NOW_MS,
    )
    q_no_oi = missing_oi["contracts"][0]["quality"]
    assert q_no_oi["level"] == "fair" and q_no_oi["score"] == 85 and q_no_oi["top_pick_eligible"] is False
    assert "Open interest is unavailable" in q_no_oi["flags"]

    invalid = summarize_stock_chain(
        "AAPL",
        _stock_payload(
            [{"contract": "BAD-C100", "side": "call", "strike": 100, "bid": 0.0, "ask": 0.05, "open_interest": 100, "delta": 0.5}]
        ),
        now_ms=NOW_MS,
    )
    q_bad = invalid["contracts"][0]["quality"]
    assert q_bad["level"] == "poor" and q_bad["score"] == 0 and q_bad["top_pick_eligible"] is False
    assert "No usable bid/ask quote" in q_bad["flags"]

    empty = summarize_stock_chain("AAPL", {"s": "error", "errmsg": "no chain"})
    assert empty["quote_quality"] is None and empty["income"] is None


def test_wheel_income_candidates_gate_rank_and_math():
    contracts = [
        {"contract": "AAPL-C108", "side": "call", "strike": 108, "bid": 1.00, "ask": 1.05, "open_interest": 100, "volume": 10, "delta": 0.25},
        {"contract": "AAPL-C112", "side": "call", "strike": 112, "bid": 0.80, "ask": 0.84, "open_interest": 70, "volume": 10, "delta": 0.20},
        {"contract": "AAPL-C107", "side": "call", "strike": 107, "bid": 0.50, "ask": 0.53, "open_interest": 100, "volume": 10, "delta": None},
        {"contract": "AAPL-C104", "side": "call", "strike": 104, "bid": 0.90, "ask": 0.95, "open_interest": 100, "volume": 10, "delta": 0.45},
        {"contract": "AAPL-C120", "side": "call", "strike": 120, "bid": 1.50, "ask": 1.55, "open_interest": 100, "volume": 10, "delta": 0.15},
        {"contract": "AAPL-C110-LOWOI", "side": "call", "strike": 110, "bid": 1.20, "ask": 1.25, "open_interest": 5, "volume": 10, "delta": 0.20},
        {"contract": "AAPL-P90", "side": "put", "strike": 90, "bid": 2.00, "ask": 2.10, "open_interest": 80, "volume": 20, "delta": -0.25},
        {"contract": "AAPL-P92", "side": "put", "strike": 92, "bid": 1.80, "ask": 1.85, "open_interest": 90, "volume": 10, "delta": -0.30},
        {"contract": "AAPL-P88", "side": "put", "strike": 88, "bid": 1.50, "ask": 1.55, "open_interest": 60, "volume": 10, "delta": -0.15},
        {"contract": "AAPL-P86", "side": "put", "strike": 86, "bid": 1.40, "ask": 1.45, "open_interest": 60, "volume": 10, "delta": -0.18},
        {"contract": "AAPL-P85-LOWOI", "side": "put", "strike": 85, "bid": 3.00, "ask": 3.05, "open_interest": 10, "volume": 10, "delta": -0.20},
        {"contract": "AAPL-P95-DELTA", "side": "put", "strike": 95, "bid": 2.50, "ask": 2.55, "open_interest": 100, "volume": 10, "delta": -0.50},
        {"contract": "AAPL-P70-FAR", "side": "put", "strike": 70, "bid": 5.00, "ask": 5.05, "open_interest": 100, "volume": 10, "delta": -0.15},
    ]
    out = summarize_stock_chain("AAPL", _stock_payload(contracts), now_ms=NOW_MS)
    inc = out["income"]
    assert inc["available"] is True and inc["strategy"] == "wheel" and inc["reason"] is None
    assert "gross of fees" in inc["note"] and "assignment" in inc["note"].lower()
    assert [p["contract"] for p in inc["puts"]] == ["AAPL-P90", "AAPL-P92", "AAPL-P88"]
    assert [c["contract"] for c in inc["calls"]] == ["AAPL-C108", "AAPL-C112", "AAPL-C107"]
    assert all(p["contract"] not in {"AAPL-P85-LOWOI", "AAPL-P95-DELTA", "AAPL-P70-FAR", "AAPL-P86"} for p in inc["puts"])
    assert all(c["contract"] not in {"AAPL-C104", "AAPL-C120", "AAPL-C110-LOWOI"} for c in inc["calls"])

    put = inc["puts"][0]
    assert put["annualized_yield"] == pytest.approx((2.0 / 90.0) * (365.0 / 30), abs=1e-4)
    assert put["premium_per_contract"] == pytest.approx(200.0)
    assert put["collateral_usd"] == pytest.approx(9000.0)
    assert put["break_even"] == pytest.approx(88.0)
    assert put["prob_otm_proxy"] == pytest.approx(0.75)
    assert put["quality_level"] == "good" and put["quality_score"] == 100 and put["open_interest"] == 80

    call = inc["calls"][0]
    assert call["annualized_yield"] == pytest.approx((1.0 / 100.0) * (365.0 / 30), abs=1e-4)
    assert call["premium_per_contract"] == pytest.approx(100.0)
    assert call["collateral_usd"] == pytest.approx(10000.0)
    assert call["break_even"] == pytest.approx(99.0)
    assert call["prob_otm_proxy"] == pytest.approx(0.75)

    no_delta = inc["calls"][2]
    assert no_delta["contract"] == "AAPL-C107" and no_delta["delta"] is None and no_delta["prob_otm_proxy"] is None

    blocked = summarize_stock_chain(
        "AAPL",
        _stock_payload([
            {"contract": "AAPL-BLOCK-P95", "side": "put", "strike": 95, "bid": 2.5, "ask": 2.55, "open_interest": 10, "delta": -0.25},
            {"contract": "AAPL-BLOCK-C105", "side": "call", "strike": 105, "bid": 1.0, "ask": 1.05, "open_interest": 100, "delta": 0.50},
        ]),
        now_ms=NOW_MS,
    )
    blocked_inc = blocked["income"]
    assert blocked_inc["available"] is False and blocked_inc["puts"] == [] and blocked_inc["calls"] == []
    reason = blocked_inc["reason"]
    assert all(part in reason for part in ("fresh quote", "spread", "open interest 50+", "delta"))


def test_yahoo_chain_without_greeks_still_plans_wheel_when_quotes_pass():
    exp_s = (NOW_MS + 30 * DAY_MS) / 1000.0
    contracts = {
        "calls": [{
            "contractSymbol": "AAPL-Y-C105", "strike": 105.0, "expiration": exp_s,
            "bid": 1.0, "ask": 1.05, "lastPrice": 1.02, "volume": 10,
            "openInterest": 80, "impliedVolatility": 0.28,
        }],
        "puts": [{
            "contractSymbol": "AAPL-Y-P95", "strike": 95.0, "expiration": exp_s,
            "bid": 2.0, "ask": 2.05, "lastPrice": 2.02, "volume": 10,
            "openInterest": 80, "impliedVolatility": 0.32,
        }],
    }
    payload = {
        "optionChain": {
            "result": [{
                "underlyingSymbol": "AAPL",
                "expirationDates": [exp_s],
                "quote": {"regularMarketPrice": 100.0, "regularMarketTime": NOW_MS / 1000.0 - 3600},
                "options": [{"expirationDate": exp_s, **contracts}],
            }]
        }
    }
    out = summarize_yahoo_stock_chain("AAPL", payload, now_ms=NOW_MS)
    assert out["error"] is None
    assert out["quote_quality"]["level"] == "good" and out["quote_quality"]["top_pick_eligible"] is True
    assert all(c["delta"] is None and c["quality"]["level"] == "good" for c in out["contracts"])
    inc = out["income"]
    assert inc["available"] is True
    assert [p["contract"] for p in inc["puts"]] == ["AAPL-Y-P95"]
    assert [c["contract"] for c in inc["calls"]] == ["AAPL-Y-C105"]
    assert inc["puts"][0]["delta"] is None and inc["calls"][0]["delta"] is None


def test_stock_option_freshness_uses_45_minutes_during_us_market_hours():
    contract = {
        "contract": "AAPL-FRESH-P95", "side": "put", "strike": 95, "bid": 2.00, "ask": 2.05,
        "open_interest": 80, "volume": 10, "delta": -0.25,
    }
    open_now_ms = 1_800_025_200_000  # 2027-01-15 10:00 New York (Friday, regular session)
    stale_open = summarize_stock_chain(
        "AAPL",
        _stock_payload([contract], now_ms=open_now_ms, updated=(open_now_ms - 2 * 3_600_000) / 1000.0),
        now_ms=open_now_ms,
    )
    stale_q = stale_open["contracts"][0]["quality"]
    assert stale_q["level"] == "poor" and stale_q["top_pick_eligible"] is False
    assert any("stale" in f and "2h" in f for f in stale_q["flags"])
    assert stale_open["quote_quality"]["level"] == "poor"
    assert stale_open["income"]["available"] is False

    fresh_open = summarize_stock_chain(
        "AAPL",
        _stock_payload([contract], now_ms=open_now_ms, updated=(open_now_ms - 30 * 60_000) / 1000.0),
        now_ms=open_now_ms,
    )
    assert fresh_open["contracts"][0]["quality"]["level"] == "good"
    assert fresh_open["contracts"][0]["quality"]["top_pick_eligible"] is True
    assert fresh_open["income"]["available"] is True

    # Outside regular hours the wider 20-hour threshold applies (NOW_MS is 03:00 New York).
    closed = summarize_stock_chain(
        "AAPL",
        _stock_payload([contract], now_ms=NOW_MS, updated=(NOW_MS - 2 * 3_600_000) / 1000.0),
        now_ms=NOW_MS,
    )
    assert closed["contracts"][0]["quality"]["level"] == "good"
    assert closed["income"]["available"] is True


def test_crypto_chain_quote_quality_fair_and_wheel_unavailable():
    exp = NOW_MS + 2 * DAY_MS
    instruments = [
        {"instId": "BTC-USD-261225-100000-C", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "100000", "optType": "C"},
        {"instId": "BTC-USD-261225-100000-P", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "100000", "optType": "P"},
    ]
    tickers = [
        {"instId": "BTC-USD-261225-100000-C", "bidPx": "0.040", "askPx": "0.042", "last": "0.041", "vol24h": "120"},
        {"instId": "BTC-USD-261225-100000-P", "bidPx": "0.038", "askPx": "0.040", "last": "0.039", "vol24h": "200"},
    ]
    summaries = [
        {"instId": "BTC-USD-261225-100000-C", "markVol": "0.55", "delta": "0.50"},
        {"instId": "BTC-USD-261225-100000-P", "markVol": "0.60", "delta": "-0.50"},
    ]
    out = summarize_crypto_chain("BTC-USD", instruments, tickers, summaries, spot=100_000.0, now_ms=NOW_MS)
    assert out["error"] is None and len(out["contracts"]) == 2
    assert all(c["quality"]["level"] == "fair" and c["quality"]["top_pick_eligible"] is False for c in out["contracts"])
    q = out["quote_quality"]
    assert q["level"] == "fair" and q["label"] == "Fair quotes" and q["top_pick_eligible"] is False
    assert q["counts"] == {"good": 0, "fair": 2, "poor": 0}
    assert "Open interest is unavailable" in q["flags"]
    inc = out["income"]
    assert inc["available"] is False and inc["puts"] == [] and inc["calls"] == []
    assert "US stock/ETF" in inc["reason"]
