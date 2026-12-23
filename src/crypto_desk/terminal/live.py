"""Explicitly gated live order gateways for Public.com and Alpaca.

Safety gates (all required before any order can leave the server):
1. Server env has broker keys: PUBLIC_API_SECRET for Public.com, or ALPACA_API_KEY and
   ALPACA_API_SECRET for Alpaca. Keys are read from env only.
2. Server env has DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS.
3. Public.com is always a real-money brokerage. ALPACA_ENV is "live" for real-money orders
   or "paper" for Alpaca's paper endpoint.
4. The operator arms the session in the terminal with the exact phrase. Real-money sessions
   also need the explicit real-money confirmation checkbox on unlock and on every order.
Orders are limit-only, audited in DuckDB, and never created by automation rules.

Offline tests use mocked HTTP. A successful read-only connection test in the terminal is stored in
DuckDB and marks that broker as verified with credentials; it never stores keys or tokens.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable

from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms
from .universe import CRYPTO_SYMBOL_RE, OPTION_OCC_RE, STOCK_SYMBOL_RE

LIVE_GATE_ENV = "DESK_LIVE_TRADING"
LIVE_GATE_VALUE = "I_UNDERSTAND_REAL_ORDERS"
LIVE_ARM_PHRASE = "ARM LIVE TRADING"
ARM_TTL_SECONDS = 900
ALPACA_BASES = {"paper": "https://paper-api.alpaca.markets", "live": "https://api.alpaca.markets"}
PUBLIC_DEFAULT_BASE_URL = "https://api.public.com"
PUBLIC_AUTH_PATH = "/userapiauthservice/personal/access-tokens"
PUBLIC_ACCOUNTS_PATH = "/userapigateway/trading/account"
PUBLIC_TOKEN_VALIDITY_MINUTES = 10
PUBLIC_TOKEN_CACHE_SECONDS = 8 * 60
USER_AGENT = "TraderProTerminal/0.2"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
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


class LiveOrderOutcomeUnknown(LiveOrderError):
    """Raised when the broker may have received an order but no response was confirmed."""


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


def _public_base_valid(raw_base: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(raw_base)
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}


def _alpaca_readiness(source: Any) -> dict[str, Any]:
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
        "broker_label": "Alpaca",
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
            "DESK_LIVE_BROKER=public|alpaca (optional selector)",
        ],
        "order_policy": (
            f"Limit orders only, max {max_notional:,.0f} USD notional per order (options use 100x; "
            "change DESK_LIVE_MAX_NOTIONAL on the server only if intended). The browser session must "
            "be armed before an order. Every armed attempt is audited. Automation rules cannot send live orders."
        ),
        "verified_with_credentials": False,
    }


def _public_readiness(source: Any) -> dict[str, Any]:
    secret = str(source.get("PUBLIC_API_SECRET") or source.get("PUBLIC_COM_API_SECRET") or "").strip()
    raw_base = str(source.get("PUBLIC_API_BASE_URL") or PUBLIC_DEFAULT_BASE_URL).strip().rstrip("/")
    gate_ok = str(source.get(LIVE_GATE_ENV) or "").strip() == LIVE_GATE_VALUE
    configured = bool(secret)
    base_ok = _public_base_valid(raw_base)
    reasons: list[str] = []
    if not configured:
        reasons.append(
            "Set PUBLIC_API_SECRET on the server for Public.com. Keys are read from env only. "
            "PUBLIC_ACCOUNT_ID is optional."
        )
    if not gate_ok:
        reasons.append(f"Set {LIVE_GATE_ENV}={LIVE_GATE_VALUE} on the server to unlock order submission.")
    if not base_ok:
        reasons.append("PUBLIC_API_BASE_URL must be an https URL (http is allowed only for localhost tests).")
    submit_unlocked = configured and gate_ok and base_ok
    max_notional = live_max_order_notional(source)
    real_money = submit_unlocked
    mode_label = "Public.com live (real money)" if submit_unlocked else "Locked"
    return {
        "broker": "public",
        "broker_label": "Public.com",
        "configured": configured,
        "environment": "live",
        "valid_environment": base_ok,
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
            "PUBLIC_API_SECRET",
            "PUBLIC_ACCOUNT_ID (optional; first brokerage account is used if unset)",
            f"PUBLIC_API_BASE_URL (optional; default {PUBLIC_DEFAULT_BASE_URL})",
            f"{LIVE_GATE_ENV}={LIVE_GATE_VALUE}",
            f"{LIVE_MAX_NOTIONAL_ENV} (optional, default {LIVE_MAX_NOTIONAL_DEFAULT:,.0f})",
            "DESK_LIVE_BROKER=public|alpaca (optional selector)",
        ],
        "order_policy": (
            "Public.com live brokerage uses real money. Limit DAY orders only (stock/ETF, single-leg OCC option, "
            f"crypto), max {max_notional:,.0f} USD notional per order (options use 100x; change "
            "DESK_LIVE_MAX_NOTIONAL on the server only if intended). The server secret is exchanged for a "
            "short-lived bearer token and never reaches the browser. Tick the real-money confirmation box to "
            "unlock the session, then confirm every order. Every armed attempt is audited. Automation rules "
            "cannot send live orders."
        ),
        "verified_with_credentials": False,
    }


def selected_live_broker(env: Any = None) -> str:
    """Select the active gateway without exposing credential values."""
    source = os.environ if env is None else env
    explicit = str(source.get("DESK_LIVE_BROKER") or "").strip().lower()
    if explicit in {"public", "public.com"}:
        return "public"
    if explicit == "alpaca":
        return "alpaca"
    public_secret = str(source.get("PUBLIC_API_SECRET") or source.get("PUBLIC_COM_API_SECRET") or "").strip()
    if public_secret:
        return "public"
    alpaca_key = str(source.get("ALPACA_API_KEY") or "").strip()
    alpaca_secret = str(source.get("ALPACA_API_SECRET") or "").strip()
    if alpaca_key and alpaca_secret:
        return "alpaca"
    return "public"


def live_readiness(env: Any = None) -> dict[str, Any]:
    """Report configuration state without exposing any credential values."""
    source = os.environ if env is None else env
    if selected_live_broker(source) == "alpaca":
        return _alpaca_readiness(source)
    return _public_readiness(source)


class LiveArmState:
    """In-memory live session arming. Disarmed on restart and after the TTL."""

    def __init__(self, *, ttl_seconds: int = ARM_TTL_SECONDS, now_fn: Callable[[], int] = utc_now_ms) -> None:
        self.ttl_seconds = int(ttl_seconds)
        self._now = now_fn
        self._armed_until = 0
        self._lock = threading.RLock()

    def arm(self, phrase: str, readiness: dict[str, Any], *, confirm_real_money: bool = False) -> dict[str, Any]:
        if not readiness.get("submit_unlocked"):
            raise LiveTradingLocked("; ".join(readiness.get("reasons") or ["live gateway is locked"]))
        if readiness.get("real_money") and confirm_real_money is not True:
            raise ValueError("Tick the real-money confirmation box before unlocking live trading.")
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


def normalize_live_symbol(symbol: str, asset_class: str) -> tuple[str, str, str]:
    """Validate a symbol and return (normalized symbol, asset class, default time-in-force)."""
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


def _decimal_text(value: float) -> str:
    return f"{value:.9f}".rstrip("0").rstrip(".")


class AlpacaGateway:
    """Minimal Alpaca Trading API v2 client. Injects transport for offline tests."""

    broker = "alpaca"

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
        return _alpaca_readiness(self._env)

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
        return normalize_live_symbol(symbol, asset_class)

    def submit_limit_order(
        self,
        *,
        symbol: str,
        asset_class: str,
        side: str,
        quantity: float,
        limit_price: float,
        client_order_id: str | None = None,
        open_close: str | None = None,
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

    def account_snapshot(self) -> dict[str, Any]:
        snapshot = self.test_connection()
        snapshot.setdefault("positions", [])
        snapshot.setdefault("open_orders", 0)
        return snapshot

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


class PublicComGateway:
    """Public.com live brokerage client. Injects transport for offline tests.

    The personal API secret is exchanged for a short-lived bearer token on the server.
    Tokens are cached per gateway instance, refreshed on HTTP 401, and never returned.
    """

    broker = "public"

    def __init__(
        self,
        *,
        env: Any = None,
        transport: Callable[[str, str, dict[str, Any] | None, dict[str, str]], Any] | None = None,
        timeout: float = 15.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._env = os.environ if env is None else env
        self._secret = str(self._env.get("PUBLIC_API_SECRET") or self._env.get("PUBLIC_COM_API_SECRET") or "").strip()
        self._configured_account = str(self._env.get("PUBLIC_ACCOUNT_ID") or "").strip()
        self.base_url = str(self._env.get("PUBLIC_API_BASE_URL") or PUBLIC_DEFAULT_BASE_URL).strip().rstrip("/")
        self.environment = "live"
        self.timeout = float(timeout)
        self._transport = transport or self._http_json
        self._clock = clock
        self._lock = threading.RLock()
        self._token = ""
        self._token_expires_at = 0.0
        self._account_id: str | None = self._configured_account or None

    def readiness(self) -> dict[str, Any]:
        return _public_readiness(self._env)

    def max_order_notional(self) -> float:
        return live_max_order_notional(self._env)

    def _assert_configured(self) -> None:
        if not self._secret:
            raise LiveTradingLocked(
                "Public.com is not configured. Set PUBLIC_API_SECRET on the server. "
                "PUBLIC_ACCOUNT_ID is optional."
            )
        if not _public_base_valid(self.base_url):
            raise LiveTradingLocked(
                "PUBLIC_API_BASE_URL must be an https URL (http is allowed only for localhost tests)."
            )

    def _assert_unlocked(self) -> None:
        self._assert_configured()
        if str(self._env.get(LIVE_GATE_ENV) or "").strip() != LIVE_GATE_VALUE:
            raise LiveTradingLocked(
                f"Live order routing is locked. Set {LIVE_GATE_ENV}={LIVE_GATE_VALUE} on the server to unlock."
            )

    def _http_json(
        self, method: str, url: str, payload: dict[str, Any] | None, headers: dict[str, str]
    ) -> Any:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        host = urllib.parse.urlparse(url).netloc
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 - fixed Public.com host
                raw = response.read(2_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = f"HTTP {int(exc.code)}"
            try:
                body = exc.read(120_000).decode("utf-8", errors="replace")
                parsed: Any = None
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    errors = parsed.get("errors")
                    nested = []
                    if isinstance(errors, list):
                        for item in errors:
                            if isinstance(item, dict):
                                nested.append(str(item.get("detail") or item.get("title") or ""))
                    detail = str(parsed.get("message") or parsed.get("error") or "; ".join(x for x in nested if x) or body[:200] or detail)
                elif body:
                    detail = body[:200]
            except Exception:  # noqa: BLE001 - never echo headers or secrets
                pass
            raise LiveOrderError(f"Public.com rejected the request ({int(exc.code)}): {detail[:300]}") from exc
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if exc.reason else "URLError"
            raise LiveOrderOutcomeUnknown(f"Public.com response was not received ({reason}) calling {host}") from exc
        except TimeoutError as exc:
            raise LiveOrderOutcomeUnknown(f"Public.com response was not received (TimeoutError) calling {host}") from exc
        except Exception as exc:  # noqa: BLE001 - never echo headers or secrets
            raise LiveOrderOutcomeUnknown(f"Public.com response was not received ({type(exc).__name__}) calling {host}") from exc
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LiveOrderOutcomeUnknown("Public.com returned a non-JSON response") from exc
        return parsed if isinstance(parsed, dict) else {"data": parsed}

    def _access_token(self, *, force_refresh: bool = False) -> str:
        with self._lock:
            now = float(self._clock())
            if not force_refresh and self._token and now < self._token_expires_at:
                return self._token
            response = self._transport(
                "POST",
                self.base_url + PUBLIC_AUTH_PATH,
                {"validityInMinutes": PUBLIC_TOKEN_VALIDITY_MINUTES, "secret": self._secret},
                {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT},
            )
            token = str(response.get("accessToken") or response.get("access_token") or "").strip() if isinstance(response, dict) else ""
            if not token:
                raise LiveOrderError("Public.com did not return an access token")
            self._token = token
            self._token_expires_at = now + PUBLIC_TOKEN_CACHE_SECONDS
            return token

    @staticmethod
    def _is_unauthorized(exc: Exception) -> bool:
        return isinstance(exc, LiveOrderError) and "401" in str(exc)

    def _authed_json(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        url = self.base_url + path
        for attempt in (0, 1):
            token = self._access_token(force_refresh=attempt == 1)
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            }
            try:
                return self._transport(method, url, payload, headers)
            except LiveOrderError as exc:
                if attempt == 0 and self._is_unauthorized(exc):
                    continue
                raise
        raise LiveOrderError("Public.com authentication failed")

    def _list_accounts(self) -> list[dict[str, Any]]:
        response = self._authed_json("GET", PUBLIC_ACCOUNTS_PATH)
        rows: Any = None
        if isinstance(response, dict):
            rows = response.get("accounts")
            if rows is None and isinstance(response.get("data"), list):
                rows = response.get("data")
            if rows is None and response.get("accountId"):
                rows = [response]
        elif isinstance(response, list):
            rows = response
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            account_id = str(item.get("accountId") or item.get("id") or "").strip()
            if account_id:
                out.append({**item, "accountId": account_id})
        return out

    def _resolve_account(self, *, need_meta: bool = False) -> tuple[str, dict[str, Any] | None]:
        if self._account_id and not need_meta:
            return self._account_id, None
        accounts = self._list_accounts()
        chosen_id = self._account_id
        if not chosen_id:
            brokerage = next((a for a in accounts if str(a.get("accountType") or "").upper() == "BROKERAGE"), None)
            chosen = brokerage or (accounts[0] if accounts else None)
            if chosen is None:
                raise LiveOrderError("Public.com did not return a brokerage account. Check PUBLIC_ACCOUNT_ID and account access.")
            chosen_id = str(chosen["accountId"])
            self._account_id = chosen_id
        meta = next((a for a in accounts if a.get("accountId") == chosen_id), None)
        return chosen_id, meta

    @staticmethod
    def _normalize_symbol(symbol: str, asset_class: str) -> tuple[str, str, str]:
        return normalize_live_symbol(symbol, asset_class)

    def submit_limit_order(
        self,
        *,
        symbol: str,
        asset_class: str,
        side: str,
        quantity: float,
        limit_price: float,
        client_order_id: str | None = None,
        open_close: str | None = None,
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
        open_close_norm = str(open_close or "open").strip().lower()
        if open_close_norm not in {"open", "close"}:
            raise ValueError("open_close must be 'open' or 'close'")
        norm_symbol, live_class, _tif = normalize_live_symbol(symbol, asset_class)
        instrument_type = {"us_equity": "EQUITY", "us_option": "OPTION", "crypto": "CRYPTO"}[live_class]
        instrument_symbol = norm_symbol.split("/")[0] if live_class == "crypto" else norm_symbol
        candidate_id = str(client_order_id or "").strip()
        order_id = candidate_id if UUID_RE.fullmatch(candidate_id) else str(uuid.uuid4())
        qty_text = _decimal_text(qty)
        limit_text = _decimal_text(limit)
        order_payload: dict[str, Any] = {
            "orderId": order_id,
            "instrument": {"symbol": instrument_symbol, "type": instrument_type},
            "orderSide": side_norm.upper(),
            "orderType": "LIMIT",
            "expiration": {"timeInForce": "DAY"},
            "quantity": qty_text,
            "limitPrice": limit_text,
        }
        if live_class == "us_option":
            order_payload["openCloseIndicator"] = open_close_norm.upper()
        account_id, _meta = self._resolve_account()
        path = f"/userapigateway/trading/{urllib.parse.quote(account_id, safe='')}/order"
        try:
            response = self._authed_json("POST", path, order_payload)
        except LiveOrderOutcomeUnknown as exc:
            raise LiveOrderOutcomeUnknown(
                f"{exc}. Order outcome is unknown. Check Public.com before retrying (order id {order_id})."
            ) from exc
        if not isinstance(response, dict):
            raise LiveOrderOutcomeUnknown(
                f"Public.com returned an unexpected order response. Order outcome is unknown. Check Public.com before retrying (order id {order_id})."
            )
        returned_id = str(response.get("orderId") or response.get("id") or order_id)
        order = {
            "id": returned_id,
            "client_order_id": order_id,
            "status": str(response.get("status") or "NEW").lower(),
            "symbol": norm_symbol,
            "asset_class": live_class,
            "side": side_norm,
            "type": "limit",
            "qty": qty_text,
            "limit_price": limit_text,
            "filled_qty": response.get("filledQuantity"),
            "filled_avg_price": _num(response.get("averagePrice")),
            "submitted_at": response.get("createdAt"),
            "time_in_force": "day",
        }
        if live_class == "us_option":
            order["open_close"] = open_close_norm
        return {
            "order": order,
            "environment": "live",
            "real_money": True,
            "request": {
                "symbol": norm_symbol, "instrument_symbol": instrument_symbol,
                "instrument_type": instrument_type, "asset_class": live_class,
                "side": side_norm, "quantity": qty, "limit_price": limit,
                "order_type": "limit", "time_in_force": "day",
                "open_close": open_close_norm, "order_id": order_id,
            },
        }

    @staticmethod
    def _portfolio_positions(portfolio: dict[str, Any]) -> tuple[list[dict[str, Any]], float, int]:
        """Normalize Public.com portfolio positions into a small display-safe list."""
        rows = portfolio.get("positions") if isinstance(portfolio.get("positions"), list) else []
        out: list[dict[str, Any]] = []
        total_value = 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            instrument = row.get("instrument") if isinstance(row.get("instrument"), dict) else {}
            symbol = str(instrument.get("symbol") or row.get("symbol") or "").strip().upper()
            if not symbol:
                continue
            raw_type = str(instrument.get("type") or row.get("type") or "").strip().upper()
            asset_class = {"EQUITY": "stock", "ETF": "etf", "OPTION": "option", "CRYPTO": "crypto"}.get(raw_type, raw_type.lower() or "stock")
            qty = _num(row.get("quantity"))
            value = _num(row.get("currentValue") if row.get("currentValue") is not None else row.get("value"))
            last_raw = row.get("lastPrice")
            if isinstance(last_raw, dict):
                last_raw = last_raw.get("lastPrice") or last_raw.get("price")
            last_price = _num(last_raw)
            if value is None and qty is not None and last_price is not None:
                value = qty * last_price
            if value is not None:
                total_value += value
            cost_raw = row.get("costBasis")
            cost_basis = None
            if isinstance(cost_raw, dict):
                cost_basis = _num(cost_raw.get("totalCost"))
            else:
                cost_basis = _num(cost_raw)
            gain_raw = row.get("unrealizedGain")
            if gain_raw is None and isinstance(cost_raw, dict):
                gain_raw = cost_raw.get("gainValue")
            pct_raw = row.get("percentOfPortfolio")
            if pct_raw is None:
                pct_raw = row.get("portfolioPercentage")
            out.append({
                "symbol": symbol,
                "name": str(instrument.get("name") or symbol)[:120],
                "type": raw_type or asset_class.upper(),
                "asset_class": asset_class,
                "quantity": qty,
                "current_value": value,
                "last_price": last_price,
                "percent_of_portfolio": _num(pct_raw),
                "cost_basis": cost_basis,
                "unrealized_gain": _num(gain_raw),
            })
        orders = portfolio.get("orders") if isinstance(portfolio.get("orders"), list) else []
        return out, round(total_value, 6), len(orders)

    def account_snapshot(self) -> dict[str, Any]:
        """Read-only account snapshot. Needs configured keys, not the trading gate."""
        self._assert_configured()
        account_id, meta = self._resolve_account(need_meta=True)
        path = f"/userapigateway/trading/{urllib.parse.quote(account_id, safe='')}/portfolio/v2"
        portfolio = self._authed_json("GET", path)
        if not isinstance(portfolio, dict):
            raise LiveOrderError("Public.com returned an unexpected portfolio response")
        equity_rows = portfolio.get("equity") if isinstance(portfolio.get("equity"), list) else []
        cash = None
        total_equity = 0.0
        has_equity = False
        for row in equity_rows:
            if not isinstance(row, dict):
                continue
            value = _num(row.get("value"))
            if value is None:
                continue
            has_equity = True
            total_equity += value
            if str(row.get("type") or "").upper() == "CASH":
                cash = value
        if cash is None:
            cash = _num(portfolio.get("cash"))
        buying_power_raw = portfolio.get("buyingPower") if isinstance(portfolio.get("buyingPower"), dict) else {}
        buying_power = _num(
            buying_power_raw.get("optionsBuyingPower")
            or buying_power_raw.get("buyingPower")
            or buying_power_raw.get("cashOnlyBuyingPower")
        )
        positions, positions_value, open_orders = self._portfolio_positions(portfolio)
        portfolio_value = _num(portfolio.get("totalAccountValue"))
        if has_equity:
            equity_value: float | None = total_equity
        elif portfolio_value is not None:
            equity_value = portfolio_value
        elif cash is not None:
            equity_value = cash + (positions_value if positions else 0.0)
        else:
            equity_value = None
        return {
            "ok": True,
            "broker": "public",
            "broker_label": "Public.com",
            "environment": "live",
            "real_money": True,
            "status": "active",
            "currency": "USD",
            "account_type": portfolio.get("accountType") or (meta or {}).get("accountType"),
            "buying_power": buying_power,
            "cash": cash,
            "equity": equity_value,
            "cash_only_buying_power": _num(buying_power_raw.get("cashOnlyBuyingPower")),
            "options_buying_power": _num(buying_power_raw.get("optionsBuyingPower")),
            "day_trade_buying_power": _num(buying_power_raw.get("dayTradeBuyingPower")),
            "options_trading_level": (meta or {}).get("optionsLevel"),
            "brokerage_account_type": (meta or {}).get("brokerageAccountType"),
            "trade_permissions": (meta or {}).get("tradePermissions"),
            "positions": positions,
            "positions_value": positions_value if positions else 0.0,
            "open_orders": open_orders,
        }

    def test_connection(self) -> dict[str, Any]:
        """Read-only account check used by the connection test button."""
        return self.account_snapshot()


def gateway_from_env(env: Any = None) -> Any:
    """Build the configured live gateway. Public.com is the default integration."""
    source = os.environ if env is None else env
    if selected_live_broker(source) == "alpaca":
        return AlpacaGateway(env=source)
    return PublicComGateway(env=source)


def submit_live_order(
    db: Database,
    arm_state: LiveArmState,
    gateway: Any,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate gates, arm state, confirmation, symbol, and notional cap; submit; audit."""
    readiness = gateway.readiness()
    broker = str(getattr(gateway, "broker", "alpaca") or "alpaca")
    if not readiness.get("submit_unlocked"):
        raise LiveTradingLocked("; ".join(readiness.get("reasons") or ["live gateway is locked"]))
    if not arm_state.is_armed():
        raise LiveTradingLocked("Live order routing is not armed. Unlock the live session first.")

    request_body = payload if isinstance(payload, dict) else {}
    side = str(request_body.get("side") or "").strip().lower()
    cls = str(request_body.get("asset_class") or "").strip().lower()
    symbol = str(request_body.get("symbol") or "").strip()
    qty = _num(request_body.get("quantity"))
    limit = _num(request_body.get("limit_price"))
    open_close = str(request_body.get("open_close") or "open").strip().lower()
    confirm_real_money = (
        request_body.get("confirm_real_money") is True or request_body.get("confirmRealMoney") is True
    )
    client_order_id = str(uuid.uuid4()) if broker == "public" else new_id("tp")[:32]
    audit_id = new_id("exec")
    real_money_path = broker == "public" or gateway.environment == "live"
    mode = "live" if real_money_path else "alpaca_paper"
    audit_fields: dict[str, Any] = {
        "symbol": symbol[:60] or "?", "asset_class": cls[:20] or "unknown", "side": side[:12] or "unknown",
    }
    request_for_audit: dict[str, Any] = {
        "symbol": audit_fields["symbol"], "asset_class": audit_fields["asset_class"], "side": side,
        "quantity": qty, "limit_price": limit, "order_type": "limit",
        "open_close": open_close, "confirm_real_money": confirm_real_money,
        "client_order_id": client_order_id, "environment": gateway.environment, "broker": broker,
    }

    def write_audit(status: str, broker_order_id: str | None, response: dict[str, Any] | None, error: str | None) -> None:
        db.insert_rows(
            "execution_audit", AUDIT_COLUMNS,
            [{
                "audit_id": audit_id, "ts": int(utc_now_ms()), "mode": mode, "broker": broker,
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
        if open_close not in {"open", "close"}:
            raise ValueError("open_close must be 'open' or 'close'")
        if real_money_path and not confirm_real_money:
            raise ValueError(
                "Real-money orders need explicit confirmation. Tick the real-money confirmation box and retry."
            )
        norm_symbol, norm_class, _tif = normalize_live_symbol(symbol, cls)
        cap = gateway.max_order_notional()
        multiplier = 100.0 if norm_class == "us_option" else 1.0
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

    audit_fields.update({"symbol": norm_symbol, "asset_class": norm_class, "side": side})
    request_for_audit.update({
        "symbol": norm_symbol, "asset_class": norm_class, "side": side,
        "quantity": qty, "limit_price": limit, "open_close": open_close,
    })
    try:
        result = gateway.submit_limit_order(
            symbol=symbol, asset_class=cls, side=side, quantity=qty, limit_price=limit,
            client_order_id=client_order_id, open_close=open_close,
        )
    except LiveOrderOutcomeUnknown as exc:
        try:
            write_audit(
                "unknown", None, {"client_order_id": client_order_id, "outcome": "unknown"},
                f"{type(exc).__name__}: {exc}"[:300],
            )
        except Exception:  # noqa: BLE001 - preserve the original error
            pass
        raise
    except Exception as exc:
        reject(exc)
        raise
    order = result.get("order") or {}
    write_audit("submitted", str(order.get("id") or ""), order, None)
    if broker == "public":
        label = "Live limit order submitted to Public.com."
    elif result.get("real_money"):
        label = "Live limit order submitted to Alpaca."
    else:
        label = "External Alpaca paper limit order submitted."
    return {
        "audit_id": audit_id,
        "mode": mode,
        "broker": broker,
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
    "LiveOrderOutcomeUnknown",
    "LiveTradingLocked",
    "PUBLIC_ACCOUNTS_PATH",
    "PUBLIC_AUTH_PATH",
    "PUBLIC_DEFAULT_BASE_URL",
    "PUBLIC_TOKEN_VALIDITY_MINUTES",
    "PublicComGateway",
    "gateway_from_env",
    "live_max_order_notional",
    "live_readiness",
    "normalize_live_symbol",
    "recent_audits",
    "selected_live_broker",
    "submit_live_order",
]
