"""Offline HTTP tests for the TraderPro Terminal API, auth gates, and static assets."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.web import create_server
from terminal_fakes import FakeProviders

TOKEN = "test-token-123"
AUTH = {"X-Desk-Token": TOKEN}


def _request(base: str, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, dict(response.headers), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read().decode("utf-8")


@pytest.fixture()
def terminal_server(tmp_path, db):
    settings = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-web", admin_token=TOKEN,
    )
    settings.ensure_dirs()
    server = create_server(
        settings, host="127.0.0.1", port=0, db=db, quiet=True,
        providers=FakeProviders(), admin_token=TOKEN,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, db
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_static_terminal_assets_and_auth_gate(terminal_server):
    base, _ = terminal_server
    code, headers, body = _request(base, "/")
    assert code == 200 and "TraderPro Terminal" in body
    assert "script-src 'self'" in headers.get("Content-Security-Policy", "")
    assert "/static/terminal-desk.js" in body

    for name in ("terminal-base.js", "terminal-charts.js", "terminal-market.js", "terminal-desk.js",
                 "terminal-automation.js", "terminal-portfolio.js", "terminal-risk.js",
                 "terminal-ops.js", "app.js", "app.css"):
        code, _, _ = _request(base, "/static/" + name)
        assert code == 200, name

    code, _, body = _request(base, "/api/terminal/summary")
    assert code == 200
    summary = json.loads(body)
    assert summary["write_access"]["allowed"] is False
    assert summary["write_access"]["token_required"] is True
    assert summary["live"]["armed"] is False
    assert summary["ticket"]["exists"] is True
    assert len(summary["automation"]["rules"]) >= 4

    code, _, body = _request(base, "/api/terminal/quotes?asset_class=all")
    assert code == 200 and len(json.loads(body)["quotes"]) >= 2

    code, _, body = _request(base, "/api/terminal/watchlist", "POST", {"symbol": "AAPL", "asset_class": "stock"})
    assert code == 403 and "admin token" in body.lower()

    code, _, body = _request(base, "/api/terminal/live/arm", "POST", {"phrase": "ARM LIVE TRADING"})
    assert code == 403  # token gate is checked before the arm gate


def test_writes_with_token_ticket_and_sniper_scan(terminal_server):
    base, db = terminal_server
    code, _, body = _request(base, "/api/terminal/watchlist", "POST", {"symbol": "AAPL", "asset_class": "stock"}, AUTH)
    assert code == 200 and any(w["symbol"] == "AAPL" for w in json.loads(body)["watchlist"])
    code, _, body = _request(base, "/api/terminal/watchlist", "POST", {"symbol": "SPCX", "asset_class": "stock"}, AUTH)
    assert code == 200 and any(w["symbol"] == "SPCX" for w in json.loads(body)["watchlist"])
    code, _, body = _request(base, "/api/terminal/quotes?asset_class=all")
    assert code == 200
    quotes = {q["symbol"]: q for q in json.loads(body)["quotes"]}
    assert "SPCX" in quotes and quotes["SPCX"]["watched"] is True
    assert quotes["SPCX"]["price"] == 100.0 and quotes["SPCX"]["asset_class"] == "stock"
    code, _, body = _request(base, "/api/terminal/quotes?asset_class=crypto")
    assert code == 200 and all(q["asset_class"] == "crypto" for q in json.loads(body)["quotes"])
    code, _, body = _request(base, "/api/terminal/watchlist?symbol=AAPL&asset_class=stock", "DELETE", None, AUTH)
    code, _, body = _request(base, "/api/terminal/watchlist?symbol=SPCX&asset_class=stock", "DELETE", None, AUTH)
    assert code == 200 and json.loads(body)["removed"] is True

    payload = {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.25}
    code, _, body = _request(base, "/api/terminal/ticket/preview", "POST", payload)
    assert code == 200
    preview = json.loads(body)
    assert preview["ok"] is True and preview["status"] == "would_fill"

    code, _, _ = _request(base, "/api/terminal/ticket/order", "POST", payload)
    assert code == 403
    code, _, body = _request(base, "/api/terminal/ticket/order", "POST", payload, AUTH)
    assert code == 200 and json.loads(body)["status"] == "filled"

    code, _, body = _request(base, "/api/terminal/portfolio")
    portfolio = json.loads(body)
    assert any(p["symbol"] == "BTC/USDT" for p in portfolio["ticket"]["positions"])
    assert portfolio["ticket"]["cashflow"]["fees_paid"] > 0

    code, _, body = _request(base, "/api/terminal/correlation")
    assert code == 200
    corr = json.loads(body)
    assert corr["timeframe"] == "1d" and corr["max_symbols"] == 6
    assert len(corr["symbols"]) == 6 and len(corr["matrix"]) == 6
    assert "not advice" in corr["notes"] and corr["as_of"]

    code, _, body = _request(base, "/api/terminal/sniper/scan", "POST", {
        "asset_class": "crypto", "filters": {"min_score": 0, "allow_short": False},
    }, AUTH)
    assert code == 200
    scan = json.loads(body)
    assert scan["status"] == "ok" and scan["n_scanned"] == 8 and scan["n_candidates"] >= 1
    code, _, body = _request(base, "/api/terminal/sniper")
    assert json.loads(body)["scan"]["scan_id"] == scan["scan_id"]

    # SQL NULL doubles come back from pandas as NaN; the API must still emit valid JSON.
    db.execute(
        "UPDATE sniper_candidates SET spread_bps = NULL, quote_volume = NULL WHERE scan_id = ?",
        [scan["scan_id"]],
    )
    code, _, body = _request(base, "/api/terminal/sniper")
    assert code == 200 and "NaN" not in body and "Infinity" not in body
    parsed = json.loads(body)
    rows = parsed["scan"]["candidates"] + parsed["scan"]["rejected"]
    assert rows and all(c["spread_bps"] is None for c in rows)

    code, _, body = _request(base, "/api/terminal/automation")
    automation_data = json.loads(body)
    assert len(automation_data["rules"]) >= 4
    rule = automation_data["rules"][0]
    code, _, _ = _request(base, "/api/terminal/automation/rules/" + rule["rule_id"], "PATCH", {"enabled": False})
    assert code == 403
    code, _, body = _request(base, "/api/terminal/automation/rules/" + rule["rule_id"], "PATCH", {"enabled": False}, AUTH)
    assert code == 200 and json.loads(body)["rule"]["enabled"] is False

    code, _, body = _request(base, "/api/terminal/automation/rules", "POST", {
        "name": "Unit scan", "kind": "sniper_scan", "asset_class": "crypto", "symbols": ["BTC/USDT"],
        "timeframe": "1h", "interval_seconds": 60, "enabled": False,
        "conditions": {"min_score": 0, "notify_min_grade": "A"}, "actions": ["store"],
    }, AUTH)
    assert code == 200
    created = json.loads(body)["rule"]
    assert created["name"] == "Unit scan"
    code, _, body = _request(base, "/api/terminal/automation/rules/" + created["rule_id"] + "/run", "POST", {}, AUTH)
    assert code == 200
    run = json.loads(body)["result"]
    assert run["status"] == "ok" and "Scanned" in run["summary"]
    code, _, _ = _request(base, "/api/terminal/automation/rules/" + created["rule_id"], "DELETE", None, AUTH)
    assert code == 200


def test_options_expiry_picker_api(terminal_server):
    base, _ = terminal_server
    code, _, body = _request(base, "/api/terminal/options?underlying=BTC-USD")
    assert code == 200
    nearest = json.loads(body)
    assert nearest["error"] is None and len(nearest["expirations"]) == 2
    assert nearest["expiration"] == nearest["expirations"][0]

    later_ts = nearest["expirations"][1]
    later_date = time.strftime("%Y-%m-%d", time.gmtime(later_ts / 1000))
    code, _, body = _request(base, "/api/terminal/options?underlying=BTC-USD&expiration=" + later_date)
    assert code == 200
    later = json.loads(body)
    assert later["expiration"] == later_ts and later["dte"] > nearest["dte"]
    assert all(c["expiration"] == later_ts for c in later["contracts"])

    code, _, body = _request(base, "/api/terminal/options?underlying=AAPL&expiration=" + later_date)
    assert code == 200
    stock = json.loads(body)
    assert stock["asset_class"] == "stock_option" and stock["expiration"] == later_ts

    code, _, body = _request(base, "/api/terminal/options?underlying=BTC-USD&expiration=12-25-2026")
    assert code == 400 and "YYYY-MM-DD" in body


def test_symbol_search_arbitrary_quote_and_options(terminal_server):
    base, _ = terminal_server
    code, _, body = _request(base, "/api/terminal/search?q=AMD")
    assert code == 200
    results = json.loads(body)["results"]
    assert results[0]["symbol"] == "AMD" and results[0]["asset_class"] == "stock"

    code, _, body = _request(base, "/api/terminal/search?q=Apple")
    assert code == 200 and any(r["symbol"] == "AAPL" for r in json.loads(body)["results"])

    occ = "AAPL270115C00200000"
    code, _, body = _request(base, "/api/terminal/search?q=" + occ)
    assert code == 200
    option = json.loads(body)["results"][0]
    assert option["asset_class"] == "option" and option["underlying"] == "AAPL"
    assert option["expiration"] == "2027-01-15" and option["strike"] == 200.0

    code, _, body = _request(base, "/api/terminal/search?q=ZZZZZ")
    assert code == 200 and json.loads(body)["results"][0]["symbol"] == "ZZZZZ"
    code, _, body = _request(base, "/api/terminal/search?q=amd")
    assert code == 200 and json.loads(body)["results"][0]["symbol"] == "AMD"
    code, _, body = _request(base, "/api/terminal/search?q=BTC-USD")
    assert code == 200
    crypto_hits = json.loads(body)["results"]
    assert crypto_hits and crypto_hits[0]["symbol"] == "BTC/USDT" and crypto_hits[0]["asset_class"] == "crypto"
    assert all(r["symbol"] != "BTC-USD" or r["asset_class"] != "stock" for r in crypto_hits)

    code, _, body = _request(base, "/api/terminal/search")
    assert code == 400

    code, _, body = _request(base, "/api/terminal/quote?symbol=AMD&asset_class=stock")
    assert code == 200
    quote = json.loads(body)["quote"]
    assert quote["symbol"] == "AMD" and quote["watched"] is False and quote["price"] == 100.0
    code, _, body = _request(base, "/api/terminal/quote?symbol=VTI&asset_class=etf")
    assert code == 200 and json.loads(body)["quote"]["asset_class"] == "etf"

    code, _, body = _request(base, "/api/terminal/quote?symbol=AMD")
    assert code == 200 and json.loads(body)["quote"]["symbol"] == "AMD"
    code, _, body = _request(base, "/api/terminal/quote?symbol=BTC/USDT&asset_class=crypto")
    assert code == 200 and json.loads(body)["quote"]["asset_class"] == "crypto"
    code, _, body = _request(base, "/api/terminal/quote?symbol=BTC-USD")
    assert code == 200 and json.loads(body)["quote"]["asset_class"] == "crypto"
    code, _, body = _request(base, "/api/terminal/quote?symbol=AMD&asset_class=option")
    assert code == 400

    code, _, body = _request(base, "/api/terminal/options?underlying=AMD")
    assert code == 200
    chain = json.loads(body)
    assert chain["asset_class"] == "stock_option" and chain["error"] is None
    code, _, body = _request(base, "/api/terminal/options?underlying=" + occ)
    assert code == 200
    parsed = json.loads(body)
    assert parsed["asset_class"] == "stock_option" and parsed["expiration"] is not None


def test_ticket_cancel_close_and_topline_updates(terminal_server):
    base, _ = terminal_server
    payload = {"asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.25}
    code, _, body = _request(base, "/api/terminal/ticket/order", "POST", payload, AUTH)
    assert code == 200 and json.loads(body)["status"] == "filled"

    code, _, body = _request(base, "/api/terminal/portfolio")
    portfolio = json.loads(body)
    book = portfolio["ticket"]
    assert book["positions"] and book["positions"][0]["market_value"] > 0
    assert book["positions_value"] > 0 and book["exposure"] > 0
    assert book["equity"] == pytest.approx(book["cash"] + book["positions_value"])
    assert book["cashflow"]["equity"] == pytest.approx(book["equity"])
    assert book["cashflow"]["unrealized_pnl"] == pytest.approx(book["unrealized_pnl"])

    code, _, body = _request(base, "/api/terminal/summary")
    summary_book = json.loads(body)["ticket"]
    assert summary_book["equity"] == pytest.approx(book["equity"])
    assert summary_book["exposure"] == pytest.approx(book["exposure"])
    assert summary_book["positions"][0]["market_value"] > 0

    rest = _request(base, "/api/terminal/ticket/order", "POST", {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 50.0,
    }, AUTH)
    assert rest[0] == 200 and json.loads(rest[2])["status"] == "open"
    order_id = json.loads(rest[2])["order"]["order_id"]

    code, _, _ = _request(base, "/api/terminal/ticket/cancel", "POST", {"order_id": order_id})
    assert code == 403
    code, _, body = _request(base, "/api/terminal/ticket/cancel", "POST", {"order_id": order_id}, AUTH)
    assert code == 200
    cancelled = json.loads(body)
    assert cancelled["cancelled"] is True and cancelled["ticket"]["open_orders"] == 0

    code, _, _ = _request(base, "/api/terminal/ticket/close", "POST", {"symbol": "BTC/USDT"})
    assert code == 403
    code, _, body = _request(base, "/api/terminal/ticket/close", "POST", {"symbol": "BTC/USDT"}, AUTH)
    assert code == 200
    closed = json.loads(body)
    assert closed["status"] == "filled"
    after = closed["ticket"]
    assert after["positions"] == [] and after["exposure"] == 0
    assert after["positions_value"] == 0 and after["open_positions"] == 0
    assert after["cash"] > book["cash"]
    assert after["equity"] == pytest.approx(after["cash"])
    assert after["cashflow"]["realized_pnl"] < 0

    code, _, body = _request(base, "/api/terminal/ticket/close", "POST", {"symbol": "BTC/USDT"}, AUTH)
    assert code == 400 and "no open ticket position" in body


def test_automation_rule_places_simulated_ticket_order_via_api(terminal_server):
    base, _ = terminal_server
    code, _, body = _request(base, "/api/terminal/automation/rules", "POST", {
        "name": "API paper exec", "kind": "sniper_scan", "asset_class": "crypto", "symbols": ["BTC/USDT"],
        "timeframe": "1h", "interval_seconds": 60, "enabled": False,
        "conditions": {
            "min_score": 0, "allow_short": False, "paper_min_grade": "C",
            "paper_max_orders_per_run": 1, "paper_max_order_notional": 100.0, "paper_max_orders_per_day": 1,
        },
        "actions": ["store", "paper_ticket"],
    }, AUTH)
    assert code == 200
    rule = json.loads(body)["rule"]
    assert rule["actions"] == ["store", "paper_ticket"]

    code, _, body = _request(base, "/api/terminal/automation/rules/" + rule["rule_id"] + "/run", "POST", {}, AUTH)
    assert code == 200
    run = json.loads(body)["result"]
    assert run["status"] == "ok", run
    assert len(run["details"]["ticket"]["orders"]) == 1

    code, _, body = _request(base, "/api/terminal/portfolio")
    orders = json.loads(body)["ticket"]["orders"]
    assert len(orders) == 1
    order = orders[0]
    assert order["mode"] == "paper" and order["broker"] == "sim-ticket"
    assert order["meta"]["origin"]["type"] == "automation"
    assert order["meta"]["origin"]["rule_id"] == rule["rule_id"]
    assert order["notional"] + order["fee"] <= 100.0 + 1e-6

    code, _, body = _request(base, "/api/terminal/automation/rules/" + rule["rule_id"] + "/run", "POST", {}, AUTH)
    assert code == 200
    assert json.loads(body)["result"]["details"]["ticket"]["orders"] == []


def test_live_api_locked_with_no_environment_gates(terminal_server, monkeypatch):
    base, _ = terminal_server
    for name in (
        "PUBLIC_API_SECRET", "PUBLIC_COM_API_SECRET", "PUBLIC_ACCOUNT_ID", "PUBLIC_API_BASE_URL",
        "DESK_LIVE_BROKER", "ALPACA_API_KEY", "ALPACA_API_SECRET", "ALPACA_ENV", "DESK_LIVE_TRADING",
    ):
        monkeypatch.delenv(name, raising=False)

    code, _, body = _request(base, "/api/terminal/live/arm", "POST", {"phrase": "ARM LIVE TRADING"}, AUTH)
    assert code == 403 and "PUBLIC_API_SECRET" in body
    code, _, body = _request(base, "/api/terminal/live/order", "POST", {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "quantity": 1, "limit_price": 100,
    }, AUTH)
    assert code == 403 and "PUBLIC_API_SECRET" in body
    code, _, body = _request(base, "/api/terminal/live/test", "POST", {}, AUTH)
    assert code == 403 and "not configured" in body
    code, _, body = _request(base, "/api/terminal/connections")
    assert code == 200
    conns = json.loads(body)
    assert conns["live"]["broker"] == "public"
    assert conns["live"]["submit_unlocked"] is False and conns["live"]["armed"] is False
    assert conns["live"]["verified_with_credentials"] is False
    assert conns["live"]["credential_test"] is None
    assert conns["live"]["real_money"] is False

    code, _, body = _request(base, "/api/terminal/live/overview")
    assert code == 200
    live_overview = json.loads(body)
    assert live_overview["account"] is None and live_overview["account_error"]
    assert live_overview["analysis"]["opportunities"] == []
    assert any(c["key"] == "account" and c["status"] == "blocked" for c in live_overview["analysis"]["checks"])
    assert any(c["key"] == "gate" and c["status"] == "blocked" for c in live_overview["analysis"]["checks"])
    assert "token-" not in body

    code, _, body = _request(base, "/api/terminal/options/underlyings")
    assert code == 200
    underlyings = json.loads(body)["underlyings"]
    assert len(underlyings) >= 13
    assert any(u["symbol"] == "AAPL" and u["asset_class"] == "stock_option" for u in underlyings)
    assert any(u["symbol"] == "IWM" and u["asset_class"] == "stock_option" for u in underlyings)
    assert len(conns["migrations"]) == 14
    assert conns["migrations"][-1]["repo"] == "innotelinc/cashflow"
    assert "Public.com" in conns["migrations"][-1]["migrated"]
    assert conns["execution_audits"] == []


def test_venues_company_allocation_lab_and_ticket_sync(terminal_server):
    base, _ = terminal_server
    code, _, body = _request(base, "/api/terminal/venues")
    assert code == 200
    venues = json.loads(body)
    assert venues["venues"] == ["okx", "coinbase"]
    assert venues["rows"] and venues["rows"][0]["okx"] and venues["rows"][0]["coinbase"]
    assert "not advice" in venues["note"]

    code, _, body = _request(base, "/api/terminal/company?symbol=AAPL")
    assert code == 200
    company = json.loads(body)
    assert company["available"] is True and company["filings"] and company["fundamentals"]
    code, _, body = _request(base, "/api/terminal/company?symbol=SPY")
    assert code == 200 and json.loads(body)["available"] is False
    code, _, body = _request(base, "/api/terminal/company?symbol=BTC/USDT")
    assert code == 400

    code, _, body = _request(base, "/api/terminal/allocation")
    assert code == 200
    alloc = json.loads(body)
    assert "rows" in alloc and "cash_weight" in alloc and "not advice" in alloc["notes"]
    assert alloc["max_weight"] == pytest.approx(0.25)

    code, _, body = _request(base, "/api/terminal/research/lab?symbol=BTC/USDT&asset_class=crypto&timeframe=1h")
    assert code == 200
    lab = json.loads(body)
    assert [m["name"] for m in lab["models"]] == ["constant_baseline", "logistic_regression", "mlp_1hidden", "boosted_stumps"]
    assert lab["rl"]["holdout_bars"] == lab["test_rows"]
    code, _, body = _request(base, "/api/terminal/research/lab?symbol=BTC/USDT&asset_class=crypto&timeframe=2h")
    assert code == 400
    code, _, body = _request(base, "/api/terminal/research/lab?symbol=AAPL&asset_class=stock&timeframe=4h")
    assert code == 200 and json.loads(body)["timeframe"] == "1d"
    code, _, body = _request(base, "/api/terminal/research/lab?symbol=BTC/USDT&asset_class=stock&timeframe=1d")
    assert code == 400 and "invalid US ticker" in body

    code, _, body = _request(base, "/api/terminal/research")
    assert code == 200
    research = json.loads(body)
    assert {"total", "positive", "neutral", "negative", "sources"} <= set(research["pulse"].keys())

    code, _, body = _request(base, "/api/terminal/ticket/order", "POST", {
        "asset_class": "stock", "symbol": "AAPL", "side": "buy", "order_type": "limit", "quantity": 1, "limit_price": 50.0,
    }, AUTH)
    assert code == 200 and json.loads(body)["status"] == "open"
    code, _, _ = _request(base, "/api/terminal/ticket/sync", "POST", {})
    assert code == 403
    code, _, body = _request(base, "/api/terminal/ticket/sync", "POST", {}, AUTH)
    assert code == 200
    sync = json.loads(body)
    assert sync["checked"] == 1 and sync["filled"] == [] and sync["still_open"] == 1
    assert "checked 1 open order" in sync["message"]
    code, _, body = _request(base, "/api/terminal/portfolio")
    book = json.loads(body)["ticket"]
    assert book["open_orders"] == 1
    assert any(e["event_type"] == "submitted" for e in book["events"])
    assert book["protections"]["enabled"] is True
