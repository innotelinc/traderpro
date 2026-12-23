"""Offline fake public providers for terminal tests. No network calls."""

from __future__ import annotations

from datetime import datetime, timezone

from crypto_desk.terminal.universe import CRYPTO_INSTRUMENTS
from crypto_desk.utils import utc_now_ms


def bars(n: int = 90, start: float = 100.0, step: float = 0.004, volume: float = 10_000.0,
         base_ts: int = 1_700_000_000_000, tf_ms: int = 3_600_000) -> list[dict]:
    """Steady uptrend bars with enough history for SMA50 and RSI warmup."""
    out: list[dict] = []
    price = float(start)
    for i in range(n):
        o = price
        c = o * (1.0 + step)
        h = c * 1.004
        l = o * 0.996
        out.append({
            "ts": base_ts + i * tf_ms, "open": o, "high": h, "low": l, "close": c,
            "volume": volume, "quote_volume": c * volume,
        })
        price = c
    return out


def quote(symbol: str = "BTC/USDT", price: float = 100.0, cls: str = "crypto") -> dict:
    return {
        "symbol": symbol, "asset_class": cls, "name": symbol, "exchange": "fake",
        "price": price, "bid": price * 0.9995, "ask": price * 1.0005, "change_pct": 0.01,
        "volume": 1000.0, "quote_volume": 5_000_000.0, "day_high": None, "day_low": None,
        "prev_close": None, "ts": utc_now_ms(), "source": "fake", "delayed": False,
    }


class FakeProviders:
    """Small stand-in for PublicProviders used by unit and HTTP tests."""

    def __init__(self) -> None:
        self.candle_calls: list[tuple[str, str]] = []

    @staticmethod
    def _crypto_symbol(symbol: str) -> str:
        text = str(symbol or "").upper().replace("-", "/")
        if text.endswith("/USDT"):
            return text
        return "BTC/USDT"

    def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict]:
        self.candle_calls.append((str(symbol), str(timeframe)))
        return bars()

    def stock_candles(self, symbol: str, timeframe: str = "1d") -> list[dict]:
        return bars()

    def crypto_tickers_map(self) -> dict[str, dict]:
        return {inst.symbol: quote(inst.symbol, cls="crypto") for inst in CRYPTO_INSTRUMENTS}

    def crypto_quote(self, symbol: str) -> dict:
        return quote(self._crypto_symbol(symbol), cls="crypto")

    def stock_quote(self, symbol: str) -> dict:
        sym = str(symbol or "").upper()
        cls = "etf" if sym in {"SPY", "QQQ"} else "stock"
        return quote(sym, cls=cls)

    def quote_for(self, asset_class: str, symbol: str) -> dict:
        if str(asset_class or "").lower() == "crypto":
            return self.crypto_quote(symbol)
        return self.stock_quote(symbol)

    def quotes(self, scope: str = "all") -> dict:
        scope = str(scope or "all").lower()
        items: list[dict] = []
        if scope in {"all", "crypto"}:
            items.extend(self.crypto_quote(inst.symbol) for inst in CRYPTO_INSTRUMENTS)
        if scope in {"all", "stocks", "stock", "etf"}:
            items.extend(self.stock_quote(sym) for sym in ("AAPL", "SPY"))
        return {"quotes": items, "errors": [], "as_of": utc_now_ms(), "scope": scope}

    def status(self) -> dict:
        return {
            "providers": [{
                "id": "fake", "name": "Fake public feed", "use": "offline tests",
                "keys_required": False, "source": "public",
            }],
            "last_errors": {}, "cache_entries": 0, "as_of": utc_now_ms(),
        }

    def option_underlyings(self) -> list[dict]:
        return [{"symbol": "BTC-USD", "name": "Bitcoin", "asset_class": "crypto_option", "source": "fake"}]

    def _option_summary(self, asset_class: str, underlying: str, expiration: str | None = None) -> dict:
        is_crypto = "crypto" in str(asset_class or "").lower() or str(underlying or "").upper().endswith("-USD")
        spot = 100.0
        now = utc_now_ms()
        day_ms = 86_400_000
        expirations = [((now // day_ms) + 7) * day_ms, ((now // day_ms) + 14) * day_ms]
        selected = expirations[0]
        if expiration:
            matches = [
                ts for ts in expirations
                if datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d") == str(expiration)
            ]
            if matches:
                selected = matches[0]
        dte = max(0, int(round((selected - now) / day_ms)))
        return {
            "underlying": underlying,
            "asset_class": "crypto_option" if is_crypto else "stock_option",
            "spot": spot,
            "atm_iv": 0.55 if is_crypto else 0.28,
            "skew": 0.02,
            "skew_basis": "25-delta",
            "pcr_oi": None if is_crypto else 1.0,
            "pcr_volume": 1.1,
            "max_pain": spot,
            "expected_move_pct": 0.05,
            "idea": "Long Call",
            "idea_detail": "Fake option chain for tests.",
            "tags": ["Mid IV"],
            "contracts": [
                {"contract": "FAKE-C", "strike": spot, "side": "call", "expiration": selected},
                {"contract": "FAKE-P", "strike": spot, "side": "put", "expiration": selected},
            ],
            "expiration": selected,
            "expirations": expirations,
            "dte": dte,
            "source": "fake",
            "delayed": False,
            "error": None,
        }

    def option_summary(self, asset_class: str, underlying: str, expiration: str | None = None) -> dict:
        return self._option_summary(asset_class, underlying, expiration)

    def crypto_option_summary(self, underlying: str, expiration: str | None = None) -> dict:
        return self._option_summary("crypto_option", underlying, expiration)

    def stock_option_summary(self, symbol: str, expiration: str | None = None) -> dict:
        return self._option_summary("stock_option", symbol, expiration)

    def underlying_bars(self, underlying: str, timeframe: str = "auto") -> tuple[str, list[dict]]:
        text = str(underlying or "").upper()
        if text.endswith("-USD"):
            return f"{text.split('-')[0]}/USDT", bars()
        return text, bars()
