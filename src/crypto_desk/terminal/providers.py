"""Public-only multi-asset market data providers for the terminal.

No API keys are read or used here. Sources:
- OKX public REST: crypto spot tickers/candles, index price, option instruments/tickers/summary.
- Coinbase Exchange public REST: second crypto spot venue for cross-venue comparison.
- Yahoo Finance chart endpoint: US stock/ETF candles and quote fallback.
- MarketData.app free public endpoints: US stock/ETF quotes and option chains.
- SEC EDGAR: public company ticker map, submissions (filings), XBRL company facts.

All results are cached briefly. Errors never include credentials or full URLs with query
secrets (there are none), and callers receive PublicDataError with a short reason.
"""

from __future__ import annotations

import copy
import datetime as _dt
import http.cookiejar
import json
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from ..utils import utc_now_ms
from .indicators import compute_indicators, series_or_none
from .options import summarize_crypto_chain, summarize_stock_chain, summarize_yahoo_stock_chain
from .universe import (
    CRYPTO_BY_SYMBOL,
    CRYPTO_INSTRUMENTS,
    CRYPTO_OPTION_UNDERLYINGS,
    STOCK_BY_SYMBOL,
    STOCK_INSTRUMENTS,
    STOCK_SYMBOL_RE,
    STOCK_OPTION_UNDERLYINGS,
    Instrument,
    crypto_option_spot_symbol,
    get_instrument,
    liquid_stock_instruments,
    normalize_crypto_symbol,
)

OKX_BASE = "https://www.okx.com"
COINBASE_BASE = "https://api.exchange.coinbase.com"
YAHOO_BASE = "https://query1.finance.yahoo.com"
MARKETDATA_BASE = "https://api.marketdata.app"
NASDAQ_TRADED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqtraded.txt"
OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt"
SEC_UA = "TraderPro Terminal Research contact@innotel.tech"

US_EXCHANGE_CODES = {
    "NMS", "NGM", "NCM", "NYQ", "PCX", "ASE", "BTS", "NAS", "NYS", "AMEX", "OTC", "OQB", "OQC", "PNK",
}
# Common company-name spellings that differ from the listed legal name.
_SEARCH_ALIASES = {"spacex": "SPCX", "space x": "SPCX", "space-x": "SPCX"}
_LISTING_EXCHANGE_NAMES = {
    "N": "NASDAQ", "A": "NYSE American", "P": "NYSE Arca", "Z": "Cboe BZX", "V": "IEXG",
}
_LISTING_EXCLUDED_NAME_RE = re.compile(
    r"\b(warrants?|units?|rights?|preferred|notes?|bonds?|debentures?|subordinated)\b", re.IGNORECASE
)
_LISTING_CLEAN_NAME_RE = re.compile(
    r"\s+(Common Stock|Class [A-Z] (Common Stock|Ordinary Shares)|Ordinary Shares|American Depositary Shares|ETF)\s*$",
    re.IGNORECASE,
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "application/json,text/plain,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

OKX_BARS = {"15m": "15m", "1h": "1H", "4h": "4H", "1d": "1D"}
STOCK_TIMEFRAMES = {"15m": ("5d", "15m"), "1h": ("1mo", "60m"), "4h": ("3mo", "1d"), "1d": ("6mo", "1d")}


class PublicDataError(RuntimeError):
    """A public market-data request failed."""


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _clean_listing_name(name: str) -> str:
    cleaned = _LISTING_CLEAN_NAME_RE.sub("", str(name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,-")
    return (cleaned or str(name or "").strip())[:120]


def _normalize_listing_symbol(raw: str) -> str:
    """Convert directory class-share symbols (for example "BRK B") to Yahoo style (BRK-B)."""
    symbol = str(raw or "").strip().upper().replace(" ", "-").replace(".", "-")
    if not symbol or "--" in symbol or symbol.startswith("-") or symbol.endswith("-"):
        return ""
    return symbol if STOCK_SYMBOL_RE.fullmatch(symbol) else ""


def _parse_nasdaq_directory(text: str) -> list[dict[str, Any]]:
    """Parse Nasdaq Trader nasdaqtraded.txt rows into US stock/ETF symbols."""
    out: list[dict[str, Any]] = []
    for line in str(text or "").splitlines()[1:]:
        parts = line.split("|")
        if len(parts) < 8 or parts[1].startswith("File Creation Time"):
            continue
        symbol = _normalize_listing_symbol(parts[1])
        name = parts[2].strip()
        etf_flag = parts[5].strip().upper()
        test_issue = parts[7].strip().upper()
        if test_issue not in {"", "N"}:
            continue
        if not symbol:
            continue
        if etf_flag not in {"Y", "N"}:
            continue
        if etf_flag == "N" and _LISTING_EXCLUDED_NAME_RE.search(name):
            continue
        listing = parts[3].strip().upper()
        out.append({
            "symbol": symbol, "name": _clean_listing_name(name),
            "asset_class": "etf" if etf_flag == "Y" else "stock",
            "exchange": _LISTING_EXCHANGE_NAMES.get(listing, "NASDAQ"),
        })
    return out


def _parse_otherlisted_directory(text: str) -> list[dict[str, Any]]:
    """Parse Nasdaq Trader otherlisted.txt rows (NYSE/Arca/Cboe/IEX listings)."""
    out: list[dict[str, Any]] = []
    for line in str(text or "").splitlines()[1:]:
        parts = line.split("|")
        if len(parts) < 7 or parts[0].startswith("File Creation Time"):
            continue
        symbol = _normalize_listing_symbol(parts[0])
        name = parts[1].strip()
        etf_flag = parts[4].strip().upper()
        test_issue = parts[6].strip().upper()
        if test_issue not in {"", "N"}:
            continue
        if not symbol:
            continue
        if etf_flag not in {"Y", "N"}:
            continue
        if etf_flag == "N" and _LISTING_EXCLUDED_NAME_RE.search(name):
            continue
        listing = parts[2].strip().upper()
        out.append({
            "symbol": symbol, "name": _clean_listing_name(name),
            "asset_class": "etf" if etf_flag == "Y" else "stock",
            "exchange": _LISTING_EXCHANGE_NAMES.get(listing, listing or "US"),
        })
    return out


class PublicProviders:
    """Briefly cached public data facade shared by the terminal HTTP handlers."""

    def __init__(
        self,
        *,
        timeout: float = 12.0,
        quote_ttl: float = 15.0,
        chart_ttl: float = 180.0,
        options_ttl: float = 90.0,
    ) -> None:
        self.timeout = float(timeout)
        self.quote_ttl = float(quote_ttl)
        self.chart_ttl = float(chart_ttl)
        self.options_ttl = float(options_ttl)
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.RLock()
        self._errors: dict[str, dict[str, Any]] = {}
        self._yf_opener: urllib.request.OpenerDirector | None = None
        self._yf_crumb = ""
        self._yf_crumb_at = 0.0

    # ------------------------------------------------------------------ transport/cache
    def _mark_error(self, provider: str, message: str) -> None:
        with self._lock:
            self._errors[provider] = {"error": str(message)[:300], "ts": utc_now_ms()}

    def _mark_ok(self, provider: str) -> None:
        with self._lock:
            self._errors.pop(provider, None)

    def _cached(self, key: str, ttl: float, loader: Callable[[], Any], provider: str) -> Any:
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and now - hit[0] < ttl:
                return copy.deepcopy(hit[1])
        try:
            value = loader()
        except Exception as exc:
            self._mark_error(provider, f"{type(exc).__name__}: {exc}")
            raise
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
        self._mark_ok(provider)
        return copy.deepcopy(value)

    def _fetch_json(self, url: str, *, headers: dict[str, str] | None = None, timeout: float | None = None) -> Any:
        hdrs = dict(BASE_HEADERS)
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        host = urllib.parse.urlparse(url).netloc
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310 - fixed public hosts
                raw = resp.read(30_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise PublicDataError(f"HTTP {int(exc.code)} from {host}") from exc
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if exc.reason else "URLError"
            raise PublicDataError(f"network error ({reason}) from {host}") from exc
        except Exception as exc:  # noqa: BLE001 - keep error text short and safe
            raise PublicDataError(f"{type(exc).__name__} calling {host}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PublicDataError(f"non-JSON response from {host}") from exc

    def _fetch_text(
        self, url: str, *, headers: dict[str, str] | None = None, timeout: float | None = None
    ) -> str:
        hdrs = dict(BASE_HEADERS)
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, headers=hdrs, method="GET")
        host = urllib.parse.urlparse(url).netloc
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310 - fixed public hosts
                return resp.read(8_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise PublicDataError(f"HTTP {int(exc.code)} from {host}") from exc
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if exc.reason else "URLError"
            raise PublicDataError(f"network error ({reason}) from {host}") from exc
        except Exception as exc:  # noqa: BLE001 - keep error text short and safe
            raise PublicDataError(f"{type(exc).__name__} calling {host}") from exc

    # ------------------------------------------------------------------ US listings/universe
    def us_listed_symbols(self) -> list[dict[str, Any]]:
        """All active US-listed stocks and ETFs from Nasdaq Trader's public symbol directory.

        Cached for 24 hours. Falls back to the smaller liquid list only if both directory files fail.
        """
        def load() -> list[dict[str, Any]]:
            sources = (
                (NASDAQ_TRADED_URL, _parse_nasdaq_directory),
                (OTHER_LISTED_URL, _parse_otherlisted_directory),
            )
            errors: list[str] = []
            rows: list[dict[str, Any]] = []
            for url, parser in sources:
                try:
                    text = self._fetch_text(url, headers={"Accept": "text/plain,*/*"}, timeout=max(float(self.timeout), 20.0))
                except PublicDataError as exc:
                    errors.append(str(exc)[:120])
                    continue
                rows.extend(parser(text))
            if not rows:
                raise PublicDataError("US listing directory unavailable: " + ("; ".join(errors) or "empty response"))
            deduped: dict[str, dict[str, Any]] = {}
            for row in rows:
                sym = row["symbol"]
                if sym not in deduped or (deduped[sym].get("name") == sym and row.get("name")):
                    deduped[sym] = row
            return sorted(deduped.values(), key=lambda r: r["symbol"])

        return self._cached("us:listed:directory", 86_400.0, load, "nasdaq_directory")

    def _us_listed_safe(self) -> list[dict[str, Any]]:
        try:
            return self.us_listed_symbols()
        except PublicDataError:
            return []

    def _screener_rows(self) -> list[dict[str, Any]]:
        """Top US movers/actives from Yahoo predefined screeners (cached 10 minutes)."""
        def load() -> list[dict[str, Any]]:
            rows: list[dict[str, Any]] = []
            seen: set[str] = set()
            for scr_id, count in (("most_actives", 25), ("day_gainers", 12), ("day_losers", 12)):
                query = urllib.parse.urlencode({"formatted": "false", "scrIds": scr_id, "count": count})
                try:
                    payload = self._fetch_json(f"{YAHOO_BASE}/v1/finance/screener/predefined/saved?{query}", timeout=min(float(self.timeout), 8.0))
                except PublicDataError:
                    continue
                finance = payload.get("finance") if isinstance(payload, dict) else None
                results = finance.get("result") if isinstance(finance, dict) else None
                node = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else {}
                for item in node.get("quotes") or []:
                    if not isinstance(item, dict):
                        continue
                    sym = str(item.get("symbol") or "").strip().upper()
                    qtype = str(item.get("quoteType") or "").strip().upper()
                    exchange = str(item.get("exchange") or "").strip().upper()
                    if qtype not in {"EQUITY", "ETF"} or not STOCK_SYMBOL_RE.fullmatch(sym):
                        continue
                    if exchange and exchange not in US_EXCHANGE_CODES:
                        continue
                    if sym in seen:
                        continue
                    seen.add(sym)
                    rows.append({
                        "symbol": sym, "name": str(item.get("longName") or item.get("shortName") or sym)[:120],
                        "asset_class": "etf" if qtype == "ETF" else "stock", "exchange": "yahoo_screener",
                    })
            return rows

        try:
            return self._cached("yahoo:us_screeners", 600.0, load, "yahoo_screeners")
        except PublicDataError:
            return []

    def top_stock_universe(self, limit: int = 40) -> list[Instrument]:
        """Broad default US stock/ETF scan universe: core names plus top movers, then liquid fallback."""
        cap = max(1, min(int(limit), 120))
        ordered: list[Instrument] = []
        seen: set[str] = set()

        def add(symbol: str, cls: str, name: str, exchange: str) -> None:
            sym = str(symbol or "").strip().upper()
            if not sym or sym in seen or len(ordered) >= cap or not STOCK_SYMBOL_RE.fullmatch(sym):
                return
            seen.add(sym)
            ordered.append(Instrument(sym, cls if cls in {"stock", "etf"} else "stock", name or sym, sym, exchange))

        for inst in STOCK_INSTRUMENTS:
            add(inst.symbol, inst.asset_class, inst.name, inst.exchange)
        add("SPCX", "stock", "Space Exploration Technologies", "yahoo")
        for row in self._screener_rows():
            add(str(row.get("symbol") or ""), str(row.get("asset_class") or "stock"), str(row.get("name") or ""), "yahoo_screener")
        for inst in liquid_stock_instruments():
            add(inst.symbol, inst.asset_class, inst.name, inst.exchange)
        for row in self._us_listed_safe():
            if len(ordered) >= cap:
                break
            add(str(row.get("symbol") or ""), str(row.get("asset_class") or "stock"), str(row.get("name") or ""), "nasdaq_directory")
        return ordered[:cap]

    # ------------------------------------------------------------------ OKX
    def _okx(self, path: str) -> list[Any]:
        payload = self._fetch_json(OKX_BASE + path)
        if not isinstance(payload, dict) or str(payload.get("code")) != "0":
            msg = payload.get("msg") if isinstance(payload, dict) else "invalid response"
            raise PublicDataError(f"OKX API error: {str(msg)[:160]}")
        data = payload.get("data")
        if not isinstance(data, list):
            raise PublicDataError("OKX API returned no data list")
        return data

    def crypto_tickers_map(self) -> dict[str, dict[str, Any]]:
        """All curated crypto spot quotes from one OKX tickers request."""
        def load() -> dict[str, dict[str, Any]]:
            rows = self._okx("/api/v5/market/tickers?instType=SPOT")
            out: dict[str, dict[str, Any]] = {}
            for row in rows:
                inst = str(row.get("instId") or "")
                if not inst.endswith("-USDT"):
                    continue
                symbol = inst.replace("-", "/")
                meta = CRYPTO_BY_SYMBOL.get(symbol)
                if meta is None:
                    continue
                last = _num(row.get("last"))
                open24 = _num(row.get("open24h"))
                bid, ask = _num(row.get("bidPx")), _num(row.get("askPx"))
                ts = _num(row.get("ts"))
                out[symbol] = {
                    "symbol": symbol,
                    "asset_class": "crypto",
                    "name": meta.name,
                    "exchange": "OKX",
                    "price": last,
                    "bid": bid,
                    "ask": ask,
                    "change_pct": (last / open24 - 1.0) if last and open24 else None,
                    "volume": _num(row.get("vol24h")),
                    "quote_volume": _num(row.get("volCcy24h")),
                    "day_high": _num(row.get("high24h")),
                    "day_low": _num(row.get("low24h")),
                    "ts": int(ts) if ts is not None else utc_now_ms(),
                    "source": "okx",
                    "delayed": False,
                }
            return out

        return self._cached("okx:spot_tickers", self.quote_ttl, load, "okx")

    def crypto_quotes(self) -> list[dict[str, Any]]:
        tickers = self.crypto_tickers_map()
        return [copy.deepcopy(tickers[i.symbol]) for i in CRYPTO_INSTRUMENTS if i.symbol in tickers]

    def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict[str, Any]]:
        normalized = normalize_crypto_symbol(symbol)
        meta = CRYPTO_BY_SYMBOL.get(normalized)
        if meta is None:
            raise PublicDataError(f"unsupported crypto symbol: {symbol}")
        tf = timeframe if timeframe in OKX_BARS else "1h"
        bar = OKX_BARS[tf]
        ttl = 45.0 if tf in {"15m", "1h"} else 180.0
        path = f"/api/v5/market/candles?instId={meta.provider_symbol}&bar={bar}&limit=300"

        def load() -> list[dict[str, Any]]:
            rows = self._okx(path)
            bars: list[dict[str, Any]] = []
            for row in reversed(rows):
                if not isinstance(row, list) or len(row) < 6:
                    continue
                if len(row) > 8 and str(row[8]) not in {"1"}:  # closed candles only
                    continue
                ts = _num(row[0])
                o, h, l, c = _num(row[1]), _num(row[2]), _num(row[3]), _num(row[4])
                if None in (ts, o, h, l, c) or c <= 0:
                    continue
                vol = _num(row[5]) or 0.0
                qv = _num(row[7]) if len(row) > 7 else None
                if qv is None or qv <= 0:
                    qv = _num(row[6]) if len(row) > 6 else None
                if qv is None or qv <= 0:
                    qv = c * vol
                bars.append(
                    {
                        "ts": int(ts), "open": o, "high": h, "low": l, "close": c,
                        "volume": vol, "quote_volume": qv,
                    }
                )
            if not bars:
                raise PublicDataError(f"no closed OKX candles for {normalized}")
            return bars

        return self._cached(f"okx:candles:{meta.provider_symbol}:{bar}", ttl, load, "okx")

    def crypto_quote(self, symbol: str) -> dict[str, Any]:
        normalized = normalize_crypto_symbol(symbol)
        tickers = self.crypto_tickers_map()
        quote = tickers.get(normalized)
        if quote is None:
            raise PublicDataError(f"no public OKX quote for {symbol}")
        return quote

    def option_summary(self, asset_class: str, underlying: str, expiration: str | None = None) -> dict[str, Any]:
        cls = (asset_class or "").lower()
        sym = str(underlying or "").upper()
        if cls.startswith("crypto") or sym.endswith("-USD"):
            return self.crypto_option_summary(sym, expiration)
        return self.stock_option_summary(sym, expiration)

    def crypto_option_summary(self, underlying: str, expiration: str | None = None) -> dict[str, Any]:
        sym = str(underlying or "").upper()
        def load_ints() -> list[Any]:
            return self._okx(f"/api/v5/public/instruments?instType=OPTION&uly={urllib.parse.quote(sym)}")

        def load_tickers() -> list[Any]:
            return self._okx(f"/api/v5/market/tickers?instType=OPTION&uly={urllib.parse.quote(sym)}")

        def load_summary() -> list[Any]:
            return self._okx(f"/api/v5/public/opt-summary?uly={urllib.parse.quote(sym)}")

        try:
            instruments = self._cached(f"okx:opt_inst:{sym}", 120.0, load_ints, "okx")
            tickers = self._cached(f"okx:opt_tick:{sym}", 20.0, load_tickers, "okx")
            summaries = self._cached(f"okx:opt_sum:{sym}", 30.0, load_summary, "okx")
            spot = self._crypto_index_price(sym)
        except PublicDataError as exc:
            return summarize_crypto_chain(sym, [], [], [], spot=None) | {"error": str(exc)}
        return summarize_crypto_chain(sym, instruments, tickers, summaries, spot=spot, expiration=expiration)

    def _crypto_index_price(self, underlying: str) -> float | None:
        def load() -> float | None:
            rows = self._okx(f"/api/v5/market/index-tickers?instId={urllib.parse.quote(underlying)}")
            return _num(rows[0].get("idxPx")) if rows and isinstance(rows[0], dict) else None

        try:
            return self._cached(f"okx:index:{underlying}", 10.0, load, "okx")
        except PublicDataError:
            return None

    # ------------------------------------------------------------------ stocks/ETFs
    def _yahoo_chart(self, symbol: str, range_: str, interval: str) -> dict[str, Any]:
        sym = str(symbol or "").upper()
        query = urllib.parse.urlencode({"range": range_, "interval": interval, "includePrePost": "false"})
        url = f"{YAHOO_BASE}/v8/finance/chart/{urllib.parse.quote(sym)}?{query}"

        def load() -> dict[str, Any]:
            payload = self._fetch_json(url)
            if not isinstance(payload, dict) or not payload.get("chart"):
                raise PublicDataError("unexpected Yahoo chart response")
            result = payload["chart"].get("result") or []
            if not result:
                err = (payload["chart"].get("error") or {}).get("description") or "symbol not found"
                raise PublicDataError(f"Yahoo chart error: {str(err)[:160]}")
            node = result[0]
            meta = node.get("meta") or {}
            stamps = node.get("timestamp") or []
            quote = ((node.get("indicators") or {}).get("quote") or [{}])[0]
            opens = quote.get("open") or []
            highs = quote.get("high") or []
            lows = quote.get("low") or []
            closes = quote.get("close") or []
            volumes = quote.get("volume") or []
            bars: list[dict[str, Any]] = []
            for i, ts_s in enumerate(stamps):
                c = _num(closes[i]) if i < len(closes) else None
                if c is None or c <= 0:
                    continue
                o = _num(opens[i]) if i < len(opens) else c
                h = _num(highs[i]) if i < len(highs) else None
                l = _num(lows[i]) if i < len(lows) else None
                o = o if o is not None and o > 0 else c
                h = h if h is not None and h > 0 else max(o, c)
                l = l if l is not None and l > 0 else min(o, c)
                v = _num(volumes[i]) if i < len(volumes) else 0.0
                v = v or 0.0
                bars.append(
                    {
                        "ts": int(float(ts_s) * 1000), "open": o, "high": h, "low": l, "close": c,
                        "volume": v, "quote_volume": c * v,
                    }
                )
            if not bars:
                raise PublicDataError(f"no Yahoo chart bars for {sym}")
            return {"meta": meta, "bars": bars}

        return self._cached(f"yahoo:chart:{sym}:{range_}:{interval}", self.chart_ttl, load, "yahoo")

    def _stock_quote_from_marketdata(self, symbol: str) -> dict[str, Any] | None:
        name = STOCK_BY_SYMBOL[symbol].name if symbol in STOCK_BY_SYMBOL else symbol
        payload = self._fetch_json(f"{MARKETDATA_BASE}/v1/stocks/quotes/{urllib.parse.quote(symbol)}/")
        if not isinstance(payload, dict) or payload.get("s") != "ok":
            return None
        last = _num(_first(payload.get("last")))
        mid = _num(_first(payload.get("mid")))
        bid, ask = _num(_first(payload.get("bid"))), _num(_first(payload.get("ask")))
        price = last if last is not None and last > 0 else mid
        if price is None or price <= 0:
            return None
        updated = _num(_first(payload.get("updated")))
        ts = int(updated * 1000) if updated is not None and updated < 1e11 else int(updated or utc_now_ms())
        change_pct = _num(_first(payload.get("changepct")))
        change = _num(_first(payload.get("change")))
        return {
            "symbol": symbol,
            "asset_class": STOCK_BY_SYMBOL[symbol].asset_class if symbol in STOCK_BY_SYMBOL else "stock",
            "name": name,
            "exchange": "US",
            "price": price,
            "bid": bid,
            "ask": ask,
            "change_pct": change_pct,
            "volume": _num(_first(payload.get("volume"))),
            "quote_volume": None,
            "day_high": None,
            "day_low": None,
            "prev_close": (price - change) if change is not None else None,
            "ts": ts,
            "source": "marketdata.app",
            "delayed": True,
        }

    def _stock_quote_from_yahoo(self, symbol: str) -> dict[str, Any]:
        chart = self._yahoo_chart(symbol, "6mo", "1d")
        meta = chart["meta"]
        bars = chart["bars"]
        price = _num(meta.get("regularMarketPrice")) or float(bars[-1]["close"])
        prev = _num(meta.get("previousClose")) or float(bars[-2]["close"]) if len(bars) >= 2 else None
        change_pct = _num(meta.get("regularMarketChangePercent"))
        if change_pct is not None:
            change_pct = change_pct / 100.0
        elif prev:
            change_pct = price / prev - 1.0
        market_ts = _num(meta.get("regularMarketTime"))
        name = meta.get("longName") or meta.get("shortName") or symbol
        return {
            "symbol": symbol,
            "asset_class": STOCK_BY_SYMBOL[symbol].asset_class if symbol in STOCK_BY_SYMBOL else "stock",
            "name": str(name),
            "exchange": meta.get("fullExchangeName") or meta.get("exchangeName") or "US",
            "price": price,
            "bid": None,
            "ask": None,
            "change_pct": change_pct,
            "volume": _num(meta.get("regularMarketVolume")),
            "quote_volume": None,
            "day_high": _num(meta.get("regularMarketDayHigh")),
            "day_low": _num(meta.get("regularMarketDayLow")),
            "prev_close": prev,
            "ts": int(market_ts * 1000) if market_ts is not None else int(bars[-1]["ts"]),
            "source": "yahoo_finance",
            "delayed": False,
        }

    def stock_quote(self, symbol: str) -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            raise PublicDataError(f"invalid stock symbol: {symbol!r}")

        def load() -> dict[str, Any]:
            md_error: Exception | None = None
            try:
                quote = self._stock_quote_from_marketdata(sym)
                if quote is not None:
                    return quote
            except PublicDataError as exc:
                md_error = exc
            try:
                return self._stock_quote_from_yahoo(sym)
            except PublicDataError as exc:
                if md_error is not None:
                    raise PublicDataError(f"stock quote unavailable ({md_error}; fallback {exc})") from exc
                raise

        return self._cached(f"stock:quote:{sym}", self.quote_ttl, load, "stocks")

    def stock_quotes(self, symbols: list[str] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        wanted = [s.upper() for s in (symbols or [i.symbol for i in STOCK_INSTRUMENTS])]
        quotes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(wanted)))) as pool:
            futures = {pool.submit(self.stock_quote, sym): sym for sym in wanted}
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    quotes.append(fut.result())
                except Exception as exc:  # noqa: BLE001 - report per-symbol error
                    errors.append({"symbol": sym, "error": str(exc)[:200]})
        order = {sym: i for i, sym in enumerate(wanted)}
        quotes.sort(key=lambda q: order.get(q["symbol"], 999))
        errors.sort(key=lambda e: order.get(e["symbol"], 999))
        return quotes, errors

    def stock_candles(self, symbol: str, timeframe: str = "1d") -> list[dict[str, Any]]:
        sym = str(symbol or "").strip().upper()
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            raise PublicDataError(f"invalid stock symbol: {symbol!r}")
        tf = timeframe if timeframe in STOCK_TIMEFRAMES else "1d"
        range_, interval = STOCK_TIMEFRAMES[tf]
        ttl = 60.0 if tf in {"15m", "1h"} else 300.0

        def load() -> list[dict[str, Any]]:
            try:
                chart = self._yahoo_chart(sym, range_, interval)
                return chart["bars"]
            except PublicDataError:
                # Fallback: MarketData.app daily candles.
                payload = self._fetch_json(
                    f"{MARKETDATA_BASE}/v1/stocks/candles/D/{urllib.parse.quote(sym)}/?countback=180"
                )
                if not isinstance(payload, dict) or payload.get("s") != "ok":
                    raise PublicDataError(f"no stock candles for {sym}")
                stamps = payload.get("t") or []
                opens, highs, lows, closes, volumes = (
                    payload.get("o") or [], payload.get("h") or [], payload.get("l") or [],
                    payload.get("c") or [], payload.get("v") or [],
                )
                bars: list[dict[str, Any]] = []
                for i, ts_s in enumerate(stamps):
                    if i >= len(closes):
                        continue
                    c = _num(closes[i])
                    if c is None or c <= 0:
                        continue
                    o = _num(opens[i]) if i < len(opens) else c
                    h = _num(highs[i]) if i < len(highs) else max(c, o or c)
                    l = _num(lows[i]) if i < len(lows) else min(c, o or c)
                    v = _num(volumes[i]) if i < len(volumes) else 0.0
                    v = v or 0.0
                    bars.append(
                        {
                            "ts": int(float(ts_s) * 1000), "open": o if o else c,
                            "high": h if h else max(c, o or c), "low": l if l else min(c, o or c),
                            "close": c, "volume": v, "quote_volume": c * v,
                        }
                    )
                if not bars:
                    raise PublicDataError(f"no fallback stock candles for {sym}")
                return bars

        return self._cached(f"stock:candles:{sym}:{tf}", ttl, load, "stocks")

    def stock_candle_source(self, symbol: str, timeframe: str = "1d") -> str:
        return "yahoo_finance"

    # ------------------------------------------------------------------ options
    def stock_option_expirations(self, symbol: str) -> list[str]:
        sym = str(symbol or "").strip().upper()
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            raise PublicDataError(f"invalid stock symbol: {symbol!r}")

        def load() -> list[str]:
            payload = self._fetch_json(f"{MARKETDATA_BASE}/v1/options/expirations/{urllib.parse.quote(sym)}/")
            if not isinstance(payload, dict) or payload.get("s") != "ok":
                return []
            return [str(x) for x in (payload.get("expirations") or [])]

        try:
            return self._cached(f"md:opt_exp:{sym}", 3600.0, load, "marketdata.app")
        except PublicDataError as exc:
            md_error = str(exc)
            try:
                out = self._yahoo_option_expirations(sym)
                self._mark_ok("marketdata.app")
                return out
            except PublicDataError:
                self._mark_error("marketdata.app", md_error)
                return []

    def _yahoo_option_expirations(self, symbol: str) -> list[str]:
        sym = str(symbol or "").strip().upper()

        def load() -> list[str]:
            path = f"/v7/finance/options/{urllib.parse.quote(sym)}"
            base_payload = self._yahoo_options_get(path)
            chain_root = base_payload.get("optionChain") if isinstance(base_payload, dict) else None
            result = (chain_root.get("result") or [None])[0] if isinstance(chain_root, dict) else None
            if not isinstance(result, dict):
                raise PublicDataError("Yahoo options: no chain returned")
            out: list[str] = []
            for ts in (result.get("expirationDates") or []):
                num_ts = _num(ts)
                if num_ts is None:
                    continue
                out.append(_dt.datetime.fromtimestamp(int(num_ts), tz=_dt.timezone.utc).date().isoformat())
            return sorted(set(out))

        return self._cached(f"yf:opt_exp:{sym}", 3600.0, load, "yahoo")

    def stock_option_summary(self, symbol: str, expiration: str | None = None) -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        exp = str(expiration) if expiration else None
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            return summarize_stock_chain(sym, {}, source="marketdata.app") | {"error": f"invalid stock symbol: {symbol!r}"}

        def load() -> dict[str, Any]:
            url = f"{MARKETDATA_BASE}/v1/options/chain/{urllib.parse.quote(sym)}/"
            if exp:
                url += "?" + urllib.parse.urlencode({"expiration": exp})
            payload = self._fetch_json(url)
            exps = self.stock_option_expirations(sym)
            return summarize_stock_chain(sym, payload if isinstance(payload, dict) else {}, expirations=exps)

        try:
            return self._cached(f"md:opt_chain:{sym}:{exp or 'nearest'}", self.options_ttl, load, "marketdata.app")
        except PublicDataError as exc:
            md_error = str(exc)
            try:
                out = self._stock_option_summary_yahoo(sym, exp)
                self._mark_ok("marketdata.app")
                return out
            except PublicDataError as yexc:
                self._mark_error("marketdata.app", md_error)
                return summarize_stock_chain(sym, {}, source="marketdata.app") | {
                    "error": f"MarketData.app: {md_error}; Yahoo fallback: {yexc}"[:300]
                }

    # ------------------------------------------------------------------ Yahoo options fallback
    def _yahoo_options_crumb(self) -> tuple[urllib.request.OpenerDirector, str]:
        with self._lock:
            fresh = bool(self._yf_opener is not None and self._yf_crumb and time.monotonic() - self._yf_crumb_at < 1800.0)
            if fresh:
                return self._yf_opener, self._yf_crumb  # type: ignore[return-value]
            jar = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            try:
                with opener.open(urllib.request.Request("https://fc.yahoo.com", headers=BASE_HEADERS), timeout=self.timeout):
                    pass
            except urllib.error.HTTPError:
                pass  # fc.yahoo.com answers 404 and still sets the session cookie
            except Exception as exc:  # noqa: BLE001 - keep error text short and safe
                raise PublicDataError("Yahoo options session unavailable") from exc
            try:
                req = urllib.request.Request(YAHOO_BASE + "/v1/test/getcrumb", headers=BASE_HEADERS)
                with opener.open(req, timeout=self.timeout) as resp:
                    crumb = resp.read(200).decode("utf-8", errors="replace").strip()
            except urllib.error.HTTPError as exc:
                raise PublicDataError(f"HTTP {int(exc.code)} from query1.finance.yahoo.com") from exc
            except Exception as exc:  # noqa: BLE001
                raise PublicDataError("Yahoo options session unavailable") from exc
            if not crumb or len(crumb) > 32 or "<" in crumb:
                raise PublicDataError("Yahoo options session unavailable")
            self._yf_opener = opener
            self._yf_crumb = crumb
            self._yf_crumb_at = time.monotonic()
            return opener, crumb

    def _yahoo_options_get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        opener, crumb = self._yahoo_options_crumb()
        query = dict(params or {})
        query["crumb"] = crumb
        url = f"{YAHOO_BASE}{path}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, headers=BASE_HEADERS)
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read(8_000_000).decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if int(exc.code) in (401, 403):
                with self._lock:
                    self._yf_crumb = ""
            raise PublicDataError(f"HTTP {int(exc.code)} from query1.finance.yahoo.com") from exc
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if exc.reason else "URLError"
            raise PublicDataError(f"network error ({reason}) from query1.finance.yahoo.com") from exc
        except Exception as exc:  # noqa: BLE001
            raise PublicDataError(f"{type(exc).__name__} calling query1.finance.yahoo.com") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PublicDataError("non-JSON response from query1.finance.yahoo.com") from exc

    def _stock_option_summary_yahoo(self, symbol: str, expiration: str | None) -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        exp = str(expiration) if expiration else None

        def load() -> dict[str, Any]:
            path = f"/v7/finance/options/{urllib.parse.quote(sym)}"
            base_payload = self._yahoo_options_get(path)
            chain_root = base_payload.get("optionChain") if isinstance(base_payload, dict) else None
            results = chain_root.get("result") if isinstance(chain_root, dict) else None
            result = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
            if result is None:
                err = ""
                if isinstance(chain_root, dict) and isinstance(chain_root.get("error"), dict):
                    err = str(chain_root["error"].get("description") or "")[:120]
                raise PublicDataError("Yahoo options: " + (err or "no chain returned"))
            exp_ts_all = [int(x) for x in (result.get("expirationDates") or []) if _num(x)]
            entries = [o for o in (result.get("options") or []) if isinstance(o, dict)]
            payload = base_payload
            if exp and exp_ts_all:
                try:
                    wanted = int(
                        _dt.datetime.strptime(exp, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp()
                    )
                except ValueError:
                    wanted = None
                if wanted is not None:
                    target = min(exp_ts_all, key=lambda ts: abs(ts - wanted))
                    if not any(int(_num(o.get("expirationDate")) or 0) == target for o in entries):
                        payload = self._yahoo_options_get(path, params={"date": int(target)})
            summary = summarize_yahoo_stock_chain(sym, payload, expiration=exp)
            if summary.get("error"):
                raise PublicDataError("Yahoo options: " + str(summary["error"])[:160])
            return summary

        return self._cached(f"yf:opt_chain:{sym}:{exp or 'nearest'}", self.options_ttl, load, "yahoo")

    # ------------------------------------------------------------------ shared helpers
    # ------------------------------------------------------------------ Coinbase multi-venue
    def coinbase_tickers_map(
        self, symbols: list[str] | None = None
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
        """Coinbase Exchange public US spot tickers for curated crypto symbols."""
        wanted = [i.symbol for i in CRYPTO_INSTRUMENTS if symbols is None or i.symbol in symbols]
        out: dict[str, dict[str, Any]] = {}
        errors: list[dict[str, Any]] = []

        def load_one(symbol: str) -> dict[str, Any]:
            meta = CRYPTO_BY_SYMBOL[symbol]
            product = f"{symbol.split('/', 1)[0]}-USD"

            def load() -> dict[str, Any]:
                payload = self._fetch_json(
                    f"{COINBASE_BASE}/products/{product}/ticker", timeout=min(float(self.timeout), 8.0)
                )
                if not isinstance(payload, dict):
                    raise PublicDataError(f"invalid Coinbase ticker for {product}")
                bid, ask, price = _num(payload.get("bid")), _num(payload.get("ask")), _num(payload.get("price"))
                if price is None or price <= 0:
                    raise PublicDataError(f"no Coinbase price for {product}")
                ts = utc_now_ms()
                raw_ts = payload.get("time")
                if isinstance(raw_ts, str):
                    try:
                        ts = int(_dt.datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp() * 1000)
                    except ValueError:
                        pass
                return {
                    "symbol": symbol, "asset_class": "crypto", "name": meta.name, "exchange": "Coinbase",
                    "price": price, "bid": bid, "ask": ask, "volume": _num(payload.get("volume")),
                    "ts": ts, "source": "coinbase", "delayed": False, "product": product,
                }

            return self._cached(f"coinbase:ticker:{product}", self.quote_ttl, load, "coinbase")

        if not wanted:
            return out, errors
        with ThreadPoolExecutor(max_workers=min(6, len(wanted))) as pool:
            futures = {pool.submit(load_one, symbol): symbol for symbol in wanted}
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    out[sym] = fut.result()
                except Exception as exc:  # noqa: BLE001 - one venue error must not hide other symbols
                    errors.append({"symbol": sym, "source": "coinbase", "error": str(exc)[:200]})
        return {sym: out[sym] for sym in wanted if sym in out}, errors

    def venues(self, symbols: list[str] | None = None) -> dict[str, Any]:
        """Compare OKX (USDT) and Coinbase (USD) top-of-book for curated crypto."""
        wanted = [i for i in CRYPTO_INSTRUMENTS if symbols is None or i.symbol in symbols]
        errors: list[dict[str, Any]] = []
        okx_map: dict[str, dict[str, Any]] = {}
        try:
            okx_map = self.crypto_tickers_map()
        except Exception as exc:  # noqa: BLE001 - keep the second venue visible
            errors.append({"symbol": "*", "source": "okx", "error": str(exc)[:200]})
        cb_map, cb_errors = self.coinbase_tickers_map([i.symbol for i in wanted])
        errors.extend(cb_errors)

        def _mid(q: dict[str, Any] | None) -> float | None:
            if not q:
                return None
            bid, ask, price = _num(q.get("bid")), _num(q.get("ask")), _num(q.get("price"))
            if bid is not None and ask is not None and bid > 0 and ask >= bid:
                return 0.5 * (bid + ask)
            return price if price is not None and price > 0 else None

        def _spread(q: dict[str, Any] | None) -> float | None:
            if not q:
                return None
            bid, ask, mid = _num(q.get("bid")), _num(q.get("ask")), _mid(q)
            if bid is None or ask is None or ask < bid or mid is None or mid <= 0:
                return None
            return round((ask - bid) / mid * 10_000.0, 2)

        rows: list[dict[str, Any]] = []
        for inst in wanted:
            okx = okx_map.get(inst.symbol)
            cb = cb_map.get(inst.symbol)
            okx_mid, cb_mid = _mid(okx), _mid(cb)
            gap = ((okx_mid - cb_mid) / cb_mid * 10_000.0) if (okx_mid and cb_mid and cb_mid > 0) else None
            asks: dict[str, float] = {}
            bids: dict[str, float] = {}
            for name, q in (("okx", okx), ("coinbase", cb)):
                if not q:
                    continue
                ask, bid = _num(q.get("ask")), _num(q.get("bid"))
                if ask is not None and ask > 0:
                    asks[name] = ask
                if bid is not None and bid > 0:
                    bids[name] = bid
            o_side = okx or {}
            c_side = cb or {}
            rows.append({
                "symbol": inst.symbol, "name": inst.name,
                "okx": ({"price": _num(o_side.get("price")), "bid": _num(o_side.get("bid")), "ask": _num(o_side.get("ask")), "spread_bps": _spread(okx)} if okx else None),
                "coinbase": ({"price": _num(c_side.get("price")), "bid": _num(c_side.get("bid")), "ask": _num(c_side.get("ask")), "spread_bps": _spread(cb)} if cb else None),
                "cross_gap_bps": round(gap, 2) if gap is not None else None,
                "cheaper_to_buy": min(asks, key=asks.get) if asks else None,
                "better_to_sell": max(bids, key=bids.get) if bids else None,
                "ok": bool(okx or cb),
            })
        return {
            "rows": rows, "errors": errors, "venues": ["okx", "coinbase"], "as_of": utc_now_ms(),
            "note": (
                "OKX spot pairs are USDT and Coinbase pairs are USD. The cross-venue gap includes the "
                "USDT/USD basis. Top-of-book comparison only; descriptive, not advice."
            ),
        }

    # ------------------------------------------------------------------ SEC EDGAR company insight
    def _sec_tickers(self) -> dict[str, dict[str, Any]]:
        def load() -> dict[str, dict[str, Any]]:
            payload = self._fetch_json(
                "https://www.sec.gov/files/company_tickers.json",
                headers={"User-Agent": SEC_UA, "Accept": "application/json"}, timeout=15.0,
            )
            items = payload.values() if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
            out: dict[str, dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                ticker = str(item.get("ticker") or "").strip().upper()
                cik = item.get("cik_str")
                if ticker and cik is not None:
                    try:
                        out[ticker] = {"cik": int(cik), "title": str(item.get("title") or ticker)}
                    except (TypeError, ValueError):
                        continue
            return out

        return self._cached("sec:company_tickers", 86_400.0, load, "sec_edgar")

    def _sec_fundamentals(self, cik10: str) -> list[dict[str, Any]]:
        def load() -> Any:
            return self._fetch_json(
                f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json",
                headers={"User-Agent": SEC_UA, "Accept": "application/json"}, timeout=12.0,
            )

        try:
            facts = self._cached(f"sec:facts:{cik10}", 3600.0, load, "sec_edgar")
        except Exception:  # noqa: BLE001 - fundamentals are best-effort; filings still return
            return []
        gaap = ((facts.get("facts") or {}).get("us-gaap") or {}) if isinstance(facts, dict) else {}
        wanted = (
            ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenue"),
            ("Revenues", "Revenues"),
            ("NetIncomeLoss", "Net income"),
            ("EarningsPerShareDiluted", "Diluted EPS"),
            ("Assets", "Total assets"),
            ("Liabilities", "Total liabilities"),
            ("CashAndCashEquivalentsAtCarryingValue", "Cash and equivalents"),
        )
        out: list[dict[str, Any]] = []
        revenue_seen = False
        for concept, label in wanted:
            if concept in {"RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"}:
                if revenue_seen:
                    continue
            entry = gaap.get(concept)
            if not isinstance(entry, dict):
                continue
            units = entry.get("units") or {}
            if not isinstance(units, dict) or not units:
                continue
            unit = "USD/shares" if "USD/shares" in units else ("USD" if "USD" in units else next(iter(units), None))
            rows = units.get(unit) if unit else None
            if not isinstance(rows, list):
                continue
            vals = [
                r for r in rows
                if isinstance(r, dict) and r.get("val") is not None and r.get("end")
                and str(r.get("form") or "").upper() in {"10-K", "10-Q", "20-F", "40-F", "6-K"}
            ]
            vals.sort(key=lambda r: (str(r.get("end") or ""), str(r.get("filed") or "")))
            seen: set[tuple[str, str, str]] = set()
            picked: list[dict[str, Any]] = []
            for r in reversed(vals):
                key = (str(r.get("end")), str(r.get("form")), str(r.get("fp") or ""))
                if key in seen:
                    continue
                seen.add(key)
                picked.append({
                    "end": r.get("end"), "val": _num(r.get("val")), "form": r.get("form"),
                    "fy": r.get("fy"), "fp": r.get("fp"), "filed": r.get("filed"),
                })
                if len(picked) >= 4:
                    break
            if picked:
                out.append({"concept": concept, "label": label, "unit": unit, "values": picked})
                if concept in {"RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"}:
                    revenue_seen = True
        return out

    def company_insight(self, symbol: str) -> dict[str, Any]:
        """Public SEC EDGAR company profile, recent filings, and key XBRL fundamentals."""
        sym = str(symbol or "").strip().upper()
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            raise PublicDataError(f"invalid US ticker: {symbol!r}")
        try:
            tickers = self._sec_tickers()
        except PublicDataError as exc:
            return {"symbol": sym, "available": False, "reason": f"SEC ticker map unavailable: {exc}", "source": "sec.gov EDGAR"}
        match = tickers.get(sym) or tickers.get(sym.replace(".", "-")) or tickers.get(sym.replace("-", "."))
        if not match:
            return {
                "symbol": sym, "available": False,
                "reason": f"{sym} has no SEC EDGAR company ticker match (ETFs and some foreign issuers are not mapped).",
                "source": "sec.gov EDGAR",
            }
        cik = int(match["cik"])
        cik10 = f"{cik:010d}"

        def load_sub() -> Any:
            return self._fetch_json(
                f"https://data.sec.gov/submissions/CIK{cik10}.json",
                headers={"User-Agent": SEC_UA, "Accept": "application/json"}, timeout=12.0,
            )

        try:
            sub = self._cached(f"sec:submissions:{cik10}", 1800.0, load_sub, "sec_edgar")
        except PublicDataError as exc:
            return {
                "symbol": sym, "available": False, "reason": f"SEC submissions unavailable: {exc}",
                "cik": cik10, "name": match["title"], "source": "sec.gov EDGAR",
            }
        recent = ((sub.get("filings") or {}).get("recent") or {}) if isinstance(sub, dict) else {}
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        reports = recent.get("reportDate") or []
        accs = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []
        filings_all: list[dict[str, Any]] = []
        for i in range(min(len(forms), 80)):
            form = str(forms[i] or "").strip()
            acc = str(accs[i] or "").strip() if i < len(accs) else ""
            if not form or not acc:
                continue
            doc = str(docs[i] or "").strip() if i < len(docs) else ""
            accession = acc.replace("-", "")
            base_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/"
            filings_all.append({
                "form": form,
                "filing_date": dates[i] if i < len(dates) else None,
                "report_date": reports[i] if i < len(reports) else None,
                "accession": acc,
                "document": doc or None,
                "url": base_url + doc if doc else base_url,
            })
            if len(filings_all) >= 60:
                break
        periodic = {"10-K", "10-Q", "20-F", "40-F", "8-K", "6-K", "10-K/A", "10-Q/A"}
        filings_all.sort(key=lambda f: 0 if f["form"].upper() in periodic else 1)
        filings = filings_all[:10]
        fundamentals = self._sec_fundamentals(cik10)
        return {
            "symbol": sym, "available": True, "cik": cik10,
            "name": str(sub.get("name") or match["title"]),
            "sic": sub.get("sic"), "sic_description": sub.get("sicDescription"),
            "tickers": sub.get("tickers") or [sym], "exchanges": sub.get("exchanges") or [],
            "fiscal_year_end": sub.get("fiscalYearEnd"),
            "filings": filings, "fundamentals": fundamentals,
            "sources": ["sec.gov EDGAR submissions", "sec.gov XBRL company facts"],
            "as_of": utc_now_ms(),
            "note": "Public SEC filings and XBRL facts. Descriptive only, not advice.",
        }

    def quote_for(self, asset_class: str, symbol: str) -> dict[str, Any]:
        cls = (asset_class or "").lower()
        if cls == "crypto":
            return self.crypto_quote(symbol)
        if cls in {"stock", "etf"}:
            return self.stock_quote(symbol)
        raise PublicDataError(f"quotes are not available for asset class {asset_class!r}")

    def quotes(self, scope: str = "all") -> dict[str, Any]:
        scope = (scope or "all").lower()
        quotes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        if scope in {"all", "crypto"}:
            try:
                quotes.extend(self.crypto_quotes())
            except Exception as exc:  # noqa: BLE001
                errors.append({"symbol": "*", "source": "okx", "error": str(exc)[:200]})
        if scope in {"all", "stocks", "stock", "etf", "etfs"}:
            stock_list, stock_errors = self.stock_quotes()
            quotes.extend(stock_list)
            errors.extend(stock_errors)
        return {"quotes": quotes, "errors": errors, "as_of": utc_now_ms(), "scope": scope}

    def underlying_for(self, underlying: str) -> tuple[str, str]:
        """Return (asset_class, symbol) used to analyze the underlying spot/stock trend."""
        sym = str(underlying or "").upper()
        if sym.endswith("-USD"):
            return "crypto", crypto_option_spot_symbol(sym)
        return "stock", sym

    def underlying_bars(self, underlying: str, timeframe: str = "auto") -> tuple[str, list[dict[str, Any]]]:
        cls, spot_symbol = self.underlying_for(underlying)
        if cls == "crypto":
            tf = timeframe if timeframe in {"15m", "1h", "4h", "1d"} else "1h"
            return spot_symbol, self.crypto_candles(spot_symbol, tf)
        tf = "1h" if timeframe == "1h" else "1d"
        return spot_symbol, self.stock_candles(spot_symbol, tf)

    def chart_data(self, symbol: str, asset_class: str = "crypto", timeframe: str = "1d") -> dict[str, Any]:
        cls = (asset_class or "").lower()
        if cls == "crypto":
            inst = get_instrument(symbol, "crypto")
            if inst is None:
                raise PublicDataError(f"unsupported crypto symbol: {symbol}")
            tf = timeframe if timeframe in OKX_BARS else "1h"
            bars = self.crypto_candles(inst.symbol, tf)
            source = "okx"
        else:
            sym = str(symbol or "").upper()
            if not STOCK_SYMBOL_RE.fullmatch(sym):
                raise PublicDataError(f"invalid stock symbol: {symbol!r}")
            tf = timeframe if timeframe in STOCK_TIMEFRAMES else "1d"
            bars = self.stock_candles(sym, tf)
            source = "yahoo_finance / marketdata.app fallback"
        indicators = compute_indicators(bars)
        tail = bars[-180:]
        tail_ts = [int(b["ts"]) for b in tail]
        start_idx = max(0, len(bars) - len(tail))

        def _tail_series(key: str) -> list[float | None]:
            if not indicators.get("ok"):
                return []
            return series_or_none(indicators[key][start_idx:])  # type: ignore[index]

        return {
            "symbol": symbol,
            "asset_class": cls,
            "timeframe": tf,
            "source": source,
            "bars": [
                {
                    "ts": int(b["ts"]), "open": float(b["open"]), "high": float(b["high"]),
                    "low": float(b["low"]), "close": float(b["close"]), "volume": float(b.get("volume") or 0.0),
                }
                for b in tail
            ],
            "ts": tail_ts,
            "sma20": _tail_series("sma20"),
            "sma50": _tail_series("sma50"),
            "summary": {
                "price": indicators.get("close_now") if indicators.get("ok") else None,
                "change_pct": indicators.get("change_pct") if indicators.get("ok") else None,
                "rsi": indicators.get("rsi_now") if indicators.get("ok") else None,
                "atr_pct": indicators.get("atr_pct") if indicators.get("ok") else None,
                "sma20": indicators.get("sma20_now") if indicators.get("ok") else None,
                "sma50": indicators.get("sma50_now") if indicators.get("ok") else None,
                "vol_ratio": indicators.get("vol_ratio") if indicators.get("ok") else None,
                "n_bars": len(bars),
            },
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            errors = copy.deepcopy(self._errors)
            cache_keys = len(self._cache)
        return {
            "providers": [
                {"id": "okx", "name": "OKX public REST", "use": "Crypto spot quotes, candles, crypto options", "keys_required": False, "source": "public"},
                {"id": "yahoo", "name": "Yahoo Finance", "use": "US stock/ETF candles, screeners; quote and option-chain fallback", "keys_required": False, "source": "public"},
                {"id": "nasdaq_directory", "name": "Nasdaq Trader directory", "use": "Full US stock/ETF listing directory for search and scans", "keys_required": False, "source": "public"},
                {"id": "marketdata.app", "name": "MarketData.app", "use": "US stock/ETF quotes and option chains (free tier)", "keys_required": False, "source": "public"},
                {"id": "coinbase", "name": "Coinbase Exchange", "use": "Second crypto spot venue for cross-venue spread and gap checks", "keys_required": False, "source": "public"},
                {"id": "sec_edgar", "name": "SEC EDGAR", "use": "Company ticker map, recent filings, and XBRL fundamentals", "keys_required": False, "source": "public"},
            ],
            "last_errors": errors,
            "cache_entries": cache_keys,
            "as_of": utc_now_ms(),
        }

    def search_symbols(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        """Search all US-listed stocks/ETFs and supported crypto by ticker or company name.

        The Nasdaq Trader directory gives reliable US coverage when Yahoo search is slow or
        blocked; Yahoo adds names and crypto. Any valid stock ticker can also be quoted
        directly with stock_quote().
        """
        q = str(query or "").strip()
        if not q:
            return []
        cap = max(1, min(int(limit), 20))

        def load() -> list[dict[str, Any]]:
            results: list[dict[str, Any]] = []
            seen: set[str] = set()

            def add(symbol: str, name: str, asset_class: str, exchange: str, source: str) -> None:
                sym = str(symbol or "").strip().upper()
                if not sym or sym in seen or len(results) >= cap:
                    return
                seen.add(sym)
                results.append({
                    "symbol": sym, "name": str(name or sym)[:120], "asset_class": asset_class,
                    "exchange": exchange, "source": source,
                })

            needle = q.lower()
            tokens = [tok for tok in re.split(r"[\s./-]+", needle) if tok]
            for inst in (*STOCK_INSTRUMENTS, *CRYPTO_INSTRUMENTS):
                if needle in inst.symbol.lower() or needle in inst.name.lower():
                    add(inst.symbol, inst.name, inst.asset_class, "OKX" if inst.asset_class == "crypto" else "US", "curated")

            raw = q.upper()
            raw_dir = raw.replace(".", "-") if re.fullmatch(r"[A-Z]{1,5}[.-][A-Z]{1,2}", raw) else raw
            norm = normalize_crypto_symbol(raw)
            crypto_like = bool(
                "/" in raw or raw.endswith(("-USD", "USDT", "USDC"))
                or norm in CRYPTO_BY_SYMBOL
                or any(inst.symbol.split("/", 1)[0] == raw for inst in CRYPTO_INSTRUMENTS)
            )
            if crypto_like:
                paired = CRYPTO_BY_SYMBOL.get(f"{norm.split('/', 1)[0]}/USDT")
                if paired is not None:
                    add(paired.symbol, paired.name, "crypto", "OKX", "curated")

            # Full US listing directory: aliases, symbol prefix, then token/name matches.
            listed = self._us_listed_safe()
            if listed and not crypto_like:
                alias = _SEARCH_ALIASES.get(needle)
                if alias:
                    row = next((r for r in listed if r.get("symbol") == alias), None)
                    if row is not None:
                        add(alias, row.get("name") or alias, row.get("asset_class") or "stock", row.get("exchange") or "US", "nasdaq_directory")
                    else:
                        add(alias, alias, "stock", "US", "curated")
                for row in listed:
                    if str(row.get("symbol") or "").startswith(raw_dir):
                        add(row["symbol"], row.get("name") or row["symbol"], row.get("asset_class") or "stock", row.get("exchange") or "US", "nasdaq_directory")
                if len(results) < cap:
                    for row in listed:
                        name_low = str(row.get("name") or "").lower()
                        sym_low = str(row.get("symbol") or "").lower()
                        name_hit = needle in name_low or (tokens and all(tok in name_low or tok in sym_low for tok in tokens))
                        if name_hit:
                            add(row["symbol"], row.get("name") or row["symbol"], row.get("asset_class") or "stock", row.get("exchange") or "US", "nasdaq_directory")

            try:
                query = urllib.parse.urlencode({
                    "q": q, "quotesCount": cap, "newsCount": 0, "enableFuzzyQuery": "false",
                })
                payload = self._fetch_json(f"{YAHOO_BASE}/v1/finance/search?{query}", timeout=min(float(self.timeout), 8.0))
            except PublicDataError:
                payload = {}
            rows = payload.get("quotes") if isinstance(payload, dict) else None
            for item in rows if isinstance(rows, list) else []:
                if not isinstance(item, dict):
                    continue
                sym = str(item.get("symbol") or "").strip().upper()
                qtype = str(item.get("quoteType") or "").strip().upper()
                exchange_code = str(item.get("exchange") or "").strip().upper()
                name = str(item.get("longname") or item.get("shortname") or sym)
                exchange = str(item.get("exchDisp") or item.get("exchange") or "US")
                us_listed = bool(exchange_code in US_EXCHANGE_CODES) if exchange_code else False
                if qtype in {"EQUITY", "ETF"} and us_listed and "." not in sym and STOCK_SYMBOL_RE.fullmatch(sym):
                    add(sym, name, "etf" if qtype == "ETF" else "stock", exchange, "yahoo_finance")
                elif qtype == "CRYPTOCURRENCY":
                    mapped = normalize_crypto_symbol(sym)
                    if mapped.endswith("/USD"):
                        mapped = mapped[:-4] + "/USDT"
                    if mapped in CRYPTO_BY_SYMBOL:
                        add(mapped, name, "crypto", "OKX", "yahoo_finance")

            ticker = raw_dir if re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z]{1,2})?", raw_dir) else ""
            if ticker and STOCK_SYMBOL_RE.fullmatch(ticker) and ticker not in seen and not crypto_like:
                company_match = any(needle in str(item.get("name") or "").lower() for item in results)
                if not results or not company_match:
                    inst = STOCK_BY_SYMBOL.get(ticker) or next((i for i in liquid_stock_instruments() if i.symbol == ticker), None)
                    results.insert(0, {
                        "symbol": ticker, "name": inst.name if inst else ticker,
                        "asset_class": inst.asset_class if inst else "stock", "exchange": "US", "source": "ticker",
                    })
            return results[:cap]

        return self._cached(f"search:{q.lower()}:{cap}", 60.0, load, "yahoo_search")

    def option_underlyings(self) -> list[dict[str, Any]]:
        return [
            {"symbol": i.symbol, "name": i.name, "asset_class": i.asset_class, "source": "okx" if i.asset_class == "crypto_option" else "marketdata.app / yahoo_finance fallback"}
            for i in (*CRYPTO_OPTION_UNDERLYINGS, *STOCK_OPTION_UNDERLYINGS)
        ]


__all__ = ["PublicDataError", "PublicProviders"]
