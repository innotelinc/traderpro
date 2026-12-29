"""Offline tests for the full US universe, broad scans, and live account analysis."""

from __future__ import annotations

from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.terminal import automation, live_analysis, providers as providers_mod, sniper
from crypto_desk.terminal.universe import STOCK_OPTION_UNDERLYINGS
from terminal_fakes import FakeProviders

NASDAQ_SAMPLE = """Nasdaq Traded|Symbol|Security Name|Listing Exchange|Market Category|ETF|Round Lot Size|Test Issue|Financial Status|CQS Symbol|NASDAQ Symbol|NextShares
Y|SPCX|Space Exploration Technologies Corp. Common Stock|N| |N|100|N||SPCX|SPCX|N
Y|AAPL|Apple Inc. Common Stock|N| |N|100|N||AAPL|AAPL|N
Y|QQQ|Invesco QQQ Trust|N| |Y|100|N||QQQ|QQQ|N
Y|BRKA|Berkshire Hathaway Inc. Warrant|N| |N|100|N||BRKA|BRKA|N
Y|TESTW|Test Issue Company|N| |N|100|Y||TESTW|TESTW|N
File Creation Time: 1223202610:00|||||||
"""
OTHER_SAMPLE = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
SPY|SPDR S&P 500 ETF|P|SPY|Y|100|N|SPY
AMD|Advanced Micro Devices, Inc. Common Stock|N|AMD|N|100|N|AMD
BRK B|Berkshire Hathaway Inc. Class B|N|BRK B|N|100|N|BRK-B
XYZU|XYZ Acquisition Corp. Units|N|XYZU|N|100|N|XYZU
File Creation Time: 1223202610:00|||||||
"""


def _settings(tmp_path):
    s = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-universe",
    )
    s.ensure_dirs()
    return s


def test_nasdaq_directory_parsers_filter_and_classify():
    nasdaq = providers_mod._parse_nasdaq_directory(NASDAQ_SAMPLE)
    by_symbol = {row["symbol"]: row for row in nasdaq}
    assert set(by_symbol) == {"SPCX", "AAPL", "QQQ"}
    assert by_symbol["SPCX"]["name"] == "Space Exploration Technologies Corp."
    assert by_symbol["SPCX"]["asset_class"] == "stock" and by_symbol["SPCX"]["exchange"] == "NASDAQ"
    assert by_symbol["QQQ"]["asset_class"] == "etf"
    assert "BRKA" not in by_symbol and "TESTW" not in by_symbol

    other = providers_mod._parse_otherlisted_directory(OTHER_SAMPLE)
    other_map = {row["symbol"]: row for row in other}
    assert set(other_map) == {"SPY", "AMD", "BRK-B"}
    assert other_map["SPY"]["asset_class"] == "etf" and other_map["SPY"]["exchange"] == "NYSE Arca"
    assert other_map["AMD"]["asset_class"] == "stock"
    assert other_map["BRK-B"]["asset_class"] == "stock"


def test_listed_directory_search_and_top_universe(monkeypatch):
    providers = providers_mod.PublicProviders()

    def fake_text(url: str, **kwargs):
        return NASDAQ_SAMPLE if "nasdaqtraded" in url else OTHER_SAMPLE

    monkeypatch.setattr(providers, "_fetch_text", fake_text)
    rows = providers.us_listed_symbols()
    assert {r["symbol"] for r in rows} >= {"SPCX", "AAPL", "QQQ", "SPY", "AMD"}

    # Yahoo search blocked still leaves the full directory search working.
    def blocked_json(url: str, **kwargs):
        raise providers_mod.PublicDataError("HTTP 503 from query1.finance.yahoo.com")

    monkeypatch.setattr(providers, "_fetch_json", blocked_json)
    results = providers.search_symbols("space exploration")
    assert results and results[0]["symbol"] == "SPCX" and results[0]["source"] == "nasdaq_directory"
    for phrase in ("space x", "spacex"):
        named = providers.search_symbols(phrase)
        assert named and named[0]["symbol"] == "SPCX", f"{phrase!r} did not return SPCX first: {named}"
    ticker = providers.search_symbols("SPCX")
    assert ticker[0]["symbol"] == "SPCX" and ticker[0]["asset_class"] == "stock"
    etf = providers.search_symbols("QQQ")
    assert etf[0]["symbol"] == "QQQ" and etf[0]["asset_class"] == "etf"
    dotted = providers.search_symbols("BRK.B")
    assert dotted and dotted[0]["symbol"] == "BRK-B" and dotted[0]["asset_class"] == "stock"
    class_share = providers.search_symbols("BRK B")
    assert class_share and class_share[0]["symbol"] == "BRK-B"
    assert all(item["symbol"] != "SPACEX" for item in providers.search_symbols("spacex"))

    monkeypatch.setattr(providers, "_screener_rows", lambda: [
        {"symbol": "AMD", "name": "Advanced Micro Devices", "asset_class": "stock", "exchange": "yahoo_screener"},
        {"symbol": "PLTR", "name": "Palantir", "asset_class": "stock", "exchange": "yahoo_screener"},
    ])
    universe = providers.top_stock_universe(limit=20)
    symbols = [i.symbol for i in universe]
    assert len(symbols) == 20 and len(set(symbols)) == 20
    assert "SPCX" in symbols and "AMD" in symbols and "PLTR" in symbols
    assert all(i.exchange != "nasdaq_directory" for i in universe)


def test_sniper_stock_scan_uses_broad_universe_and_watchlist(tmp_path, db):
    settings = _settings(tmp_path)
    db.upsert_rows(
        "watchlist", ["symbol", "asset_class", "name", "added_at"],
        [{"symbol": "SPCX", "asset_class": "stock", "name": "Space Exploration Technologies", "added_at": 1}],
    )
    providers = FakeProviders()
    result = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "stocks", "filters": {"min_score": 0, "allow_short": False},
    })
    assert result["status"] == "ok", result.get("errors")
    latest = sniper.latest_scan(db)
    universe = latest["universe"]
    assert "SPCX|stock" in universe and "AMD|stock" in universe
    # The broad default pads the fake top movers with the liquid fallback up to the 40-symbol limit.
    assert result["n_scanned"] == sniper.STOCK_SCAN_LIMIT == 40
    # Each stock symbol appears once even when it is both in the watchlist and the top universe.
    assert len(universe) == len(set(universe))

    explicit = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "stocks", "symbols": "SPCX", "filters": {"min_score": 0, "allow_short": False},
    })
    assert explicit["n_scanned"] == 1
    assert sniper.latest_scan(db)["universe"] == ["SPCX|stock"]


def test_options_scan_uses_dynamic_and_preset_underlyings(tmp_path, db):
    settings = _settings(tmp_path)
    providers = FakeProviders()
    result = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "options", "filters": {"min_score": 0, "allow_short": False},
    })
    assert result["status"] == "ok", result.get("errors")
    universe = sniper.latest_scan(db)["universe"]
    assert 14 <= result["n_scanned"] <= sniper.OPTION_SCAN_LIMIT and result["n_scanned"] == len(universe)
    assert "SPCX|stock_option" in universe and "AMD|stock_option" in universe
    assert "AAPL|stock_option" in universe and "IWM|stock_option" in universe
    assert "BTC-USD|crypto_option" in universe and len(universe) == len(set(universe))


def test_options_and_all_scans_accept_explicit_symbol_strings(tmp_path, db):
    settings = _settings(tmp_path)
    providers = FakeProviders()
    one = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "options", "symbols": "SPCX", "filters": {"min_score": 0, "allow_short": False},
    })
    assert one["status"] == "ok", one.get("errors")
    assert one["n_scanned"] == 1 and sniper.latest_scan(db)["universe"] == ["SPCX|stock_option"]

    two = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "options", "symbols": "SPCX, AAPL", "filters": {"min_score": 0, "allow_short": False},
    })
    assert two["status"] == "ok", two.get("errors")
    assert sorted(sniper.latest_scan(db)["universe"]) == ["AAPL|stock_option", "SPCX|stock_option"]

    crypto = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "options", "symbols": "BTC-USD", "filters": {"min_score": 0, "allow_short": False},
    })
    assert crypto["status"] == "ok", crypto.get("errors")
    assert sniper.latest_scan(db)["universe"] == ["BTC-USD|crypto_option"]

    mixed = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "all", "symbols": "SPCX", "filters": {"min_score": 0, "allow_short": False},
    })
    assert mixed["status"] == "ok", mixed.get("errors")
    universe = sniper.latest_scan(db)["universe"]
    assert sorted(universe) == ["SPCX|stock", "SPCX|stock_option"]

    bad = sniper.run_sniper_scan(settings, db, providers, {
        "asset_class": "options", "symbols": "SPCX,SPCX", "filters": {"min_score": 0, "allow_short": False},
    })
    assert bad["status"] == "ok", bad.get("errors")
    assert bad["n_scanned"] == 1


def test_automation_options_defaults_and_legacy_rule_upgrade(tmp_path, db):
    settings = _settings(tmp_path)
    providers = FakeProviders()
    rule = automation.create_rule(db, {
        "name": "Options default universe", "kind": "options_scan", "asset_class": "options",
        "symbols": [], "interval_seconds": 60, "enabled": False, "actions": ["store"],
    })
    run = automation.run_rule(settings, db, rule, providers=providers)
    assert run["status"] == "ok"
    assert len(automation.DEFAULT_OPTION_SYMBOLS) == 2 + len(STOCK_OPTION_UNDERLYINGS)
    # Empty symbols use the broad dynamic default: crypto + top US movers + presets (capped at 20).
    symbols = [item["underlying"] for item in run["details"]["items"]]
    assert len(symbols) == 15 and len(symbols) <= 20
    assert "SPCX" in symbols and "AMD" in symbols and "IWM" in symbols and "BTC-USD" in symbols
    assert f"Reviewed {len(symbols)} option chain(s)" in run["summary"]

    custom = automation.create_rule(db, {
        "name": "Options custom list", "kind": "options_scan", "asset_class": "options",
        "symbols": ["SPCX"], "interval_seconds": 60, "enabled": False, "actions": ["store"],
    })
    custom_run = automation.run_rule(settings, db, custom, providers=providers)
    assert custom_run["status"] == "ok" and [i["underlying"] for i in custom_run["details"]["items"]] == ["SPCX"]

    assert automation.ensure_default_rules(db) == 0
    legacy = automation.create_rule(db, {
        "name": "Options opportunity review", "kind": "options_scan", "asset_class": "options",
        "symbols": automation.OLD_DEFAULT_OPTION_SYMBOLS, "interval_seconds": 900, "enabled": False,
        "actions": ["store"],
    })
    assert automation.ensure_default_rules(db) == 1
    upgraded = automation.get_rule(db, legacy["rule_id"])
    assert upgraded["symbols"] == automation.DEFAULT_OPTION_SYMBOLS


def test_live_account_analysis_small_account_and_option_budget():
    account = {
        "equity": 20.0, "cash": 20.0, "buying_power": 20.0, "currency": "USD",
        "options_trading_level": "LEVEL_3", "status": "active", "account_type": "BROKERAGE",
    }
    readiness = {
        "submit_unlocked": True, "armed": False, "configured": True, "gate_ok": True,
        "real_money": True, "verified_with_credentials": True,
        "credential_test": {"checked_at": "2026-12-23T12:00:00Z", "ok": True},
    }
    scan = [
        {"symbol": "SPCX", "asset_class": "stock", "name": "SpaceX", "entry": 155.83, "score": 82.0, "grade": "A", "setup": "Breakout"},
        {"symbol": "F", "asset_class": "stock", "name": "Ford", "entry": 12.5, "score": 70.0, "grade": "B", "setup": "Pullback"},
        {"symbol": "AAPL270115C00005000", "asset_class": "stock_option", "name": "AAPL option"},
    ]
    quotes = [
        {"symbol": "SPCX", "asset_class": "stock", "name": "Space Exploration Technologies", "price": 155.83},
        {"symbol": "F", "asset_class": "stock", "name": "Ford", "price": 12.5},
        {"symbol": "BTC/USDT", "asset_class": "crypto", "name": "Bitcoin", "price": 100000.0},
    ]
    result = live_analysis.analyze_live_account(
        account, readiness=readiness, scan_candidates=scan, watchlist_quotes=quotes, max_notional=5000.0,
    )
    basis = result["basis"]
    assert basis["options_level_rank"] == 3
    assert basis["effective_order_ceiling"] == pytest.approx(19.6)
    assert basis["usable_buying_power"] == pytest.approx(19.6)
    assert basis["buying_power_buffer"] == pytest.approx(0.4)
    assert basis["max_option_premium_per_share"] == pytest.approx(0.196)
    checks = {c["key"]: c for c in result["checks"]}
    assert checks["credentials"]["status"] == "ok"
    assert checks["buying_power"]["status"] == "ok" and "$20.00" in checks["buying_power"]["detail"]
    assert checks["order_ceiling"]["status"] == "ok" and "buying power" in checks["order_ceiling"]["detail"]
    assert checks["options"]["status"] == "ok" and "LEVEL_3" in checks["options"]["detail"]
    assert checks["session"]["status"] == "warn"
    assert checks["automation"]["status"] == "ok"

    opps = {o["symbol"]: o for o in result["opportunities"]}
    assert "AAPL270115C00005000" not in opps
    spcx = opps["SPCX"]
    assert spcx["fits_whole_unit"] is False and spcx["whole_units"] == 0 and spcx["suggested_qty"] == 0
    assert spcx["source"] == "sniper" and spcx["whole_units"] == 0 and spcx["fits_whole_unit"] is False
    assert "NEEDS" not in spcx["reason"] and "x buying power" in spcx["reason"]
    assert "8.0x" in spcx["reason"]  # 155.83 / 19.60 usable = 8.0x
    ford = opps["F"]
    assert ford["fits_whole_unit"] is True and ford["whole_units"] == 1 and ford["estimated_cost"] == pytest.approx(12.5)
    btc = opps["BTC/USDT"]
    assert btc["fits_whole_unit"] is True and btc["fractional_units"] == pytest.approx(0.000196)
    assert btc["estimated_cost"] == pytest.approx(19.6)
    assert result["n_tracked"] == 3 and result["n_fitting"] == 2
    top = [o["symbol"] for o in result["opportunities"]]
    assert top.index("SPCX") == 2 and set(top[:2]) == {"F", "BTC/USDT"}
    notes = " ".join(result["notes"])
    assert "$20.00" in notes and "0.20" in notes and "2 of 3" in notes
    assert any("Automation rules cannot send live orders" in c["detail"] for c in result["checks"])

    # Locked or unavailable account states do not crash and mark blocked checks.
    empty = live_analysis.analyze_live_account(None, readiness={"submit_unlocked": False}, account_error="missing keys")
    assert empty["account"] is None and empty["opportunities"] == []
    keys = {c["key"]: c for c in empty["checks"]}
    assert keys["account"]["status"] == "blocked" and keys["gate"]["status"] == "blocked"
    assert "missing keys" in keys["account"]["detail"]

    armed = live_analysis.analyze_live_account(
        account, readiness={**readiness, "armed": True}, max_notional=5000.0,
    )
    assert {c["key"]: c for c in armed["checks"]}["session"]["status"] == "ok"


def test_buying_power_buffer_covers_public_initial_requirement():
    account = {"equity": 20.0, "cash": 20.0, "buying_power": 20.0}
    result = live_analysis.analyze_live_account(
        account, readiness={"submit_unlocked": True},
        watchlist_quotes=[{"symbol": "BTC/USDT", "asset_class": "crypto", "price": 47984.8}],
        max_notional=5000.0,
    )
    row = result["opportunities"][0]
    assert result["basis"]["usable_buying_power"] == pytest.approx(19.6)
    assert result["basis"]["buying_power_buffer"] == pytest.approx(0.4)
    # The rejected 0.000416 BTC order ($19.96) now sizes down to fit with the buffer.
    assert row["suggested_qty"] == pytest.approx(0.000408)
    assert row["estimated_cost"] == pytest.approx(19.58, abs=0.01)
    assert row["estimated_cost"] + 0.08 <= 20.0
