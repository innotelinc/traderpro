"""Offline tests for the TraderPro Terminal backend modules (no network)."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.terminal import automation, live, live_analysis, providers as providers_mod, sniper, ticket
from crypto_desk.terminal.indicators import compute_indicators
from crypto_desk.terminal.options import summarize_crypto_chain, summarize_stock_chain, summarize_yahoo_stock_chain
from crypto_desk.terminal.providers import PublicDataError, PublicProviders
from crypto_desk.terminal.universe import (
    CRYPTO_INSTRUMENTS,
    STOCK_OPTION_UNDERLYINGS,
    option_underlyings_for_scan,
    parse_option_occ,
)
from crypto_desk.utils import utc_now_ms
from terminal_fakes import FakeProviders, bars, quote

DAY_MS = 86_400_000


@pytest.fixture()
def settings(tmp_path):
    s = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-test",
    )
    s.ensure_dirs()
    return s


def test_parse_option_occ_valid_and_invalid():
    parsed = parse_option_occ("aapl270115c00200000")
    assert parsed is not None
    assert parsed["underlying"] == "AAPL" and parsed["expiration"] == "2027-01-15"
    assert parsed["right"] == "call" and parsed["strike"] == pytest.approx(200.0)
    put = parse_option_occ("SPY261218P00450000")
    assert put is not None and put["right"] == "put" and put["strike"] == pytest.approx(450.0)
    assert parse_option_occ("AAPL279999C00200000") is None
    assert parse_option_occ("AAPL") is None and parse_option_occ("") is None


def test_indicators_are_causal_on_synthetic_trend():
    data = bars()
    ind = compute_indicators(data)
    assert ind["ok"] is True
    assert ind["n_bars"] == 90
    assert ind["close_now"] == pytest.approx(data[-1]["close"])
    assert ind["sma20_now"] == pytest.approx(sum(b["close"] for b in data[-20:]) / 20)
    assert ind["sma50_now"] == pytest.approx(sum(b["close"] for b in data[-50:]) / 50)
    assert ind["sma20_now"] > ind["sma50_now"] > 0
    assert ind["rsi_now"] > 70
    assert ind["atr_pct"] > 0
    assert ind["avg_dollar_volume"] > 250_000
    short = compute_indicators(data[:20])
    assert short["ok"] is True and short["sma50_now"] is None
    assert compute_indicators([])["ok"] is False


def test_sniper_analysis_and_scan_persistence(settings, db):
    filters = {"min_score": 0, "require_trend": True, "allow_short": False}
    cand = sniper.analyze_bars(
        "BTC/USDT", "crypto", "Bitcoin", "1h", bars(), quote=quote(), filters=filters
    )
    assert cand["bias"] == "LONG" and cand["trend"] == "aligned_up"
    assert cand["eligible"] is True
    assert cand["entry"] > cand["stop"] and cand["target"] > cand["entry"]
    assert cand["reward_risk"] == pytest.approx(2.0, abs=0.05)
    assert 0 < cand["position_size"]
    assert cand["position_notional"] <= 25_000 + 1e-6
    assert cand["reasons"] and not cand["reject_reasons"]

    providers = FakeProviders()
    result = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "crypto", "filters": filters,
    })
    assert result["status"] == "ok", result.get("errors")
    assert result["n_scanned"] == len(CRYPTO_INSTRUMENTS)
    assert result["n_candidates"] >= 1
    assert result["read_only_market_data"] is True
    latest = sniper.latest_scan(db)
    assert latest is not None and latest["scan_id"] == result["scan_id"]
    assert latest["n_candidates"] == result["n_candidates"]
    assert sniper.scan_history(db)[0]["scan_id"] == result["scan_id"]


def test_sniper_all_scope_persists_spot_and_option_underlyings(settings, db):
    providers = FakeProviders()
    result = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "all", "filters": {"min_score": 0, "allow_short": False},
    })
    assert result["status"] == "ok", result.get("errors")
    expected_options = len(option_underlyings_for_scan("all"))
    assert expected_options == 2 + len(STOCK_OPTION_UNDERLYINGS)
    # 8 crypto pairs + 24 broad stock/ETF names (the default all-scope limit) + all 14 option underlyings.
    assert result["n_scanned"] == len(CRYPTO_INSTRUMENTS) + sniper.ALL_STOCK_SCAN_LIMIT + expected_options
    dupes = db.query(
        "SELECT symbol, asset_class, COUNT(*) AS n FROM sniper_candidates WHERE scan_id = ? "
        "GROUP BY symbol, asset_class HAVING COUNT(*) > 1",
        [result["scan_id"]],
    )
    assert dupes.empty
    classes = set(
        db.query("SELECT DISTINCT asset_class FROM sniper_candidates WHERE scan_id = ?", [result["scan_id"]])["asset_class"].tolist()
    )
    assert {"crypto", "stock", "etf", "crypto_option", "stock_option"} <= classes
    latest = sniper.latest_scan(db)
    assert latest is not None and latest["scan_id"] == result["scan_id"]
    assert latest["n_analyzed"] == result["n_scanned"]
    assert "SPCX|stock" in latest["universe"] and "AMD|stock" in latest["universe"]


def test_crypto_option_chain_reads_okx_stk_field():
    now = 1_800_000_000_000
    exp = now + 2 * DAY_MS
    instruments = [
        {"instId": "BTC-USD-261225-100000-C", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "100000", "optType": "C"},
        {"instId": "BTC-USD-261225-100000-P", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "100000", "optType": "P"},
        {"instId": "BTC-USD-261225-105000-C", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "105000", "optType": "C"},
        {"instId": "BTC-USD-261225-95000-P", "instFamily": "BTC-USD", "expTime": str(exp), "stk": "95000", "optType": "P"},
        {"instId": "BTC-USD_UM-261225-100000-C", "instFamily": "BTC-USD_UM", "expTime": str(exp), "stk": "100000", "optType": "C"},
    ]
    tickers = [
        {"instId": "BTC-USD-261225-100000-C", "bidPx": "0.040", "askPx": "0.042", "last": "0.041", "vol24h": "120"},
        {"instId": "BTC-USD-261225-100000-P", "bidPx": "0.038", "askPx": "0.040", "last": "0.039", "vol24h": "200"},
        {"instId": "BTC-USD-261225-105000-C", "bidPx": "0.020", "askPx": "0.022", "last": "0.021", "vol24h": "50"},
        {"instId": "BTC-USD-261225-95000-P", "bidPx": "0.019", "askPx": "0.021", "last": "0.020", "vol24h": "60"},
        {"instId": "BTC-USD_UM-261225-100000-C", "bidPx": "0.040", "askPx": "0.042", "last": "0.041", "vol24h": "999"},
    ]
    summaries = [
        {"instId": "BTC-USD-261225-100000-C", "markVol": "0.55", "delta": "0.52", "gamma": "0.00002", "theta": "-0.001", "vega": "0.0001"},
        {"instId": "BTC-USD-261225-100000-P", "markVol": "0.60", "delta": "-0.48", "gamma": "0.00002", "theta": "-0.001", "vega": "0.0001"},
        {"instId": "BTC-USD-261225-105000-C", "markVol": "0.58", "delta": "0.25", "gamma": "0.00002", "theta": "-0.001", "vega": "0.0001"},
        {"instId": "BTC-USD-261225-95000-P", "markVol": "0.66", "delta": "-0.25", "gamma": "0.00002", "theta": "-0.001", "vega": "0.0001"},
        {"instId": "BTC-USD_UM-261225-100000-C", "markVol": "0.90", "delta": "0.50", "gamma": "0.00002", "theta": "-0.001", "vega": "0.0001"},
    ]
    out = summarize_crypto_chain("BTC-USD", instruments, tickers, summaries, spot=100_000.0, now_ms=now)
    assert out["error"] is None
    assert out["asset_class"] == "crypto_option"
    assert len(out["contracts"]) == 4
    assert all(c["contract"].startswith("BTC-USD-") for c in out["contracts"])
    assert all(c["strike"] > 0 for c in out["contracts"])
    assert {c["side"] for c in out["contracts"]} == {"call", "put"}
    assert out["atm_iv"] == pytest.approx(0.575, abs=0.01)
    assert out["pcr_volume"] == pytest.approx(260 / 170, abs=0.01)
    assert out["pcr_oi"] is None
    assert out["max_pain"] is not None and out["max_pain_basis"] == "volume"
    assert out["skew"] == pytest.approx(0.08, abs=1e-6)


def test_crypto_option_chain_selects_requested_expiry():
    now = 1_800_000_000_000
    exp1 = now + 2 * DAY_MS
    exp2 = now + 9 * DAY_MS
    instruments: list[dict] = []
    tickers: list[dict] = []
    summaries: list[dict] = []
    for label, exp in (("near", exp1), ("far", exp2)):
        for opt_type, side, strike in (("C", "call", 100000), ("P", "put", 100000), ("C", "call", 105000), ("P", "put", 95000)):
            inst_id = f"BTC-USD-{label}-{strike}-{opt_type}"
            instruments.append({
                "instId": inst_id, "instFamily": "BTC-USD", "expTime": str(exp),
                "stk": str(strike), "optType": opt_type,
            })
            tickers.append({
                "instId": inst_id, "bidPx": "0.040", "askPx": "0.042", "last": "0.041", "vol24h": "100",
            })
            summaries.append({"instId": inst_id, "markVol": "0.58", "delta": "0.52" if side == "call" else "-0.48"})

    nearest = summarize_crypto_chain("BTC-USD", instruments, tickers, summaries, spot=100_000.0, now_ms=now)
    assert nearest["error"] is None and nearest["expiration"] == exp1
    assert len(nearest["contracts"]) == 4
    assert all(c["expiration"] == exp1 for c in nearest["contracts"])
    assert exp1 in nearest["expirations"] and exp2 in nearest["expirations"]

    later_date = time.strftime("%Y-%m-%d", time.gmtime(exp2 / 1000))
    later = summarize_crypto_chain(
        "BTC-USD", instruments, tickers, summaries, spot=100_000.0, now_ms=now, expiration=later_date
    )
    assert later["error"] is None and later["expiration"] == exp2
    assert len(later["contracts"]) == 4
    assert all(c["expiration"] == exp2 and later_date not in c["contract"] for c in later["contracts"])
    assert later["dte"] == 9


def test_stock_option_chain_summary():
    now_ms = int(time.time() * 1000)
    exp_s = (now_ms + 7 * DAY_MS) / 1000
    side = ["call", "call", "put", "put"]
    payload = {
        "s": "ok",
        "strike": [100, 105, 100, 95],
        "side": side,
        "expiration": [exp_s] * 4,
        "bid": [5.0, 2.0, 4.0, 2.5],
        "ask": [5.4, 2.3, 4.4, 2.8],
        "last": [5.2, 2.1, 4.2, 2.6],
        "volume": [10, 5, 20, 15],
        "openInterest": [100, 40, 150, 120],
        "iv": [0.30, 0.32, 0.34, 0.38],
        "delta": [0.55, 0.30, -0.45, -0.25],
        "gamma": [0.02, 0.01, 0.02, 0.01],
        "theta": [-0.05, -0.03, -0.04, -0.02],
        "vega": [0.10, 0.08, 0.09, 0.07],
        "underlyingPrice": [102.0, 102.0, 102.0, 102.0],
        "updated": [exp_s] * 4,
    }
    out = summarize_stock_chain("AAPL", payload, expirations=["2030-01-18"])
    assert out["error"] is None
    assert out["asset_class"] == "stock_option" and out["delayed"] is True
    assert out["spot"] == pytest.approx(102.0)
    assert len(out["contracts"]) == 4
    assert out["pcr_oi"] == pytest.approx(270 / 140, abs=0.01)
    assert out["atm_iv"] is not None and 0.30 < out["atm_iv"] < 0.36
    assert out["skew"] == pytest.approx(0.06, abs=1e-6)
    assert out["max_pain"] is not None and out["max_pain_basis"] == "open_interest"


def _yahoo_options_payload(exp_s: int, spot: float = 100.0) -> dict:
    def contract(symbol: str, strike: float, iv: float | None, bid: float, ask: float, oi: int, volume: int) -> dict:
        return {
            "contractSymbol": symbol, "strike": strike, "expiration": exp_s, "bid": bid, "ask": ask,
            "lastPrice": (bid + ask) / 2, "volume": volume, "openInterest": oi,
            "impliedVolatility": iv,
        }

    calls = [
        contract("AAPL-X-C90", 90.0, 0.34, 11.0, 11.4, 40, 10),
        contract("AAPL-X-C95", 95.0, 0.31, 6.2, 6.5, 60, 12),
        contract("AAPL-X-C100", 100.0, 0.28, 2.6, 2.8, 100, 30),
        contract("AAPL-X-C105", 105.0, 0.26, 1.0, 1.1, 80, 20),
        contract("AAPL-X-C110", 110.0, 0.27, 0.4, 0.5, 30, 5),
    ]
    puts = [
        contract("AAPL-X-P90", 90.0, 0.38, 1.0, 1.1, 30, 8),
        contract("AAPL-X-P95", 95.0, 0.36, 2.5, 2.7, 70, 15),
        contract("AAPL-X-P100", 100.0, 0.30, 5.5, 5.8, 90, 25),
        contract("AAPL-X-P105", 105.0, None, 10.0, 10.5, 20, 4),
    ]
    return {
        "optionChain": {
            "result": [{
                "underlyingSymbol": "AAPL",
                "expirationDates": [exp_s, exp_s + 7 * 86400],
                "quote": {"regularMarketPrice": spot, "regularMarketTime": exp_s - 3600},
                "options": [{"expirationDate": exp_s, "calls": calls, "puts": puts}],
            }]
        }
    }


def test_yahoo_stock_option_chain_summary():
    exp_s = (int(time.time()) // 86400 + 7) * 86400
    out = summarize_yahoo_stock_chain("AAPL", _yahoo_options_payload(exp_s), expiration=None)
    assert out["error"] is None
    assert out["source"] == "yahoo_finance" and out["delayed"] is True
    assert out["spot"] == pytest.approx(100.0)
    assert out["expiration"] == exp_s * 1000
    assert len(out["contracts"]) == 9
    assert all(c["delta"] is None for c in out["contracts"])
    assert out["atm_iv"] == pytest.approx(0.29, abs=1e-6)
    assert out["skew"] == pytest.approx(0.10, abs=1e-6)
    assert out["skew_basis"] == "OTM 2-8%"
    assert out["pcr_oi"] == pytest.approx(210 / 310, abs=1e-3)
    assert out["max_pain"] is not None and out["max_pain_basis"] == "open_interest"
    assert "Yahoo Finance" in out["notes"]


def test_yahoo_chain_ignores_implied_volatility_without_quotes():
    exp_s = (int(time.time()) // 86400 + 7) * 86400
    payload = _yahoo_options_payload(exp_s)
    for side in ("calls", "puts"):
        for contract in payload["optionChain"]["result"][0]["options"][0][side]:
            contract["bid"] = 0.0
            contract["ask"] = 0.0
            contract["impliedVolatility"] = 0.5
    out = summarize_yahoo_stock_chain("AAPL", payload)
    assert out["error"] is None
    assert out["atm_iv"] is None and out["skew"] is None
    assert out["total_oi"] and out["max_pain"] is not None
    assert "market is closed" in out["notes"]


def test_stock_option_summary_falls_back_to_yahoo(monkeypatch):
    exp_s = (int(time.time()) // 86400 + 7) * 86400
    payload = _yahoo_options_payload(exp_s)
    providers = PublicProviders()

    def reject_marketdata(url, **kwargs):
        raise PublicDataError("HTTP 401 from api.marketdata.app")

    monkeypatch.setattr(providers, "_fetch_json", reject_marketdata)
    monkeypatch.setattr(providers, "_yahoo_options_get", lambda path, params=None: payload)
    out = providers.stock_option_summary("NVDA")
    assert out["error"] is None
    assert out["source"] == "yahoo_finance"
    assert out["spot"] == pytest.approx(100.0) and len(out["contracts"]) == 9
    assert any(p["id"] == "yahoo" and "option" in p["use"] for p in providers.status()["providers"])


def test_stock_option_expirations_falls_back_to_yahoo(monkeypatch):
    exp_s = (int(time.time()) // 86400 + 7) * 86400
    payload = _yahoo_options_payload(exp_s)
    providers = PublicProviders()

    def reject_marketdata(url, **kwargs):
        raise PublicDataError("HTTP 401 from api.marketdata.app")

    monkeypatch.setattr(providers, "_fetch_json", reject_marketdata)
    monkeypatch.setattr(providers, "_yahoo_options_get", lambda path, params=None: payload)
    out = providers.stock_option_expirations("NVDA")
    expected = sorted({
        datetime.fromtimestamp(int(exp_s), tz=timezone.utc).date().isoformat(),
        datetime.fromtimestamp(int(exp_s + 7 * 86400), tz=timezone.utc).date().isoformat(),
    })
    assert out == expected
    assert "marketdata.app" not in providers.status()["last_errors"]


def test_stock_option_expirations_keeps_marketdata_error_when_yahoo_fails(monkeypatch):
    providers = PublicProviders()

    def reject_marketdata(url, **kwargs):
        raise PublicDataError("HTTP 401 from api.marketdata.app")

    def reject_yahoo(path, params=None):
        raise PublicDataError("HTTP 403 from query1.finance.yahoo.com")

    monkeypatch.setattr(providers, "_fetch_json", reject_marketdata)
    monkeypatch.setattr(providers, "_yahoo_options_get", reject_yahoo)
    out = providers.stock_option_expirations("NVDA")
    assert out == []
    assert "marketdata.app" in providers.status()["last_errors"]


def test_automation_rule_lifecycle_and_runs(settings, db):
    providers = FakeProviders()
    automation.ensure_default_rules(db)
    rules = automation.list_rules(db)
    assert len(rules) == 5
    enabled = [r for r in rules if r["enabled"]]
    assert len(enabled) == 2 and all(r["kind"] == "sniper_scan" for r in enabled)
    assert all("options" not in str(r["asset_class"]) for r in enabled)
    exec_rules = [r for r in enabled if "paper_ticket" in r["actions"]]
    assert len(exec_rules) == 1
    exec_cond = exec_rules[0]["conditions"]
    assert exec_cond["paper_max_orders_per_run"] == 1
    assert exec_cond["paper_max_order_notional"] == pytest.approx(250.0)
    assert exec_cond["paper_max_orders_per_day"] == 2
    assert exec_cond["paper_min_grade"] == "A"

    rule = automation.create_rule(db, {
        "name": "Test scan", "kind": "sniper_scan", "asset_class": "crypto", "timeframe": "1h",
        "symbols": "BTC/USDT", "interval_seconds": 60, "enabled": False,
        "conditions": {"min_score": 0, "notify_min_grade": "A"},
        "actions": ["store"],
    })
    assert rule["enabled"] is False and rule["symbols"] == ["BTC/USDT"]

    with pytest.raises(ValueError):
        automation.create_rule(db, {"name": "Bad", "kind": "sniper_scan", "interval_seconds": 5})
    with pytest.raises(ValueError):
        automation.update_rule(db, rule["rule_id"], {"kind": "daily_report"})

    updated = automation.update_rule(db, rule["rule_id"], {
        "enabled": True, "interval_seconds": 120, "conditions": {"min_score": 0, "notify_min_grade": "A"},
    })
    assert updated["enabled"] is True and updated["interval_seconds"] == 120
    assert updated["next_run_at"] is not None

    result = automation.run_rule(settings, db, updated, trigger="manual", providers=providers)
    assert result["status"] == "ok", result
    assert "setup" in result["summary"] or "Scanned" in result["summary"]
    runs = automation.recent_runs(db)
    assert runs and runs[0]["run_id"] == result["run_id"] and runs[0]["trigger"] == "manual"
    after = automation.get_rule(db, rule["rule_id"])
    assert after["last_status"] == "ok" and after["last_run_at"] is not None

    options_rule = automation.create_rule(db, {
        "name": "Options review", "kind": "options_scan", "symbols": ["AAPL"],
        "interval_seconds": 900, "enabled": False,
        "conditions": {"notify_min_atm_iv": 0.9}, "actions": ["store", "notify"],
    })
    quiet_run = automation.run_rule(settings, db, options_rule, trigger="manual", providers=providers)
    assert quiet_run["status"] == "ok" and quiet_run["details"]["high_iv"] == []
    assert "notification" not in quiet_run["details"]
    loud_rule = automation.update_rule(db, options_rule["rule_id"], {
        "conditions": {"notify_min_atm_iv": 0.1}, "actions": ["store", "notify"],
    })
    loud_run = automation.run_rule(settings, db, loud_rule, trigger="manual", providers=providers)
    assert loud_run["status"] == "ok" and loud_run["details"]["high_iv"]
    assert "notification" in loud_run["details"]

    report_rule = automation.create_rule(db, {
        "name": "Report refresh", "kind": "daily_report", "interval_seconds": 3600, "enabled": False,
    })
    report_run = automation.run_rule(settings, db, report_rule, trigger="manual", providers=providers)
    assert report_run["status"] == "ok" and "Report refreshed" in report_run["summary"]

    automation.delete_rule(db, rule["rule_id"])
    with pytest.raises(KeyError):
        automation.get_rule(db, rule["rule_id"])


def test_automation_places_capped_paper_ticket_orders(settings, db):
    providers = FakeProviders()
    ticket.ensure_ticket_account(db)
    rule = automation.create_rule(db, {
        "name": "Paper execution", "kind": "sniper_scan", "asset_class": "crypto",
        "symbols": ["BTC/USDT", "ETH/USDT"], "timeframe": "1h", "interval_seconds": 60, "enabled": False,
        "conditions": {
            "min_score": 0, "allow_short": False, "paper_min_grade": "C",
            "paper_max_orders_per_run": 1, "paper_max_order_notional": 100.0, "paper_max_orders_per_day": 2,
        },
        "actions": ["store", "paper_ticket"],
    })
    assert rule["actions"] == ["store", "paper_ticket"]
    run = automation.run_rule(settings, db, rule, trigger="manual", providers=providers)
    assert run["status"] == "ok", run
    details = run["details"]["ticket"]
    assert details["paper_only"] is True
    assert details["caps"] == {
        "min_grade": "C", "max_orders_per_run": 1, "max_order_notional": 100.0, "max_orders_per_day": 2,
        "server_max_orders_per_day": 20, "server_max_debit_per_day": 5000.0,
    }
    assert details["quote_policy"]["require_valid_spread"] is True
    assert len(details["orders"]) == 1 and details["orders"][0]["status"] == "filled"
    assert any("per-run paper order cap" in str(s.get("reason")) for s in details["skipped"])
    book = ticket.ticket_portfolio(db)
    assert len(book["orders"]) == 1
    order = book["orders"][0]
    assert order["mode"] == "paper" and order["broker"] == "sim-ticket" and order["side"] == "buy"
    assert order["notional"] + order["fee"] <= 100.0 + 1e-6
    assert order["meta"]["origin"]["type"] == "automation"
    assert order["meta"]["origin"]["rule_id"] == rule["rule_id"]
    assert any(c["name"] == "automation_cap" and c["passed"] for c in order["meta"]["checks"])
    tight = ticket.preview_ticket(
        db, providers, settings,
        {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 1},
        max_all_in=50.0,
    )
    assert tight["ok"] is False and any(c["name"] == "automation_cap" and not c["passed"] for c in tight["checks"])
    with pytest.raises(ValueError):
        ticket.submit_ticket_order(
            settings, db, providers,
            {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 1},
            max_all_in=50.0,
        )

    # A manual ticket order must not consume the automation daily cap.
    ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    run2 = automation.run_rule(settings, db, rule, trigger="manual", providers=providers)
    assert run2["status"] == "ok" and len(run2["details"]["ticket"]["orders"]) == 1
    run3 = automation.run_rule(settings, db, rule, trigger="manual", providers=providers)
    assert run3["status"] == "ok" and run3["details"]["ticket"]["orders"] == []
    assert run3["details"]["ticket"]["daily_after"] == 2
    skipped_text = " | ".join(str(s.get("reason")) for s in run3["details"]["ticket"]["skipped"])
    assert "rule daily paper order cap" in skipped_text
    orders = ticket.ticket_portfolio(db, order_limit=20)["orders"]
    origins = [o["meta"].get("origin") for o in orders]
    assert sum(1 for o in origins if isinstance(o, dict) and o.get("type") == "automation") == 2
    assert all(o["mode"] == "paper" for o in orders)


def test_automation_paper_caps_clamp_and_action_scope(settings, db):
    rule = automation.create_rule(db, {
        "name": "Caps", "kind": "sniper_scan", "interval_seconds": 60, "enabled": False,
        "conditions": {
            "paper_max_orders_per_run": 99, "paper_max_order_notional": 999999,
            "paper_max_orders_per_day": 0, "paper_min_grade": "bad",
        },
        "actions": ["paper_ticket"],
    })
    cond = rule["conditions"]
    assert cond["paper_max_orders_per_run"] == 5
    assert cond["paper_max_order_notional"] == pytest.approx(10_000.0)
    assert cond["paper_max_orders_per_day"] == 1
    assert cond["paper_min_grade"] == "A"
    assert rule["actions"] == ["store", "paper_ticket"]
    tiny = automation.create_rule(db, {
        "name": "Tiny cap", "kind": "sniper_scan", "interval_seconds": 60, "enabled": False,
        "conditions": {"paper_max_order_notional": 1}, "actions": ["paper_ticket"],
    })
    assert tiny["conditions"]["paper_max_order_notional"] == pytest.approx(10.0)

    opt = automation.create_rule(db, {
        "name": "Options no ticket", "kind": "options_scan", "interval_seconds": 60, "enabled": False,
        "actions": ["paper_ticket", "notify"],
    })
    assert opt["actions"] == ["store", "notify"]
    report = automation.create_rule(db, {
        "name": "Report no ticket", "kind": "daily_report", "interval_seconds": 60, "enabled": False,
        "actions": ["paper_ticket"],
    })
    assert report["actions"] == ["store"]


def test_automation_daily_caps_per_rule_and_server_order_ceiling(settings, db, monkeypatch):
    providers = FakeProviders()
    monkeypatch.setattr(automation, "GLOBAL_PAPER_MAX_ORDERS_PER_DAY", 2)
    monkeypatch.setattr(automation, "GLOBAL_PAPER_MAX_DEBIT_PER_DAY", 1000.0)

    def make_rule(name):
        return automation.create_rule(db, {
            "name": name, "kind": "sniper_scan", "asset_class": "crypto", "symbols": ["BTC/USDT"],
            "timeframe": "1h", "interval_seconds": 60, "enabled": False,
            "conditions": {
                "min_score": 0, "allow_short": False, "paper_min_grade": "C",
                "paper_max_orders_per_run": 1, "paper_max_order_notional": 50.0, "paper_max_orders_per_day": 1,
            },
            "actions": ["store", "paper_ticket"],
        })

    rule_a, rule_b, rule_c = make_rule("Rule A"), make_rule("Rule B"), make_rule("Rule C")
    run_a = automation.run_rule(settings, db, rule_a, providers=providers)
    assert run_a["status"] == "ok" and len(run_a["details"]["ticket"]["orders"]) == 1
    assert run_a["details"]["ticket"]["daily_after"] == 1
    assert run_a["details"]["ticket"]["global_daily_after"] == 1

    run_a2 = automation.run_rule(settings, db, rule_a, providers=providers)
    assert run_a2["details"]["ticket"]["orders"] == []
    assert any("rule daily paper order cap" in str(s.get("reason")) for s in run_a2["details"]["ticket"]["skipped"])

    run_b = automation.run_rule(settings, db, rule_b, providers=providers)
    assert run_b["status"] == "ok" and len(run_b["details"]["ticket"]["orders"]) == 1
    assert run_b["details"]["ticket"]["daily_after"] == 1
    assert run_b["details"]["ticket"]["global_daily_after"] == 2

    run_c = automation.run_rule(settings, db, rule_c, providers=providers)
    assert run_c["details"]["ticket"]["orders"] == []
    assert any("server daily automation order cap" in str(s.get("reason")) for s in run_c["details"]["ticket"]["skipped"])


def test_automation_server_daily_debit_ceiling(settings, db, monkeypatch):
    providers = FakeProviders()
    monkeypatch.setattr(automation, "GLOBAL_PAPER_MAX_DEBIT_PER_DAY", 60.0)

    def make_rule(name):
        return automation.create_rule(db, {
            "name": name, "kind": "sniper_scan", "asset_class": "crypto", "symbols": ["BTC/USDT"],
            "timeframe": "1h", "interval_seconds": 60, "enabled": False,
            "conditions": {
                "min_score": 0, "allow_short": False, "paper_min_grade": "C",
                "paper_max_orders_per_run": 1, "paper_max_order_notional": 50.0, "paper_max_orders_per_day": 5,
            },
            "actions": ["store", "paper_ticket"],
        })

    rule_a, rule_b, rule_c = make_rule("Debit A"), make_rule("Debit B"), make_rule("Debit C")
    first = automation.run_rule(settings, db, rule_a, providers=providers)
    assert len(first["details"]["ticket"]["orders"]) == 1
    assert first["details"]["ticket"]["global_debit_after"] == pytest.approx(50.0, abs=1e-3)

    second = automation.run_rule(settings, db, rule_b, providers=providers)
    assert len(second["details"]["ticket"]["orders"]) == 1
    assert second["details"]["ticket"]["global_debit_after"] <= 60.0 + 1e-6

    third = automation.run_rule(settings, db, rule_c, providers=providers)
    assert third["details"]["ticket"]["orders"] == []
    reasons = " | ".join(str(s.get("reason")) for s in third["details"]["ticket"]["skipped"])
    assert "server daily automation notional cap" in reasons
    assert ticket.ticket_portfolio(db)["cashflow"]["fees_paid"] > 0


def test_automation_skips_stale_and_unquoted_quotes(settings, db, monkeypatch):
    providers = FakeProviders()
    original_quote_for = providers.quote_for

    def stale_quote(asset_class, symbol):
        item = dict(original_quote_for(asset_class, symbol))
        item["ts"] = utc_now_ms() - 3 * 3_600_000
        item["delayed"] = True
        return item

    monkeypatch.setattr(providers, "quote_for", stale_quote)
    stale_rule = automation.create_rule(db, {
        "name": "Stale stock", "kind": "sniper_scan", "asset_class": "stocks", "symbols": ["AAPL"],
        "timeframe": "1d", "interval_seconds": 60, "enabled": False,
        "conditions": {
            "min_score": 0, "allow_short": False, "paper_min_grade": "C",
            "paper_max_orders_per_run": 1, "paper_max_order_notional": 100.0, "paper_max_orders_per_day": 2,
        },
        "actions": ["store", "paper_ticket"],
    })
    stale_run = automation.run_rule(settings, db, stale_rule, providers=providers)
    assert stale_run["status"] == "ok", stale_run
    stale_ticket = stale_run["details"]["ticket"]
    assert stale_ticket["orders"] == []
    stale_reasons = " | ".join(str(s.get("reason")) for s in stale_ticket["skipped"])
    assert "stale quote" in stale_reasons
    assert ticket.ticket_portfolio(db)["orders"] == []

    def unquoted(asset_class, symbol):
        item = dict(original_quote_for(asset_class, symbol))
        item["bid"] = None
        item["ask"] = None
        return item

    monkeypatch.setattr(providers, "quote_for", unquoted)
    unquoted_rule = automation.update_rule(db, stale_rule["rule_id"], {"name": "No spread stock"})
    unquoted_run = automation.run_rule(settings, db, unquoted_rule, providers=providers)
    assert unquoted_run["status"] == "ok", unquoted_run
    unquoted_ticket = unquoted_run["details"]["ticket"]
    assert unquoted_ticket["orders"] == []
    unquoted_reasons = " | ".join(str(s.get("reason")) for s in unquoted_ticket["skipped"])
    assert "bid/ask" in unquoted_reasons
    assert ticket.ticket_portfolio(db)["orders"] == []


def test_default_rules_upgrade_old_four_rule_set(db):
    assert automation.ensure_default_rules(db) == 5
    rules = automation.list_rules(db)
    execution = next(r for r in rules if r["name"] == "Sniper paper execution")
    automation.delete_rule(db, execution["rule_id"])
    assert len(automation.list_rules(db)) == 4
    assert automation.ensure_default_rules(db) == 1
    names = [r["name"] for r in automation.list_rules(db)]
    assert names.count("Sniper paper execution") == 1
    assert automation.ensure_default_rules(db) == 0
    restored = next(r for r in automation.list_rules(db) if r["name"] == "Sniper paper execution")
    assert "paper_ticket" in restored["actions"]
    assert restored["conditions"]["paper_max_orders_per_day"] == 2


def test_automation_ticket_skips_option_ideas(settings, db):
    providers = FakeProviders()
    rule = automation.create_rule(db, {
        "name": "Options idea skip", "kind": "sniper_scan", "asset_class": "options",
        "symbols": ["BTC-USD"], "timeframe": "auto", "interval_seconds": 60, "enabled": False,
        "conditions": {"min_score": 0, "paper_min_grade": "C", "paper_max_orders_per_run": 1},
        "actions": ["store", "paper_ticket"],
    })
    run = automation.run_rule(settings, db, rule, trigger="manual", providers=providers)
    assert run["status"] == "ok", run
    ticket_details = run["details"]["ticket"]
    assert ticket_details["orders"] == []
    assert any("no option orders" in str(s.get("reason")) for s in ticket_details["skipped"])
    assert ticket.ticket_portfolio(db)["orders"] == []


def test_sim_ticket_preview_fill_sell_and_resting_limit(settings, db):
    providers = FakeProviders()
    payload = {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.5}
    preview = ticket.preview_ticket(db, providers, settings, payload)
    assert preview["ok"] is True and preview["status"] == "would_fill"
    assert preview["fill_price"] >= preview["quote"]["ask"]
    assert preview["fee"] > 0

    result = ticket.submit_ticket_order(settings, db, providers, payload)
    assert result["status"] == "filled"
    assert result["order"]["status"] == "filled"
    assert result["order"]["fill_price"] == pytest.approx(preview["fill_price"])
    book = ticket.ticket_portfolio(db)
    assert book["exists"] is True
    assert len(book["positions"]) == 1 and book["positions"][0]["symbol"] == "BTC/USDT"
    assert book["cash"] < book["starting_cash"]

    bad = {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 5}
    denied = ticket.preview_ticket(db, providers, settings, bad)
    assert denied["ok"] is False
    with pytest.raises(ValueError):
        ticket.submit_ticket_order(settings, db, providers, bad)

    sold = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 0.25,
    })
    assert sold["status"] == "filled"
    book2 = ticket.ticket_portfolio(db)
    assert book2["positions"][0]["quantity"] == pytest.approx(0.25)
    assert book2["cashflow"]["fees_paid"] > 0
    buy_order = result["order"]
    avg_with_fee = (buy_order["notional"] + buy_order["fee"]) / 0.5
    assert book2["positions"][0]["avg_entry_price"] == pytest.approx(avg_with_fee)
    expected_realized = 0.25 * (sold["order"]["fill_price"] - avg_with_fee) - sold["order"]["fee"]
    assert sold["order"]["realized_pnl"] == pytest.approx(expected_realized)
    assert book2["equity_at_cost"] == pytest.approx(book2["starting_cash"] + sold["order"]["realized_pnl"])

    rest = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 50.0,
    })
    assert rest["status"] == "open" and rest["order"]["fill_price"] is None
    book3 = ticket.ticket_portfolio(db)
    assert book3["open_orders"] == 1


def test_ticket_topline_marks_cancel_and_close(settings, db):
    providers = FakeProviders()
    ticket.ensure_ticket_account(db)
    bought = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.5,
    })
    assert bought["status"] == "filled"
    marked = ticket.ticket_portfolio(db, providers=providers)
    assert marked["positions"][0]["mark_source"] == "fake"
    pos = marked["positions"][0]
    assert pos["market_price"] == pytest.approx(100.0)
    assert pos["market_value"] == pytest.approx(50.0)
    assert marked["positions_value"] == pytest.approx(50.0)
    assert marked["cash"] < marked["starting_cash"]
    assert marked["equity"] == pytest.approx(marked["cash"] + marked["positions_value"])
    assert marked["exposure"] == pytest.approx(50.0 / marked["equity"])
    assert marked["cashflow"]["equity"] == pytest.approx(marked["equity"])

    rest = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 50.0,
    })
    assert rest["status"] == "open"
    cancelled = ticket.cancel_ticket_order(db, rest["order"]["order_id"])
    assert cancelled["cancelled"] is True
    assert cancelled["ticket"]["open_orders"] == 0
    cancelled_row = next(o for o in cancelled["ticket"]["orders"] if o["order_id"] == rest["order"]["order_id"])
    assert cancelled_row["status"] == "cancelled"
    with pytest.raises(ValueError, match="only open orders"):
        ticket.cancel_ticket_order(db, rest["order"]["order_id"])

    closed = ticket.close_ticket_position(settings, db, providers, "BTC/USDT")
    assert closed["status"] == "filled"
    assert closed["order"]["side"] == "sell" and closed["order"]["quantity"] == pytest.approx(0.5)
    after = ticket.ticket_portfolio(db, providers=providers)
    assert after["positions"] == [] and after["positions_value"] == 0
    assert after["exposure"] == 0 and after["open_positions"] == 0
    assert after["cash"] > marked["cash"]
    assert after["cashflow"]["realized_pnl"] < 0  # round trip at the same public mid pays fees/spread
    with pytest.raises(ValueError, match="no open ticket position"):
        ticket.close_ticket_position(settings, db, providers, "BTC/USDT")


def test_live_gateway_locked_until_gates_and_arm(db):
    key, secret = "TESTKEY123456", "TESTSECRET987654"
    locked = live.live_readiness({})
    assert locked["submit_unlocked"] is False and locked["armed"] is False
    assert locked["real_money"] is False

    env = {
        "ALPACA_API_KEY": key, "ALPACA_API_SECRET": secret, "ALPACA_ENV": "paper",
        live.LIVE_GATE_ENV: live.LIVE_GATE_VALUE,
    }
    ready = live.live_readiness(env)
    assert ready["broker"] == "alpaca"
    assert ready["submit_unlocked"] is True and ready["real_money"] is False
    assert ready["max_order_notional"] == pytest.approx(5000.0)
    assert live.live_max_order_notional({"DESK_LIVE_MAX_NOTIONAL": "2500"}) == pytest.approx(2500.0)
    assert key not in repr(ready) and secret not in repr(ready)

    calls: list[tuple] = []

    def transport(method, url, payload, headers):
        calls.append((method, url, payload, headers))
        return {"id": "ord-123", "status": "accepted", "symbol": "AAPL", "qty": "1", "limit_price": "150"}

    gateway = live.AlpacaGateway(env=env, transport=transport)
    arm_state = live.LiveArmState()
    order = {"symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1, "limit_price": 150}

    with pytest.raises(live.LiveTradingLocked):
        live.submit_live_order(db, arm_state, gateway, order)
    assert calls == []

    with pytest.raises(ValueError):
        arm_state.arm("wrong phrase", gateway.readiness())
    armed = arm_state.arm(live.LIVE_ARM_PHRASE, gateway.readiness())
    assert armed["armed"] is True

    result = live.submit_live_order(db, arm_state, gateway, order)
    assert result["mode"] == "alpaca_paper" and result["real_money"] is False
    method, url, payload, headers = calls[0]
    assert method == "POST" and "paper-api.alpaca.markets" in url and url.endswith("/v2/orders")
    assert payload["type"] == "limit" and payload["limit_price"] == "150"
    assert "asset_class" not in payload
    assert headers["APCA-API-KEY-ID"] == key
    audits = live.recent_audits(db)
    assert audits and audits[0]["status"] == "submitted" and audits[0]["broker_order_id"] == "ord-123"

    option_result = live.submit_live_order(db, arm_state, gateway, {
        "symbol": "aapl270115c00005000", "asset_class": "option", "side": "buy", "quantity": 1, "limit_price": 2.5,
    })
    assert option_result["mode"] == "alpaca_paper"
    assert calls[1][2]["asset_class"] == "us_option"
    assert calls[1][2]["symbol"] == "AAPL270115C00005000"

    with pytest.raises(ValueError) as excinfo:
        live.submit_live_order(db, arm_state, gateway, {
            "symbol": "not a symbol", "asset_class": "crypto", "side": "buy", "quantity": 1, "limit_price": 100,
        })
    assert "invalid crypto symbol" in str(excinfo.value)
    with pytest.raises(ValueError) as excinfo:
        live.submit_live_order(db, arm_state, gateway, {
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 100, "limit_price": 150,
        })
    assert "exceeds the live max order limit" in str(excinfo.value)
    rejected_audits = [a for a in live.recent_audits(db, limit=50) if a["status"] == "rejected"]
    assert len(rejected_audits) == 2
    rejected_errors = " | ".join(a["error"] or "" for a in rejected_audits)
    assert "invalid crypto symbol" in rejected_errors and "exceeds the live max order limit" in rejected_errors

    arm_state.disarm()
    with pytest.raises(live.LiveTradingLocked):
        live.submit_live_order(db, arm_state, gateway, order)

    live_env = dict(env, ALPACA_ENV="live")
    gateway_live = live.AlpacaGateway(env=live_env, transport=transport)
    state_live = live.LiveArmState()
    with pytest.raises(ValueError):
        state_live.arm(live.LIVE_ARM_PHRASE, gateway_live.readiness())
    state_live.arm(live.LIVE_ARM_PHRASE, gateway_live.readiness(), confirm_real_money=True)
    with pytest.raises(ValueError) as excinfo:
        live.submit_live_order(db, state_live, gateway_live, order)
    assert "explicit confirmation" in str(excinfo.value)
    real = live.submit_live_order(db, state_live, gateway_live, dict(order, confirm_real_money=True))
    assert real["mode"] == "live" and real["real_money"] is True
    assert "api.alpaca.markets" in calls[-1][1] and "paper-api" not in calls[-1][1]

    assert gateway._normalize_symbol("btc/usd", "crypto") == ("BTC/USD", "crypto", "gtc")
    with pytest.raises(ValueError):
        gateway._normalize_symbol("AAPL270115C00005000", "stock")


class _MoverProviders(FakeProviders):
    """Fake provider whose public prices can be moved between calls."""

    def __init__(self) -> None:
        super().__init__()
        self.crypto_px = 100.0
        self.stock_px = 100.0

    def crypto_quote(self, symbol: str) -> dict:
        return quote(self._crypto_symbol(symbol), price=self.crypto_px, cls="crypto")

    def stock_quote(self, symbol: str) -> dict:
        sym = str(symbol or "").upper()
        cls = "etf" if sym in {"SPY", "QQQ"} else "stock"
        return quote(sym, price=self.stock_px, cls=cls)


def _volatile_bars(amp: float, drift: float = 0.0005, n: int = 110) -> list[dict]:
    out: list[dict] = []
    ts0 = 1_700_000_000_000
    price = 100.0
    for i in range(n):
        step = amp if i % 2 == 0 else -amp
        close = price * (1.0 + drift + step)
        out.append({
            "ts": ts0 + i * DAY_MS, "open": price, "high": max(price, close) * 1.002,
            "low": min(price, close) * 0.998, "close": close, "volume": 1000.0, "quote_volume": close * 1000.0,
        })
        price = close
    return out


class _VolatileProviders(FakeProviders):
    def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict]:
        amps = {"BTC/USDT": 0.005, "ETH/USDT": 0.03, "SOL/USDT": 0.015}
        self.candle_calls.append((str(symbol), str(timeframe)))
        return _volatile_bars(amps.get(self._crypto_symbol(symbol), 0.02))

    def stock_candles(self, symbol: str, timeframe: str = "1d") -> list[dict]:
        return _volatile_bars(0.012)


def test_ticket_protections_cooldown_and_loss_streak(settings, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)
    buy = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 1,
    })
    assert buy["status"] == "filled"
    providers.crypto_px = 90.0
    loss = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 1,
    })
    assert loss["order"]["realized_pnl"] < 0

    prot = ticket.ticket_protections(db)
    assert prot["enabled"] is True and prot["buy_blocked"] is False
    info = prot["symbols"]["BTC/USDT"]
    assert info["losing_closes_24h"] == 1
    assert info["cooldown_until"] == fixed + ticket.PROTECTION_COOLDOWN_MS
    blocked = ticket.preview_ticket(db, providers, settings, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.01,
    })
    assert blocked["ok"] is False
    check = next(c for c in blocked["checks"] if c["name"] == "protection")
    assert check["passed"] is False and "cooldown" in check["detail"]
    with pytest.raises(ValueError, match="cooldown"):
        ticket.submit_ticket_order(settings, db, providers, {
            "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.01,
        })
    sell_check = ticket.preview_ticket(db, providers, settings, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 0.01,
    })
    assert not any(c["name"] == "protection" for c in sell_check["checks"])
    later = ticket.ticket_protections(db, now_ms=fixed + ticket.PROTECTION_COOLDOWN_MS + 1000)
    assert later["symbols"]["BTC/USDT"]["cooldown_until"] is None

    for sym in ("ETH/USDT", "SOL/USDT"):
        providers.crypto_px = 100.0
        assert ticket.submit_ticket_order(settings, db, providers, {
            "asset_class": "crypto", "symbol": sym, "side": "buy", "order_type": "market", "quantity": 1,
        })["status"] == "filled"
        providers.crypto_px = 90.0
        assert ticket.submit_ticket_order(settings, db, providers, {
            "asset_class": "crypto", "symbol": sym, "side": "sell", "order_type": "market", "quantity": 1,
        })["order"]["realized_pnl"] < 0

    streak = ticket.ticket_protections(db)
    assert streak["losing_closes_today"] == 3 and streak["buy_blocked"] is True
    assert "loss-streak" in (streak["block_reason"] or "")
    aapl = ticket.preview_ticket(db, providers, settings, {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    protection_check = next(c for c in aapl["checks"] if c["name"] == "protection")
    assert protection_check["passed"] is False and "loss-streak" in protection_check["detail"]
    next_day = ticket.ticket_protections(db, now_ms=fixed + DAY_MS)
    assert next_day["buy_blocked"] is False and next_day["losing_closes_today"] == 0


def test_ticket_daily_loss_limit_pauses_buys(settings, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)
    buy = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 200,
    })
    assert buy["status"] == "filled"
    providers.crypto_px = 45.0
    sell = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 200,
    })
    assert sell["order"]["realized_pnl"] < -2000
    prot = ticket.ticket_protections(db)
    assert prot["buy_blocked"] is True and "daily loss limit" in (prot["block_reason"] or "")
    assert prot["block_until"] == fixed - (fixed % DAY_MS) + DAY_MS
    preview = ticket.preview_ticket(db, providers, settings, {
        "asset_class": "crypto", "symbol": "ETH/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    assert preview["ok"] is False
    assert next(c for c in preview["checks"] if c["name"] == "protection")["passed"] is False
    assert ticket.ticket_protections(db, now_ms=fixed + DAY_MS)["buy_blocked"] is False


def test_resting_limit_autofills_on_sync_and_records_events(settings, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)
    rest = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 95.0,
    })
    assert rest["status"] == "open"
    events = ticket.ticket_events(db)
    assert len(events) == 1 and events[0]["event_type"] == "submitted"
    assert events[0]["order_id"] == rest["order"]["order_id"]
    first = ticket.process_open_ticket_orders(settings, db, providers, now_ms=fixed)
    assert first["checked"] == 1 and first["filled"] == [] and first["still_open"] == 1

    providers.stock_px = 90.0
    sync = ticket.process_open_ticket_orders(settings, db, providers, now_ms=fixed + 1000)
    assert sync["checked"] == 1 and len(sync["filled"]) == 1 and sync["still_open"] == 0
    filled = sync["filled"][0]
    assert filled["status"] == "filled" and filled["fill_price"] <= 95.0 + 1e-9
    book = ticket.ticket_portfolio(db, providers=providers)
    assert book["open_orders"] == 0 and book["positions"][0]["symbol"] == "AAPL"
    assert [e["event_type"] for e in ticket.ticket_events(db)[:2]] == ["filled", "submitted"]
    assert ticket.ticket_events(db)[0]["detail"]["by"] == "order_sync"

    providers.stock_px = 91.0
    sell_rest = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "sell", "order_type": "limit", "quantity": 1, "limit_price": 110.0,
    })
    assert sell_rest["status"] == "open"
    providers.stock_px = 125.0
    sync2 = ticket.process_open_ticket_orders(settings, db, providers)
    assert len(sync2["filled"]) == 1 and sync2["filled"][0]["side"] == "sell"
    assert sync2["filled"][0]["realized_pnl"] > 0
    book2 = ticket.ticket_portfolio(db, providers=providers)
    assert book2["positions"] == [] and book2["open_orders"] == 0

    providers.stock_px = 100.0
    low = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "MSFT", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 50.0,
    })
    ticket.cancel_ticket_order(db, low["order"]["order_id"])
    all_events = ticket.ticket_events(db)
    assert any(e["event_type"] == "cancelled" and e["order_id"] == low["order"]["order_id"] for e in all_events)


def test_allocation_planner_inverse_vol_cap_and_cash():
    from crypto_desk.terminal import allocation

    providers = _VolatileProviders()
    watch = [
        {"symbol": "BTC/USDT", "asset_class": "crypto", "name": "Bitcoin"},
        {"symbol": "ETH/USDT", "asset_class": "crypto", "name": "Ethereum"},
    ]
    plan = allocation.build_allocation_plan(providers, watch)
    ok = [r for r in plan["rows"] if r["ok"]]
    assert len(ok) == 2
    btc = next(r for r in ok if r["symbol"] == "BTC/USDT")
    eth = next(r for r in ok if r["symbol"] == "ETH/USDT")
    assert btc["annualized_volatility"] < eth["annualized_volatility"]
    assert btc["weight"] == pytest.approx(0.25, abs=1e-6)
    assert eth["weight"] == pytest.approx(0.25, abs=1e-6)
    assert plan["allocated_weight"] == pytest.approx(0.5)
    assert plan["cash_weight"] == pytest.approx(0.5)
    assert "cash" in " ".join(plan["reasons"]).lower()

    plan2 = allocation.build_allocation_plan(providers, watch + [
        {"symbol": "SOL/USDT", "asset_class": "crypto", "name": "Solana"},
    ])
    ok2 = [r for r in plan2["rows"] if r["ok"]]
    assert len(ok2) == 3
    assert all(r["weight"] <= 0.25 + 1e-9 for r in ok2)
    assert sum(r["weight"] for r in ok2) <= 1.0 + 1e-9
    assert sum(r["risk_contribution"] for r in ok2) == pytest.approx(1.0, abs=1e-4)


def test_research_lab_rl_and_model_zoo_deterministic():
    from crypto_desk.terminal import research_lab

    providers = _VolatileProviders()
    result = research_lab.run_research_lab(providers, "BTC/USDT", "crypto", "1h")
    assert result["symbol"] == "BTC/USDT" and result["rows_used"] >= research_lab.MIN_ROWS
    assert result["train_rows"] + result["test_rows"] == result["rows_used"]
    names = [m["name"] for m in result["models"]]
    assert names == ["constant_baseline", "logistic_regression", "mlp_1hidden", "boosted_stumps"]
    rl = result["rl"]
    assert rl["holdout_bars"] == result["test_rows"]
    assert rl["actions"] == ["flat", "long"] and len(rl["q_table"]) == 16
    assert "no look-ahead" in result["note"].lower()
    benchmark = result["models"][0]["buy_hold_return"]
    for m in result["models"]:
        assert 0.0 <= m["max_drawdown"] <= 1.0 + 1e-9
        assert m["buy_hold_return"] == pytest.approx(benchmark)
    assert rl["buy_hold_return"] == pytest.approx(benchmark, abs=1e-5)

    again = research_lab.run_research_lab(providers, "BTC/USDT", "crypto", "1h")
    assert again["rl"]["strategy_return"] == rl["strategy_return"]
    assert again["rl"]["trades"] == rl["trades"]
    assert again["models"] == result["models"]
    stock = research_lab.run_research_lab(providers, "AAPL", "stock", "1d")
    assert stock["symbol"] == "AAPL" and len(stock["models"]) == 4
    stock_4h = research_lab.run_research_lab(providers, "AAPL", "stock", "4h")
    assert stock_4h["timeframe"] == "1d"
    with pytest.raises(ValueError):
        research_lab.run_research_lab(providers, "BTC/USDT", "crypto", "2h")
    with pytest.raises(ValueError, match="invalid US ticker"):
        research_lab.run_research_lab(providers, "BTC/USDT", "stock", "1d")
    with pytest.raises(ValueError, match="unsupported crypto symbol"):
        research_lab.run_research_lab(providers, "NOPE/USDT", "crypto", "1h")


class _StubSecProviders(PublicProviders):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, str | None]] = []

    def _fetch_json(self, url, *, headers=None, timeout=None):
        self.calls.append((url, (headers or {}).get("User-Agent")))
        if "okx.com/api/v5/market/tickers" in url:
            return {"code": "0", "data": [
                {"instId": "BTC-USDT", "last": "100", "open24h": "99", "bidPx": "99.9", "askPx": "100.1",
                 "vol24h": "10", "volCcy24h": "100000", "high24h": "101", "low24h": "98", "ts": "1700000000000"},
            ]}
        if "api.exchange.coinbase.com/products/" in url:
            return {"bid": "99.5", "ask": "99.7", "price": "99.6", "volume": "1", "time": "2026-12-23T00:00:00Z"}
        if "company_tickers.json" in url:
            return {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."}}
        if "submissions/CIK0000320193.json" in url:
            return {
                "name": "Apple Inc.", "sic": "3571", "sicDescription": "Electronic Computers",
                "tickers": ["AAPL"], "exchanges": ["Nasdaq"], "fiscalYearEnd": "0930",
                "filings": {"recent": {
                    "form": ["144", "10-K", "10-Q"], "filingDate": ["2026-12-22", "2026-10-31", "2026-07-31"],
                    "reportDate": ["", "2026-09-27", "2026-06-28"],
                    "accessionNumber": ["0000320193-26-000200", "0000320193-26-000100", "0000320193-26-000050"],
                    "primaryDocument": ["form144.htm", "aapl-20260927.htm", "aapl-20260628.htm"],
                }},
            }
        if "companyfacts/CIK0000320193.json" in url:
            return {"facts": {"us-gaap": {
                "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                    {"end": "2026-09-27", "val": 100.0, "form": "10-Q", "fy": 2026, "fp": "Q4", "filed": "2026-10-31"},
                    {"end": "2026-06-28", "val": 90.0, "form": "10-Q", "fy": 2026, "fp": "Q3", "filed": "2026-07-31"},
                ]}},
                "Revenues": {"units": {"USD": [
                    {"end": "2026-09-27", "val": 999.0, "form": "10-Q", "fy": 2026, "fp": "Q4", "filed": "2026-10-31"},
                ]}},
            }}}
        raise AssertionError(f"unexpected URL {url}")


def test_providers_venues_and_sec_company_insight_parse():
    providers = _StubSecProviders()
    venues = providers.venues()
    btc = next(r for r in venues["rows"] if r["symbol"] == "BTC/USDT")
    assert btc["okx"]["bid"] == pytest.approx(99.9) and btc["coinbase"]["ask"] == pytest.approx(99.7)
    assert btc["cross_gap_bps"] == pytest.approx((100.0 - 99.6) / 99.6 * 10_000.0, abs=0.02)
    assert btc["cheaper_to_buy"] == "coinbase" and btc["better_to_sell"] == "okx"
    assert btc["okx"]["spread_bps"] == pytest.approx(20.0, abs=0.05)
    ids = {p["id"] for p in providers.status()["providers"]}
    assert {"okx", "coinbase", "sec_edgar"} <= ids

    insight = providers.company_insight("AAPL")
    assert insight["available"] is True and insight["cik"] == "0000320193"
    assert insight["name"] == "Apple Inc." and insight["sic_description"] == "Electronic Computers"
    assert insight["filings"][0]["form"] == "10-K"
    assert insight["filings"][0]["url"] == "https://www.sec.gov/Archives/edgar/data/320193/000032019326000100/aapl-20260927.htm"
    revenue = insight["fundamentals"][0]
    assert revenue["label"] == "Revenue" and revenue["unit"] == "USD"
    assert revenue["values"][0]["val"] == pytest.approx(100.0) and revenue["values"][1]["val"] == pytest.approx(90.0)
    assert [f["label"] for f in insight["fundamentals"]] == ["Revenue"]
    missing = providers.company_insight("ZZZZ")
    assert missing["available"] is False and "no SEC EDGAR" in missing["reason"]
    sec_calls = [user_agent for url, user_agent in providers.calls if "sec.gov" in url and user_agent]
    assert sec_calls and all("TraderPro" in ua for ua in sec_calls)


def test_partial_sell_cancels_unbacked_resting_sell_limit(settings, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)
    assert ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "market", "quantity": 1,
    })["status"] == "filled"
    rest = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "sell", "order_type": "limit", "quantity": 1, "limit_price": 110.0,
    })
    assert rest["status"] == "open"
    providers.stock_px = 90.0
    sold = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "sell", "order_type": "market", "quantity": 0.5,
    })
    assert sold["status"] == "filled"
    book = ticket.ticket_portfolio(db, providers=providers)
    assert book["positions"][0]["quantity"] == pytest.approx(0.5)
    assert book["open_orders"] == 0
    cancelled = next(o for o in book["orders"] if o["order_id"] == rest["order"]["order_id"])
    assert cancelled["status"] == "cancelled" and "reduced" in (cancelled["meta"].get("cancel_reason") or "")
    assert any(e["event_type"] == "cancelled" and e["detail"].get("unbacked") for e in book["events"])
    providers.stock_px = 91.0
    backed = ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "stock", "symbol": "AAPL", "side": "sell", "order_type": "limit", "quantity": 0.5, "limit_price": 110.0,
    })
    assert backed["status"] == "open"
    providers.stock_px = 130.0
    sync = ticket.process_open_ticket_orders(settings, db, providers)
    assert len(sync["filled"]) == 1 and sync["filled"][0]["order_id"] == backed["order"]["order_id"]
    assert sync["still_open"] == 0
