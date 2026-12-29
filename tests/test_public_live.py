"""Offline tests for the Public.com live gateway, gates, confirmation, and audit trail."""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.terminal import live
from crypto_desk.web import create_server
from terminal_fakes import FakeProviders

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
SECRET = "public-test-secret-9f8e7d6c5b4a"
TOKEN_HTTP = "web-token-123"
AUTH = {"X-Desk-Token": TOKEN_HTTP}


class FakePublicTransport:
    """Record requests and emulate Public.com auth, accounts, portfolio, and orders."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, dict[str, str]]] = []
        self.auth_calls: list[dict] = []
        self.reject_first_order = False
        self._rejected = False

    def __call__(self, method: str, url: str, payload: dict | None, headers: dict[str, str]):
        self.calls.append((method, url, payload, headers))
        path = "/" + url.split("://", 1)[1].split("/", 1)[1]
        if path == live.PUBLIC_AUTH_PATH:
            assert method == "POST" and payload is not None
            self.auth_calls.append(payload)
            return {"accessToken": f"token-{len(self.auth_calls)}"}
        assert headers.get("Authorization", "").startswith("Bearer token-")
        if method == "POST" and path.endswith("/order") and self.reject_first_order and not self._rejected:
            self._rejected = True
            raise live.LiveOrderError("Public.com rejected the request (401): token expired")
        if path == live.PUBLIC_ACCOUNTS_PATH and method == "GET":
            return {
                "accounts": [
                    {"accountId": "acct-cash", "accountType": "HIGH_YIELD", "optionsLevel": "NONE"},
                    {
                        "accountId": "acct-broker",
                        "accountType": "BROKERAGE",
                        "optionsLevel": "LEVEL_2",
                        "brokerageAccountType": "CASH",
                        "tradePermissions": "BUY_AND_SELL",
                    },
                ]
            }
        if path == "/userapigateway/trading/acct-broker/portfolio/v2" and method == "GET":
            return {
                "accountId": "acct-broker",
                "accountType": "BROKERAGE",
                "buyingPower": {
                    "cashOnlyBuyingPower": "4000.00",
                    "buyingPower": "8000.00",
                    "optionsBuyingPower": "5000.00",
                },
                "equity": [
                    {"type": "CASH", "value": "2500.00"},
                    {"type": "EQUITY", "value": "7500.00"},
                ],
                "positions": [
                    {
                        "instrument": {"symbol": "AAPL", "name": "Apple Inc.", "type": "EQUITY"},
                        "quantity": "2",
                        "currentValue": "400.00",
                        "lastPrice": "200.00",
                        "percentOfPortfolio": "4.00",
                        "costBasis": {"totalCost": "380.00", "gainValue": "20.00"},
                    },
                ],
                "orders": [{"orderId": "open-1"}],
            }
        if method == "POST" and path == "/userapigateway/trading/acct-broker/order":
            assert payload is not None and UUID_RE.fullmatch(str(payload.get("orderId") or ""))
            return {"orderId": payload["orderId"]}
        raise AssertionError(f"unexpected Public.com request: {method} {url}")


def _env(**extra) -> dict[str, str]:
    out = {
        "PUBLIC_API_SECRET": SECRET,
        live.LIVE_GATE_ENV: live.LIVE_GATE_VALUE,
        "DESK_LIVE_MAX_NOTIONAL": "5000",
    }
    out.update(extra)
    return out


def test_public_readiness_broker_selection_and_no_secret_leak():
    locked = live.live_readiness({})
    assert locked["broker"] == "public" and locked["broker_label"] == "Public.com"
    assert locked["submit_unlocked"] is False and locked["real_money"] is False
    assert any("PUBLIC_API_SECRET" in r for r in locked["reasons"])
    assert "PUBLIC_COM_API_SECRET" not in repr(locked)

    no_gate = live.live_readiness({"PUBLIC_API_SECRET": SECRET})
    assert no_gate["configured"] is True and no_gate["gate_ok"] is False
    assert no_gate["submit_unlocked"] is False
    assert any(live.LIVE_GATE_ENV in r for r in no_gate["reasons"])

    ready = live.live_readiness(_env(PUBLIC_ACCOUNT_ID="acct-broker"))
    assert ready["broker"] == "public" and ready["submit_unlocked"] is True
    assert ready["real_money"] is True and ready["live_ready"] is True
    assert ready["environment"] == "live" and ready["mode_label"] == "Public.com live (real money)"
    assert ready["configured"] is True and ready["gate_ok"] is True
    assert "order_policy" in ready and "real money" in ready["order_policy"].lower()
    assert "PUBLIC_API_SECRET" in ready["env_vars"]
    assert SECRET not in repr(ready)

    bad_base = live.live_readiness(_env(PUBLIC_API_BASE_URL="http://example.com"))
    assert bad_base["submit_unlocked"] is False
    assert any("PUBLIC_API_BASE_URL" in r for r in bad_base["reasons"])

    # Alpaca remains available when its keys are set, or when selected explicitly.
    alpaca_env = {
        "ALPACA_API_KEY": "key", "ALPACA_API_SECRET": "secret", "ALPACA_ENV": "paper",
        live.LIVE_GATE_ENV: live.LIVE_GATE_VALUE,
    }
    assert live.selected_live_broker(alpaca_env) == "alpaca"
    assert live.live_readiness(alpaca_env)["broker"] == "alpaca"
    assert live.selected_live_broker({**alpaca_env, "PUBLIC_API_SECRET": SECRET}) == "public"
    assert live.selected_live_broker({**alpaca_env, "DESK_LIVE_BROKER": "public"}) == "public"
    assert live.selected_live_broker({**_env(), "DESK_LIVE_BROKER": "alpaca"}) == "alpaca"
    assert live.selected_live_broker({"PUBLIC_COM_API_SECRET": SECRET}) == "public"

    assert isinstance(live.gateway_from_env({}), live.PublicComGateway)
    assert isinstance(live.gateway_from_env(alpaca_env), live.AlpacaGateway)
    assert isinstance(live.gateway_from_env(_env()), live.PublicComGateway)


def test_public_gateway_auth_accounts_connection_and_order_payloads(db):
    transport = FakePublicTransport()
    env = _env(PUBLIC_ACCOUNT_ID="acct-broker")
    gateway = live.PublicComGateway(env=env, transport=transport)

    connected = gateway.test_connection()
    assert connected["ok"] is True and connected["broker"] == "public"
    assert connected["broker_label"] == "Public.com"
    assert connected["environment"] == "live" and connected["real_money"] is True
    assert connected["status"] == "active" and connected["currency"] == "USD"
    assert connected["buying_power"] == pytest.approx(5000.0)
    assert connected["cash"] == pytest.approx(2500.0)
    assert connected["equity"] == pytest.approx(10000.0)
    assert connected["options_trading_level"] == "LEVEL_2"
    assert connected["account_type"] == "BROKERAGE"
    assert connected["positions"] == [{
        "symbol": "AAPL", "name": "Apple Inc.", "type": "EQUITY", "asset_class": "stock",
        "quantity": 2.0, "current_value": 400.0, "last_price": 200.0,
        "percent_of_portfolio": 4.0, "cost_basis": 380.0, "unrealized_gain": 20.0,
    }]
    assert connected["open_orders"] == 1 and connected["positions_value"] == pytest.approx(400.0)
    assert "acct-broker" not in repr(connected)
    assert "token-1" not in repr(connected) and SECRET not in repr(connected)
    assert len(transport.auth_calls) == 1
    assert transport.auth_calls[0] == {"validityInMinutes": live.PUBLIC_TOKEN_VALIDITY_MINUTES, "secret": SECRET}

    # Token is cached and the account id is resolved without a second accounts call for orders.
    stock = gateway.submit_limit_order(
        symbol="aapl", asset_class="stock", side="buy", quantity=1.5, limit_price=150.25,
        client_order_id="not-a-uuid",
    )
    assert stock["environment"] == "live" and stock["real_money"] is True
    assert stock["order"]["symbol"] == "AAPL" and stock["order"]["side"] == "buy"
    assert stock["order"]["status"] == "new"
    order_calls = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")]
    assert len(order_calls) == 1
    method, url, payload, headers = order_calls[0]
    assert method == "POST" and "/userapigateway/trading/acct-broker/order" in url
    assert headers["Authorization"] == "Bearer token-1"
    assert UUID_RE.fullmatch(payload["orderId"])
    assert payload["instrument"] == {"symbol": "AAPL", "type": "EQUITY"}
    assert payload["orderSide"] == "BUY" and payload["orderType"] == "LIMIT"
    assert payload["expiration"] == {"timeInForce": "DAY"}
    assert payload["quantity"] == "1.5" and payload["limitPrice"] == "150.25"
    assert "openCloseIndicator" not in payload
    assert len(transport.auth_calls) == 1
    accounts_calls = [c for c in transport.calls if c[1].endswith(live.PUBLIC_ACCOUNTS_PATH)]
    assert len(accounts_calls) == 1

    option = gateway.submit_limit_order(
        symbol="aapl270115c00005000", asset_class="option", side="sell", quantity=1,
        limit_price=2.5, open_close="open",
    )
    opt_payload = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")][-1][2]
    assert opt_payload["instrument"] == {"symbol": "AAPL270115C00005000", "type": "OPTION"}
    assert opt_payload["orderSide"] == "SELL" and opt_payload["openCloseIndicator"] == "OPEN"
    assert option["order"]["open_close"] == "open"

    option_close = gateway.submit_limit_order(
        symbol="AAPL270115C00005000", asset_class="option", side="buy", quantity=1,
        limit_price=2.1, open_close="close",
    )
    close_payload = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")][-1][2]
    assert close_payload["openCloseIndicator"] == "CLOSE"
    assert option_close["order"]["open_close"] == "close"

    crypto = gateway.submit_limit_order(
        symbol="btc/usdt", asset_class="crypto", side="buy", quantity=0.01, limit_price=70000.0,
    )
    crypto_payload = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")][-1][2]
    assert crypto_payload["instrument"] == {"symbol": "BTC", "type": "CRYPTO"}
    assert crypto_payload["quantity"] == "0.01" and crypto_payload["limitPrice"] == "70000"
    assert "openCloseIndicator" not in crypto_payload
    assert crypto["order"]["symbol"] == "BTC/USD"

    with pytest.raises(ValueError):
        gateway.submit_limit_order(symbol="AAPL", asset_class="stock", side="buy", quantity=1, limit_price=100, open_close="hold")
    with pytest.raises(ValueError):
        gateway.submit_limit_order(symbol="AAPL", asset_class="stock", side="hold", quantity=1, limit_price=100)
    locked_gateway = live.PublicComGateway(env={"PUBLIC_API_SECRET": SECRET}, transport=FakePublicTransport())
    with pytest.raises(live.LiveTradingLocked):
        locked_gateway.submit_limit_order(symbol="AAPL", asset_class="stock", side="buy", quantity=1, limit_price=100)


def test_public_account_auto_selection_and_401_token_retry(db):
    transport = FakePublicTransport()
    gateway = live.PublicComGateway(env=_env(), transport=transport)
    # No PUBLIC_ACCOUNT_ID: first account is HIGH_YIELD, so broker picks the BROKERAGE account.
    armed = live.LiveArmState()
    armed.arm(gateway.readiness(), confirm_real_money=True)
    transport.reject_first_order = True
    result = live.submit_live_order(db, armed, gateway, {
        "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1, "limit_price": 100,
        "confirm_real_money": True,
    })
    assert result["broker"] == "public" and result["mode"] == "live" and result["real_money"] is True
    assert result["message"] == "Live limit order submitted to Public.com."
    order_calls = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")]
    assert len(order_calls) == 2  # 401 retry once
    assert all("/acct-broker/order" in c[1] for c in order_calls)
    assert order_calls[0][3]["Authorization"] == "Bearer token-1"
    assert order_calls[1][3]["Authorization"] == "Bearer token-2"
    assert len(transport.auth_calls) == 2
    audits = live.recent_audits(db)
    assert audits[0]["status"] == "submitted" and audits[0]["broker"] == "public"
    assert audits[0]["broker_order_id"] == result["order"]["id"]
    assert UUID_RE.fullmatch(audits[0]["broker_order_id"])
    assert SECRET not in repr(audits) and "token-" not in repr(audits)


def test_public_live_arm_and_order_need_explicit_real_money_confirmation(db):
    transport = FakePublicTransport()
    gateway = live.PublicComGateway(env=_env(PUBLIC_ACCOUNT_ID="acct-broker"), transport=transport)
    state = live.LiveArmState()
    readiness = gateway.readiness()

    with pytest.raises(ValueError) as excinfo:
        state.arm(readiness)
    assert "real-money confirmation" in str(excinfo.value)
    # The checkbox confirmation is the only unlock action; no typed phrase is needed.
    state.arm(readiness, confirm_real_money=True)

    with pytest.raises(ValueError) as excinfo:
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1, "limit_price": 100,
        })
    assert "explicit confirmation" in str(excinfo.value)
    assert not [c for c in transport.calls if c[1].endswith("/order")]

    # Option notional uses the 100x multiplier and is capped server-side.
    with pytest.raises(ValueError) as excinfo:
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "sell", "quantity": 2,
            "limit_price": 30, "confirm_real_money": True,
        })
    assert "exceeds the live max order limit" in str(excinfo.value)

    option = live.submit_live_order(db, state, gateway, {
        "symbol": "aapl270115c00005000", "asset_class": "option", "side": "buy", "quantity": 1,
        "limit_price": 2.5, "open_close": "open", "confirm_real_money": True,
    })
    assert option["real_money"] is True and option["broker"] == "public"
    payload = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")][-1][2]
    assert payload["instrument"]["type"] == "OPTION" and payload["openCloseIndicator"] == "OPEN"
    audits = live.recent_audits(db, limit=10)
    assert len(audits) == 3
    assert sorted(a["status"] for a in audits) == ["rejected", "rejected", "submitted"]
    assert all(a["broker"] == "public" for a in audits)
    rejected_errors = [a["error"] or "" for a in audits if a["status"] == "rejected"]
    assert any("explicit confirmation" in e for e in rejected_errors)
    assert any("exceeds the live max order limit" in e for e in rejected_errors)
    assert all(SECRET not in json.dumps(a) for a in audits)

    # Direct gateway order submission still requires the env gate and keys.
    locked = live.PublicComGateway(env={"PUBLIC_API_SECRET": SECRET}, transport=FakePublicTransport())
    with pytest.raises(live.LiveTradingLocked):
        locked.submit_limit_order(symbol="AAPL", asset_class="stock", side="buy", quantity=1, limit_price=100)


class UnknownOutcomeTransport(FakePublicTransport):
    """Simulate a network timeout after the order request leaves the server."""

    def __init__(self) -> None:
        super().__init__()
        self.order_attempts = 0

    def __call__(self, method: str, url: str, payload: dict | None, headers: dict[str, str]):
        if method == "POST" and url.endswith("/order"):
            self.calls.append((method, url, payload, headers))
            self.order_attempts += 1
            raise live.LiveOrderOutcomeUnknown("Public.com response was not received (TimeoutError) calling api.public.com")
        return super().__call__(method, url, payload, headers)


def test_public_timeout_is_audited_unknown_and_warns_before_retry(db):
    transport = UnknownOutcomeTransport()
    gateway = live.PublicComGateway(env=_env(PUBLIC_ACCOUNT_ID="acct-broker"), transport=transport)
    state = live.LiveArmState()
    state.arm(gateway.readiness(), confirm_real_money=True)

    with pytest.raises(live.LiveOrderOutcomeUnknown) as excinfo:
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1, "limit_price": 100,
            "confirm_real_money": True,
        })
    message = str(excinfo.value)
    assert "outcome is unknown" in message and "Check Public.com before retrying" in message
    assert transport.order_attempts == 1  # no automatic retry
    audit = live.recent_audits(db)[0]
    assert audit["status"] == "unknown" and audit["broker"] == "public"
    assert "Check Public.com before retrying" in (audit["error"] or "")
    assert UUID_RE.fullmatch(audit["request"]["client_order_id"])
    assert audit["response"]["outcome"] == "unknown"
    assert SECRET not in json.dumps(audit) and "token-" not in json.dumps(audit)


def test_public_http_timeout_raises_outcome_unknown(monkeypatch):
    def fake_urlopen(*args, **kwargs):
        raise TimeoutError("timed out")

    monkeypatch.setattr(live.urllib.request, "urlopen", fake_urlopen)
    gateway = live.PublicComGateway(env=_env())
    with pytest.raises(live.LiveOrderOutcomeUnknown) as excinfo:
        gateway._http_json("POST", "https://api.public.com/userapigateway/trading/acct/order", {"orderId": "x"}, {})
    assert "response was not received" in str(excinfo.value)


def _request(base: str, path: str, method: str = "GET", body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_public_buy_order_precheck_uses_buying_power_buffer(db):
    transport = FakePublicTransport()
    gateway = live.PublicComGateway(env=_env(PUBLIC_ACCOUNT_ID="acct-broker"), transport=transport)
    gateway.account_snapshot = lambda: {"buying_power": 20.0, "cash": 20.0}  # type: ignore[method-assign]
    state = live.LiveArmState()
    state.arm(gateway.readiness(), confirm_real_money=True)

    # The old 0.000416 BTC order ($19.96) is blocked locally before it reaches Public.com.
    with pytest.raises(ValueError, match="usable buying power"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "BTC/USD", "asset_class": "crypto", "side": "buy", "quantity": 0.000416,
            "limit_price": 47984.8, "confirm_real_money": True,
        })
    assert not [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")]

    # The buffered 0.000408 BTC order ($19.58) passes the pre-check and reaches the broker.
    result = live.submit_live_order(db, state, gateway, {
        "symbol": "BTC/USD", "asset_class": "crypto", "side": "buy", "quantity": 0.000408,
        "limit_price": 47984.8, "confirm_real_money": True,
    })
    assert result["broker"] == "public" and result["real_money"] is True
    assert result["order"]["symbol"] == "BTC/USD"


def test_public_live_web_flow_arm_confirm_order_test_disarm(tmp_path, db):
    settings = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-web", admin_token=TOKEN_HTTP,
    )
    settings.ensure_dirs()
    transport = FakePublicTransport()
    gateway = live.PublicComGateway(env=_env(), transport=transport)
    server = create_server(
        settings, host="127.0.0.1", port=0, db=db, quiet=True,
        providers=FakeProviders(), admin_token=TOKEN_HTTP, gateway=gateway,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        code, body = _request(base, "/api/terminal/connections")
        assert code == 200
        conns = json.loads(body)
        assert conns["live"]["broker"] == "public" and conns["live"]["submit_unlocked"] is True
        assert conns["live"]["armed"] is False and conns["live"]["real_money"] is True
        assert conns["live"]["verified_with_credentials"] is False
        assert SECRET not in body

        # First Live view load reads the real account and records credential verification once.
        code, body = _request(base, "/api/terminal/live/overview?refresh=1")
        assert code == 200
        first_live = json.loads(body)
        assert first_live["live"]["verified_with_credentials"] is True
        assert first_live["live"]["credential_test"]["ok"] is True
        assert first_live["live"]["credential_test"]["checked_at"]
        assert first_live["account"]["buying_power"] == pytest.approx(5000.0)
        assert first_live["account"]["positions"][0]["symbol"] == "AAPL"
        assert any(c["key"] == "credentials" and c["status"] == "ok" for c in first_live["analysis"]["checks"])
        assert SECRET not in body and "token-" not in body and "acct-broker" not in body

        code, body = _request(base, "/api/terminal/live/arm", "POST", {}, AUTH)
        assert code == 400 and "real-money confirmation" in body
        code, body = _request(base, "/api/terminal/live/arm", "POST", {
            "confirm_real_money": True,
        }, AUTH)
        assert code == 200
        armed = json.loads(body)["live"]
        assert armed["armed"] is True and armed["broker"] == "public" and armed["real_money"] is True

        order_body = {
            "asset_class": "stock", "symbol": "AAPL", "side": "buy", "quantity": 1, "limit_price": 100,
        }
        code, body = _request(base, "/api/terminal/live/order", "POST", order_body, AUTH)
        assert code == 400 and "explicit confirmation" in body
        code, body = _request(base, "/api/terminal/live/order", "POST", {**order_body, "confirm_real_money": True}, AUTH)
        assert code == 200
        placed = json.loads(body)
        assert placed["broker"] == "public" and placed["real_money"] is True and placed["mode"] == "live"
        assert UUID_RE.fullmatch(placed["order"]["id"])
        assert placed["message"] == "Live limit order submitted to Public.com."

        option_body = {
            "asset_class": "option", "symbol": "AAPL270115C00005000", "side": "sell", "open_close": "close",
            "quantity": 1, "limit_price": 2.5, "confirm_real_money": True,
        }
        code, body = _request(base, "/api/terminal/live/order", "POST", option_body, AUTH)
        assert code == 200
        option_payload = [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")][-1][2]
        assert option_payload["openCloseIndicator"] == "CLOSE"

        code, body = _request(base, "/api/terminal/live/test", "POST", {}, AUTH)
        assert code == 200
        tested = json.loads(body)
        assert tested["ok"] is True and tested["broker"] == "public" and tested["real_money"] is True
        assert tested["buying_power"] == pytest.approx(5000.0) and tested["cash"] == pytest.approx(2500.0)
        assert tested["verified_with_credentials"] is True and tested["checked_at"]
        assert tested["positions"][0]["symbol"] == "AAPL"
        assert SECRET not in body and "token-" not in body and "acct-broker" not in body

        code, body = _request(base, "/api/terminal/live/overview?refresh=1")
        assert code == 200
        overview = json.loads(body)
        assert overview["live"]["verified_with_credentials"] is True
        assert overview["live"]["credential_test"]["ok"] is True
        assert overview["account"]["buying_power"] == pytest.approx(5000.0)
        assert overview["analysis"]["basis"]["effective_order_ceiling"] == pytest.approx(4900.0)
        assert any(c["key"] == "credentials" and c["status"] == "ok" for c in overview["analysis"]["checks"])
        assert overview["audits"] and overview["audits"][0]["broker"] == "public"
        assert SECRET not in body and "token-" not in body and "acct-broker" not in body

        code, body = _request(base, "/api/terminal/connections")
        conns = json.loads(body)
        assert conns["live"]["armed"] is True
        assert conns["live"]["verified_with_credentials"] is True
        assert conns["live"]["credential_test"]["checked_at"]
        statuses = [a["status"] for a in conns["execution_audits"]]
        assert len(statuses) == 3 and statuses.count("submitted") == 2 and statuses.count("rejected") == 1
        assert all(a["broker"] == "public" for a in conns["execution_audits"])
        assert SECRET not in body and "token-" not in body

        code, body = _request(base, "/api/terminal/live/disarm", "POST", {}, AUTH)
        assert code == 200 and json.loads(body)["live"]["armed"] is False
        code, body = _request(base, "/api/terminal/live/order", "POST", {**order_body, "confirm_real_money": True}, AUTH)
        assert code == 403 and "not armed" in body.lower()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
