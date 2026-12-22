"""Safety boundary: public market data only. No credentials, no account access, no orders.

This module is the only place that imports ccxt. The wrapper exposes a short allowlist of
public read methods. It has no method for balances, positions, transfers, or orders.
"""

from __future__ import annotations

from typing import Any

import ccxt


class LiveTradingForbidden(RuntimeError):
    """Raised when any code attempts a private or trading operation."""


PUBLIC_METHODS: frozenset[str] = frozenset(
    {
        "load_markets",
        "fetch_ohlcv",
        "fetch_ticker",
        "fetch_funding_rate_history",
        "fetch_funding_rates",
        "fetch_funding_rate",
        "milliseconds",
        "close",
    }
)

FORBIDDEN_OPERATIONS: frozenset[str] = frozenset(
    {
        "create_order",
        "create_market_order",
        "create_limit_order",
        "create_stop_order",
        "edit_order",
        "cancel_order",
        "cancel_all_orders",
        "fetch_balance",
        "fetch_accounts",
        "fetch_positions",
        "fetch_open_orders",
        "fetch_closed_orders",
        "fetch_my_trades",
        "fetch_deposits",
        "fetch_withdrawals",
        "withdraw",
        "transfer",
        "set_sandbox_mode",
    }
)


class PublicMarketClient:
    """Read-only public CCXT client.

    It never accepts API keys and never reads credential environment variables. Only the
    allowlisted public methods below are exposed. Private or trading calls are impossible
    through this object's interface.
    """

    __slots__ = ("exchange_id", "_exchange")

    def __init__(self, exchange_id: str, timeout_ms: int = 20_000) -> None:
        exchange_id = exchange_id.lower().strip()
        exchange_class = getattr(ccxt, exchange_id, None)
        if exchange_class is None:
            raise ValueError(f"Unknown CCXT exchange: {exchange_id!r}")
        self.exchange_id = exchange_id
        # Deliberately no apiKey / secret / password / uid. ccxt does not read keys from env.
        self._exchange = exchange_class(
            {"enableRateLimit": True, "timeout": int(timeout_ms), "options": {"defaultType": "spot"}}
        )

    def load_markets(self) -> dict[str, Any]:
        return self._exchange.load_markets()

    def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int | None = None, limit: int | None = None
    ) -> list[list[Any]]:
        return self._exchange.fetch_ohlcv(symbol, timeframe, since=since, limit=limit)

    def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return self._exchange.fetch_ticker(symbol)

    def fetch_funding_rate_history(
        self, symbol: str, since: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return self._exchange.fetch_funding_rate_history(symbol, since=since, limit=limit)

    def fetch_funding_rates(self, symbols: list[str] | None = None) -> dict[str, dict[str, Any]]:
        return self._exchange.fetch_funding_rates(symbols)

    def fetch_funding_rate(self, symbol: str) -> dict[str, Any]:
        return self._exchange.fetch_funding_rate(symbol)

    def milliseconds(self) -> int:
        return int(self._exchange.milliseconds())

    def close(self) -> None:
        close = getattr(self._exchange, "close", None)
        if callable(close):
            close()

    # --- read-only metadata helpers -------------------------------------------------
    def market_metadata(self, symbol: str) -> dict[str, Any]:
        self.load_markets()
        market = self._exchange.markets.get(symbol)
        if market is None:
            raise ValueError(f"Symbol {symbol!r} is not listed on {self.exchange_id}")
        return {
            "symbol": symbol,
            "base": market.get("base"),
            "quote": market.get("quote"),
            "spot": market.get("spot", False),
            "swap": market.get("swap", False),
            "taker": market.get("taker"),
            "maker": market.get("maker"),
        }

    def credential_state(self) -> dict[str, bool]:
        """Report whether the underlying CCXT object holds any credential. For tests/audits."""
        return {
            "apiKey": bool(getattr(self._exchange, "apiKey", None)),
            "secret": bool(getattr(self._exchange, "secret", None)),
            "password": bool(getattr(self._exchange, "password", None)),
            "uid": bool(getattr(self._exchange, "uid", None)),
        }

    def __repr__(self) -> str:
        return f"PublicMarketClient(exchange_id={self.exchange_id!r}, public_only=True)"
