"""Explicitly gated Alpaca order gateway for real stock/ETF/option/crypto limit orders.

Safety gates (all required before any order can leave the server):
1. Server env has ALPACA_API_KEY and ALPACA_API_SECRET. Keys are read from env only.
2. Server env has DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS.
3. ALPACA_ENV is "live" for real-money orders or "paper" for Alpaca's paper endpoint.
4. The operator arms the live session in the terminal with the exact phrase.
Orders are limit-only, audited in DuckDB, and never created by automation rules.

This adapter was tested with mocked HTTP only. It is not verified against a funded account.
"""

from __future__ import annotations

import json
import math
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms
from .universe import CRYPTO_SYMBOL_RE, OPTION_OCC_RE, STOCK_SYMBOL_RE

LIVE_GATE_ENV = "DESK_LIVE_TRADING"
LIVE_GATE_VALUE = "I_UNDERSTAND_REAL_ORDERS"
LIVE_ARM_PHRASE = "ARM LIVE TRADING"
ARM_TTL_SECONDS = 900
ALPACA_BASES = {"paper": "https://paper-api.alpaca.markets", "live": "https://api.alpaca.markets"}
AUDIT_COLUMNS = [
    "audit_id", "ts", "mode", "broker", "symbol", "asset_class", "side", "order_type", "quantity",
    "limit_price", "status", "broker_order_id", "request_json", "response_json", "error",
]
LIVE_MAX_NOTIONAL_ENV = "DESK_LIVE_MAX_NOTIONAL"
LIVE_MAX_NOTIONAL_DEFAULT = 5000.0


class LiveTradingLocked(RuntimeError):
    """Raised when a live route is not explicitly configured and armed."""


class LiveOrderError(RuntimeError):
    """Raised when the broker rejects or cannot receive an order. Never includes API keys."""


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def live_max_order_notional(env: Any = None) -> float:
    """Server-side ceiling for one live order in USD (options use a 100x multiplier)."""
    source = os.environ if env is None else env
    raw = source.get(LIVE_MAX_NOTIONAL_ENV)
    try:
        value = float(raw) if raw not in (None, "") else LIVE_MAX_NOTIONAL_DEFAULT
    except (TypeError, ValueError):
        value = LIVE_MAX_NOTIONAL_DEFAULT
    if not math.isfinite(value) or value <= 0:
        value = LIVE_MAX_NOTIONAL_DEFAULT
    return min(max(value, 10.0), 10_000_000.0)


def live_readiness(env: Any = None) -> dict[str, Any]:
    """Report configuration state without exposing any credential values."""
    source = os.environ if env is None else env
    key = str(source.get("ALPACA_API_KEY") or "").strip()
    secret = str(source.get("ALPACA_API_SECRET") or "").strip()
    environment = str(source.get("ALPACA_ENV") or "paper").strip().lower()
    gate_ok = str(source.get(LIVE_GATE_ENV) or "").strip() == LIVE_GATE_VALUE
    configured = bool(key and secret)
    valid_env = environment in {"paper", "live"}
    reasons: list[str] = []
    if not configured:
        reasons.append("Set ALPACA_API_KEY and ALPACA_API_SECRET on the server. Keys are read from env only.")
    if not gate_ok:
        reasons.append(f"Set {LIVE_GATE_ENV}={LIVE_GATE_VALUE} on the server to unlock order submission.")
    if not valid_env:
        reasons.append("ALPACA_ENV must be 'paper' or 'live'.")
    submit_unlocked = configured and gate_ok and valid_env
    max_notional = live_max_order_notional(source)
    real_money = submit_unlocked and environment == "live"
    if submit_unlocked and environment == "paper":
        mode_label = "Alpaca paper (external simulation)"
    elif real_money:
        mode_label = "Alpaca live (real money)"
    else:
        mode_label = "Locked"
    return {
        "broker": "alpaca",
        "configured": configured,
        "environment": environment,
        "valid_environment": valid_env,
        "gate_ok": gate_ok,
        "submit_unlocked": submit_unlocked,
        "real_money": real_money,
        "live_ready": real_money,
        "armed": False,
        "arm_ttl_seconds": ARM_TTL_SECONDS,
        "arm_phrase": LIVE_ARM_PHRASE,
        "mode_label": mode_label,
        "reasons": reasons,
        "max_order_notional": max_notional,
        "env_vars": [
            "ALPACA_API_KEY", "ALPACA_API_SECRET", "ALPACA_ENV=live|paper",
            f"{LIVE_GATE_ENV}={LIVE_GATE_VALUE}",
            f"{LIVE_MAX_NOTIONAL_ENV} (optional, default {LIVE_MAX_NOTIONAL_DEFAULT:,.0f})",
        ],
        "order_policy": (
            f"Limit orders only, max {max_notional:,.0f} USD notional per order (options use 100x; "
            "change DESK_LIVE_MAX_NOTIONAL on the server only if intended). The browser session must "
            "be armed before an order. Every armed attempt is audited. Automation rules cannot send live orders."
        ),
        "verified_with_credentials": False,
    }


class LiveArmState:
    """In-memory live session arming. Disarmed on restart and after the TTL."""

    def __init__(self, *, ttl_seconds: int = ARM_TTL_SECONDS, now_fn: Callable[[], int] = utc_now_ms) -> None:
        self.ttl_seconds = int(ttl_seconds)
        self._now = now_fn
        self._armed_until = 0
        self._lock = threading.RLock()

    def arm(self, phrase: str, readiness: dict[str, Any]) -> dict[str, Any]:
        if not readiness.get("submit_unlocked"):
            raise LiveTradingLocked("; ".join(readiness.get("reasons") or ["live gateway is locked"]))
        if str(phrase or "").strip() != LIVE_ARM_PHRASE:
            raise ValueError(f'Confirmation phrase mismatch. Type "{LIVE_ARM_PHRASE}" exactly.')
        with self._lock:
            self._armed_until = int(self._now()) + self.ttl_seconds * 1000
            return self.state()

    def disarm(self) -> dict[str, Any]:
        with self._lock:
            self._armed_until = 0
            return self.state()

    def is_armed(self) -> bool:
        with self._lock:
            return int(self._now()) < self._armed_until

    def state(self) -> dict[str, Any]:
        with self._lock:
            now = int(self._now())
            armed = now < self._armed_until
            return {
                "armed": armed,
                "armed_until": self._armed_until if armed else None,
                "ttl_seconds": self.ttl_seconds,
                "arm_phrase": LIVE_ARM_PHRASE,
                "remaining_seconds": max(0, int((self._armed_until - now) / 1000)) if armed else 0,
            }


class AlpacaGateway:
    """Minimal Alpaca Trading API v2 client. Injects transport for offline tests."""

    def __init__(
        self,
        *,
        env: Any = None,
        transport: Callable[[str, str, dict[str, Any] | None, dict[str, str]], dict[str, Any]] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._env = os.environ if env is None else env
        self._key = str(self._env.get("ALPACA_API_KEY") or "").strip()
        self._secret = str(self._env.get("ALPACA_API_SECRET") or "").strip()
        self.environment = str(self._env.get("ALPACA_ENV") or "paper").strip().lower()
        self._gate_ok = str(self._env.get(LIVE_GATE_ENV) or "").strip() == LIVE_GATE_VALUE
        self.timeout = float(timeout)
        self._transport = transport or self._http_json

    def readiness(self) -> dict[str, Any]:
        return live_readiness(self._env)

    def max_order_notional(self) -> float:
        return live_max_order_notional(self._env)

    def _headers(self) -> dict[str, str]:
        if not (self._key and self._secret):
            raise LiveTradingLocked(
                "Alpaca keys are not configured. Set ALPACA_API_KEY and ALPACA_API_SECRET on the server."
            )
        return {
            "APCA-API-KEY-ID": self._key,
            "APCA-API-SECRET-KEY": self._secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "TraderProTerminal/0.2",
        }

    def _http_json(
        self, method: str, url: str, payload: dict[str, Any] | None, headers: dict[str, str]
    ) -> dict[str, Any]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        host = urllib.parse.urlparse(url).netloc
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 - fixed Alpaca host
                raw = response.read(2_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            message = f"HTTP {int(exc.code)}"
            try:
                body = exc.read(100_000).decode("utf-8", errors="replace")
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and parsed.get("message"):
                        message = str(parsed["message"])[:200]
                except json.JSONDecodeError:
                    if body:
                        message = body[:200]
            except Exception:  # noqa: BLE001
                pass
            raise LiveOrderError(f"Alpaca rejected the request ({int(exc.code)}): {message}") from exc
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if exc.reason else "URLError"
            raise LiveOrderError(f"Alpaca network error ({reason}) calling {host}") from exc
        except Exception as exc:  # noqa: BLE001 - never echo headers or keys
            raise LiveOrderError(f"Alpaca request failed: {type(exc).__name__}") from exc
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LiveOrderError("Alpaca returned a non-JSON response") from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def _base(self) -> str:
        if self.environment not in ALPACA_BASES:
            raise LiveTradingLocked("ALPACA_ENV must be 'paper' or 'live'")
        return ALPACA_BASES[self.environment]

    def _assert_unlocked(self) -> None:
        if not (self._key and self._secret):
            raise LiveTradingLocked(
                "Alpaca keys are not configured. Set ALPACA_API_KEY and ALPACA_API_SECRET on the server."
            )
        if not self._gate_ok:
            raise LiveTradingLocked(
                f"Live order routing is locked. Set {LIVE_GATE_ENV}={LIVE_GATE_VALUE} on the server to unlock."
            )
        if self.environment not in ALPACA_BASES:
            raise LiveTradingLocked("ALPACA_ENV must be 'paper' or 'live'")

    @staticmethod
    def _normalize_symbol(symbol: str, asset_class: str) -> tuple[str, str, str]:
        raw_cls = str(asset_class or "").strip().lower()
        sym = str(symbol or "").strip().upper().replace(" ", "")
        if raw_cls in {"stock", "etf", "equity", "us_equity"}:
            if not STOCK_SYMBOL_RE.fullmatch(sym):
                raise ValueError(f"invalid US equity symbol: {symbol!r}")
            return sym, "us_equity", "day"
        if raw_cls in {"option", "us_option"}:
            if not OPTION_OCC_RE.fullmatch(sym):
                raise ValueError("option symbol must use the OCC format, for example AAPL270115C00005000")
            return sym, "us_option", "day"
        if raw_cls == "crypto":
            crypto = sym.replace("_", "/").replace("-", "/")
            if crypto.endswith("/USDT"):
                crypto = crypto[: -len("USDT")] + "USD"
            if not CRYPTO_SYMBOL_RE.fullmatch(crypto):
                raise ValueError(f"invalid crypto symbol: {symbol!r} (use BTC/USD style)")
            return crypto, "crypto", "gtc"
        raise ValueError("asset_class for live orders must be stock, etf, option, or crypto")

    def submit_limit_order(
        self,
        *,
        symbol: str,
        asset_class: str,
        side: str,
        quantity: float,
        limit_price: float,
        client_order_id: str | None = None,
    ) -> dict[str, Any]:
        self._assert_unlocked()
        side_norm = str(side or "").strip().lower()
        if side_norm not in {"buy", "sell"}:
            raise ValueError("side must be 'buy' or 'sell'")
        qty = _num(quantity)
        limit = _num(limit_price)
        if qty is None or qty <= 0:
            raise ValueError("quantity must be a positive number")
        if limit is None or limit <= 0:
            raise ValueError("limit_price must be a positive number for live orders")
        alpaca_symbol, alpaca_class, tif = self._normalize_symbol(symbol, asset_class)
        client_id = str(client_order_id or new_id("tp"))[:48]
        order_payload: dict[str, Any] = {
            "symbol": alpaca_symbol,
            "qty": f"{qty:.9f}".rstrip("0").rstrip("."),
            "side": side_norm,
            "type": "limit",
            "limit_price": f"{limit:.9f}".rstrip("0").rstrip("."),
            "time_in_force": tif,
            "client_order_id": client_id,
        }
        if alpaca_class != "us_equity":
            order_payload["asset_class"] = alpaca_class
        headers = self._headers()
        response = self._transport("POST", self._base() + "/v2/orders", order_payload, headers)
        if not isinstance(response, dict):
            raise LiveOrderError("Alpaca returned an unexpected order response")
        order = {
            "id": response.get("id"),
            "client_order_id": response.get("client_order_id") or client_id,
            "status": response.get("status"),
            "symbol": response.get("symbol") or alpaca_symbol,
            "asset_class": response.get("asset_class") or alpaca_class,
            "side": response.get("side") or side_norm,
            "type": response.get("type") or "limit",
            "qty": response.get("qty") or order_payload["qty"],
            "limit_price": response.get("limit_price") or order_payload["limit_price"],
            "filled_qty": response.get("filled_qty"),
            "filled_avg_price": response.get("filled_avg_price"),
            "submitted_at": response.get("submitted_at"),
            "time_in_force": response.get("time_in_force") or tif,
        }
        if not order["id"]:
            raise LiveOrderError("Alpaca response did not include an order id")
        return {
            "order": order,
            "environment": self.environment,
            "real_money": self.environment == "live",
            "request": {
                "symbol": alpaca_symbol, "asset_class": alpaca_class, "side": side_norm,
                "quantity": qty, "limit_price": limit, "order_type": "limit",
                "time_in_force": tif, "client_order_id": client_id,
            },
        }

    def test_connection(self) -> dict[str, Any]:
        """Read-only account check. Does not require the trading gate, only configured keys."""
        headers = self._headers()
        account = self._transport("GET", self._base() + "/v2/account", None, headers)
        if not isinstance(account, dict):
            raise LiveOrderError("Alpaca returned an unexpected account response")
        return {
            "ok": True,
            "broker": "alpaca",
            "environment": self.environment,
            "real_money": self.environment == "live",
            "status": account.get("status"),
            "currency": account.get("currency"),
            "buying_power": account.get("buying_power"),
            "cash": account.get("cash"),
            "trading_blocked": account.get("trading_blocked"),
            "account_blocked": account.get("account_blocked"),
            "options_trading_level": account.get("options_trading_level"),
            "crypto_status": account.get("crypto_status"),
        }


def submit_live_order(
    db: Database,
    arm_state: LiveArmState,
    gateway: AlpacaGateway,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate gates, arm state, symbol, and the server-side notional cap; submit; audit."""
    readiness = gateway.readiness()
    if not readiness.get("submit_unlocked"):
        raise LiveTradingLocked("; ".join(readiness.get("reasons") or ["live gateway is locked"]))
    if not arm_state.is_armed():
        raise LiveTradingLocked("Live order routing is not armed. Arm the session in Connections first.")

    request_body = payload if isinstance(payload, dict) else {}
    side = str(request_body.get("side") or "").strip().lower()
    cls = str(request_body.get("asset_class") or "").strip().lower()
    symbol = str(request_body.get("symbol") or "").strip()
    qty = _num(request_body.get("quantity"))
    limit = _num(request_body.get("limit_price"))
    client_order_id = new_id("tp")[:32]
    audit_id = new_id("exec")
    mode = "live" if gateway.environment == "live" else "alpaca_paper"
    audit_fields: dict[str, Any] = {
        "symbol": symbol[:60] or "?", "asset_class": cls[:20] or "unknown", "side": side[:12] or "unknown",
    }
    request_for_audit: dict[str, Any] = {
        "symbol": audit_fields["symbol"], "asset_class": audit_fields["asset_class"], "side": side,
        "quantity": qty, "limit_price": limit, "order_type": "limit",
        "client_order_id": client_order_id, "environment": gateway.environment,
    }

    def write_audit(status: str, broker_order_id: str | None, response: dict[str, Any] | None, error: str | None) -> None:
        db.insert_rows(
            "execution_audit", AUDIT_COLUMNS,
            [{
                "audit_id": audit_id, "ts": int(utc_now_ms()), "mode": mode, "broker": "alpaca",
                "symbol": audit_fields["symbol"], "asset_class": audit_fields["asset_class"],
                "side": audit_fields["side"], "order_type": "limit",
                "quantity": float(qty) if qty is not None else None,
                "limit_price": float(limit) if limit is not None else None,
                "status": status, "broker_order_id": broker_order_id,
                "request_json": json_dumps(request_for_audit),
                "response_json": json_dumps(response or {}), "error": error,
            }],
        )

    def reject(exc: Exception) -> None:
        try:
            write_audit("rejected", None, None, f"{type(exc).__name__}: {exc}"[:300])
        except Exception:  # noqa: BLE001 - preserve the original error
            pass

    try:
        if side not in {"buy", "sell"}:
            raise ValueError("side must be 'buy' or 'sell'")
        if not symbol:
            raise ValueError("symbol is required for live orders")
        if qty is None or qty <= 0:
            raise ValueError("quantity must be a positive number")
        if limit is None or limit <= 0:
            raise ValueError("limit_price is required for live orders; market orders are not allowed")
        alpaca_symbol, alpaca_class, _tif = gateway._normalize_symbol(symbol, cls)
        cap = gateway.max_order_notional()
        multiplier = 100.0 if alpaca_class == "us_option" else 1.0
        order_notional = qty * limit * multiplier
        if order_notional > cap + 1e-9:
            raise ValueError(
                f"order notional {order_notional:,.2f} exceeds the live max order limit {cap:,.2f}; "
                "change DESK_LIVE_MAX_NOTIONAL on the server only if intended"
            )
    except Exception as exc:
        # The gateway is unlocked and the session is armed, so validation rejections are audited too.
        reject(exc)
        raise

    audit_fields.update({"symbol": alpaca_symbol, "asset_class": alpaca_class, "side": side})
    request_for_audit.update({
        "symbol": alpaca_symbol, "asset_class": alpaca_class, "side": side,
        "quantity": qty, "limit_price": limit,
    })
    try:
        result = gateway.submit_limit_order(
            symbol=symbol, asset_class=cls, side=side, quantity=qty, limit_price=limit,
            client_order_id=client_order_id,
        )
    except Exception as exc:
        reject(exc)
        raise
    order = result.get("order") or {}
    write_audit("submitted", str(order.get("id") or ""), order, None)
    label = "Live limit order submitted to Alpaca." if result.get("real_money") else "External Alpaca paper limit order submitted."
    return {
        "audit_id": audit_id,
        "mode": mode,
        "broker": "alpaca",
        "environment": result.get("environment"),
        "real_money": bool(result.get("real_money")),
        "client_order_id": client_order_id,
        "order": order,
        "message": label,
    }


def recent_audits(db: Database, *, limit: int = 20) -> list[dict[str, Any]]:
    frame = db.query("SELECT * FROM execution_audit ORDER BY ts DESC, audit_id DESC LIMIT ?", [int(limit)])
    if frame.empty:
        return []
    out: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        item = dict(row)
        for key, src in (("request", "request_json"), ("response", "response_json")):
            raw = item.pop(src, None)
            try:
                item[key] = json.loads(raw) if raw else {}
            except (TypeError, ValueError, json.JSONDecodeError):
                item[key] = {}
        out.append(item)
    return out


__all__ = [
    "ALPACA_BASES",
    "ARM_TTL_SECONDS",
    "AlpacaGateway",
    "LIVE_ARM_PHRASE",
    "LIVE_GATE_ENV",
    "LIVE_GATE_VALUE",
    "LIVE_MAX_NOTIONAL_DEFAULT",
    "LIVE_MAX_NOTIONAL_ENV",
    "LiveArmState",
    "LiveOrderError",
    "LiveTradingLocked",
    "live_max_order_notional",
    "live_readiness",
    "recent_audits",
    "submit_live_order",
]
