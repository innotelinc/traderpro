"""Public-only multi-asset market data providers for the terminal.

No API keys are read or used here. Sources:
- OKX public REST: crypto spot tickers/candles, index price, option instruments/tickers/summary.
- Yahoo Finance chart endpoint: US stock/ETF candles and quote fallback.
- MarketData.app free public endpoints: US stock/ETF quotes and option chains.

All results are cached briefly. Errors never include credentials or full URLs with query
secrets (there are none), and callers receive PublicDataError with a short reason.
"""

from __future__ import annotations

import copy
import datetime as _dt
import http.cookiejar
import json
import math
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
    normalize_crypto_symbol,
)

OKX_BASE = "https://www.okx.com"
YAHOO_BASE = "https://query1.finance.yahoo.com"
MARKETDATA_BASE = "https://api.marketdata.app"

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
                raw = resp.read(12_000_000).decode("utf-8", errors="replace")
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
        except PublicDataError:
            return []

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
                return self._stock_option_summary_yahoo(sym, exp)
            except PublicDataError as yexc:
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
                {"id": "yahoo", "name": "Yahoo Finance", "use": "US stock/ETF candles; quote and option-chain fallback", "keys_required": False, "source": "public"},
                {"id": "marketdata.app", "name": "MarketData.app", "use": "US stock/ETF quotes and option chains (free tier)", "keys_required": False, "source": "public"},
            ],
            "last_errors": errors,
            "cache_entries": cache_keys,
            "as_of": utc_now_ms(),
        }

    def search_symbols(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        """Search US stocks/ETFs and supported crypto by ticker or company name.

        Yahoo Finance search is best-effort; curated names and a direct ticker fallback keep
        search useful when that endpoint is slow or blocked. Any valid stock ticker can also
        be quoted directly with stock_quote().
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
            for inst in (*STOCK_INSTRUMENTS, *CRYPTO_INSTRUMENTS):
                if needle in inst.symbol.lower() or needle in inst.name.lower():
                    add(inst.symbol, inst.name, inst.asset_class, "OKX" if inst.asset_class == "crypto" else "US", "curated")

            raw = q.upper()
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
                name = str(item.get("longname") or item.get("shortname") or sym)
                exchange = str(item.get("exchDisp") or item.get("exchange") or "US")
                if qtype in {"EQUITY", "ETF"} and STOCK_SYMBOL_RE.fullmatch(sym):
                    add(sym, name, "etf" if qtype == "ETF" else "stock", exchange, "yahoo_finance")
                elif qtype == "CRYPTOCURRENCY":
                    mapped = normalize_crypto_symbol(sym)
                    if mapped.endswith("/USD"):
                        mapped = mapped[:-4] + "/USDT"
                    if mapped in CRYPTO_BY_SYMBOL:
                        add(mapped, name, "crypto", "OKX", "yahoo_finance")

            if STOCK_SYMBOL_RE.fullmatch(raw) and raw not in seen and not crypto_like:
                company_match = any(q.lower() in str(item.get("name") or "").lower() for item in results)
                if not results or raw == q or not company_match:
                    inst = STOCK_BY_SYMBOL.get(raw)
                    results.insert(0, {
                        "symbol": raw, "name": inst.name if inst else raw,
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
