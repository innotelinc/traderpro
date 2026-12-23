"""Offline fake public providers for terminal tests. No network calls."""

from __future__ import annotations

from datetime import datetime, timezone

from crypto_desk.terminal.universe import (
    CRYPTO_INSTRUMENTS,
    STOCK_INSTRUMENTS,
    STOCK_OPTION_UNDERLYINGS,
    Instrument,
)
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
        data = quote(sym, cls=cls)
        if sym == "SPCX":
            data["name"] = "Space Exploration Technologies Corp."
        elif sym == "AMD":
            data["name"] = "Advanced Micro Devices"
        return data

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

    def top_stock_universe(self, limit: int = 40) -> list[Instrument]:
        ordered = [
            Instrument("SPCX", "stock", "Space Exploration Technologies", "SPCX", "yahoo"),
            Instrument("AMD", "stock", "Advanced Micro Devices", "AMD", "yahoo"),
        ]
        for inst in STOCK_INSTRUMENTS:
            if all(x.symbol != inst.symbol for x in ordered):
                ordered.append(inst)
        return ordered[: max(1, min(int(limit), 120))]

    def search_symbols(self, query: str, limit: int = 12) -> list[dict]:
        q = str(query or "").strip()
        if not q:
            return []
        needle = q.lower()
        known = [
            {"symbol": "SPCX", "name": "Space Exploration Technologies Corp.", "asset_class": "stock", "exchange": "NASDAQ", "source": "fake"},
            {"symbol": "AAPL", "name": "Apple Inc.", "asset_class": "stock", "exchange": "US", "source": "fake"},
            {"symbol": "SPY", "name": "SPDR S&P 500 ETF", "asset_class": "etf", "exchange": "US", "source": "fake"},
            {"symbol": "AMD", "name": "Advanced Micro Devices", "asset_class": "stock", "exchange": "US", "source": "fake"},
            {"symbol": "BTC/USDT", "name": "Bitcoin", "asset_class": "crypto", "exchange": "OKX", "source": "fake"},
        ]
        out = [item for item in known if needle in item["symbol"].lower() or needle in item["name"].lower()]
        raw = q.upper()
        norm = raw.replace("-", "/")
        crypto_like = "/" in raw or raw.endswith(("-USD", "USDT", "USDC")) or raw in {"BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "AVAX", "LINK"}
        if crypto_like and not any(item["asset_class"] == "crypto" for item in out):
            if norm.split("/", 1)[0] == "BTC":
                out.insert(0, known[4])
        if not out and not crypto_like and all(ch.isalnum() or ch in ".-" for ch in raw) and len(raw) <= 10:
            out.append({"symbol": raw, "name": raw, "asset_class": "stock", "exchange": "US", "source": "ticker"})
        return out[: max(1, min(int(limit), 20))]

    def chart_data(self, symbol: str, asset_class: str = "crypto", timeframe: str = "1d") -> dict:
        from crypto_desk.terminal.indicators import compute_indicators

        data = bars()
        ind = compute_indicators(data)
        tail = data[-180:]
        start = max(0, len(data) - len(tail))
        series = (lambda key: list(ind[key][start:])) if ind.get("ok") else (lambda key: [])
        return {
            "symbol": symbol, "asset_class": asset_class, "timeframe": timeframe, "source": "fake",
            "bars": [{k: b[k] for k in ("ts", "open", "high", "low", "close", "volume")} for b in tail],
            "ts": [int(b["ts"]) for b in tail],
            "sma20": series("sma20"), "sma50": series("sma50"),
            "summary": {
                "price": ind.get("close_now"), "change_pct": ind.get("change_pct"), "rsi": ind.get("rsi_now"),
                "atr_pct": ind.get("atr_pct"), "sma20": ind.get("sma20_now"), "sma50": ind.get("sma50_now"),
                "vol_ratio": ind.get("vol_ratio"), "n_bars": len(data),
            },
        }

    def option_underlyings(self) -> list[dict]:
        return [
            {"symbol": "BTC-USD", "name": "Bitcoin", "asset_class": "crypto_option", "source": "fake"},
            *[
                {"symbol": i.symbol, "name": i.name, "asset_class": "stock_option", "source": "fake"}
                for i in STOCK_OPTION_UNDERLYINGS
            ],
        ]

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
        prefix = str(underlying or "AAPL").upper().replace("-USD", "").split("-")[0] or "AAPL"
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
                {"contract": (f"{prefix}270115C00100000" if not is_crypto else "BTC-USD-FAKE-C"), "strike": spot, "side": "call", "expiration": selected, "dte": dte,
                 "bid": 2.40, "ask": 2.60, "mid": 2.50, "last": 2.52, "underlying_price": spot,
                 "volume": 100, "open_interest": 500, "iv": 0.55, "underlying": underlying},
                {"contract": (f"{prefix}270115P00100000" if not is_crypto else "BTC-USD-FAKE-P"), "strike": spot, "side": "put", "expiration": selected, "dte": dte,
                 "bid": 2.10, "ask": 2.30, "mid": 2.20, "last": 2.22, "underlying_price": spot,
                 "volume": 80, "open_interest": 450, "iv": 0.58, "underlying": underlying},
                {"contract": (f"{prefix}270115C00105000" if not is_crypto else "BTC-USD-FAKE-C2"), "strike": spot * 1.05, "side": "call", "expiration": selected, "dte": dte,
                 "bid": 0.14, "ask": 0.15, "mid": 0.145, "last": 0.15, "underlying_price": spot,
                 "volume": 50, "open_interest": 300, "iv": 0.50, "underlying": underlying},
                {"contract": (f"{prefix}270115P00095000" if not is_crypto else "BTC-USD-FAKE-P2"), "strike": spot * 0.95, "side": "put", "expiration": selected, "dte": dte,
                 "bid": 0.10, "ask": 0.12, "mid": 0.11, "last": 0.12, "underlying_price": spot,
                 "volume": 40, "open_interest": 250, "iv": 0.52, "underlying": underlying},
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

    def venues(self, symbols: list[str] | None = None) -> dict:
        rows = []
        for inst in CRYPTO_INSTRUMENTS:
            rows.append({
                "symbol": inst.symbol, "name": inst.name,
                "okx": {"price": 100.0, "bid": 99.95, "ask": 100.05, "spread_bps": 10.0},
                "coinbase": {"price": 99.9, "bid": 99.85, "ask": 99.95, "spread_bps": 10.0},
                "cross_gap_bps": 10.0, "cheaper_to_buy": "coinbase", "better_to_sell": "okx", "ok": True,
            })
        return {
            "rows": rows, "errors": [], "venues": ["okx", "coinbase"], "as_of": utc_now_ms(),
            "note": "Fake cross-venue quotes for tests. Descriptive, not advice.",
        }

    def company_insight(self, symbol: str) -> dict:
        sym = str(symbol or "").upper()
        if sym in {"SPY", "QQQ"}:
            return {
                "symbol": sym, "available": False,
                "reason": f"{sym} has no SEC EDGAR company ticker match.", "source": "fake sec",
            }
        return {
            "symbol": sym, "available": True, "cik": "0000320193", "name": sym + " Corp", "sic": "3571",
            "sic_description": "Electronic Computers", "tickers": [sym], "exchanges": ["Nasdaq"],
            "fiscal_year_end": "0930",
            "filings": [{
                "form": "10-Q", "filing_date": "2026-10-31", "report_date": "2026-09-27",
                "accession": "0000320193-26-000100", "document": "aapl-20260927.htm",
                "url": "https://www.sec.gov/Archives/edgar/data/320193/000032019326000100/aapl-20260927.htm",
            }],
            "fundamentals": [{
                "concept": "Revenues", "label": "Revenues", "unit": "USD",
                "values": [{"end": "2026-09-27", "val": 100000000000.0, "form": "10-Q", "fy": 2026, "fp": "Q4", "filed": "2026-10-31"}],
            }],
            "sources": ["fake sec"], "as_of": utc_now_ms(), "note": "Fake SEC data for tests.",
        }

    def underlying_bars(self, underlying: str, timeframe: str = "auto") -> tuple[str, list[dict]]:
        text = str(underlying or "").upper()
        if text.endswith("-USD"):
            return f"{text.split('-')[0]}/USDT", bars()
        return text, bars()
