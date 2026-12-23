"""Curated public-data universe for crypto spot, stocks/ETFs, and options underlyings."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Instrument:
    symbol: str
    asset_class: str
    name: str
    provider_symbol: str
    exchange: str


CRYPTO_INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument("BTC/USDT", "crypto", "Bitcoin", "BTC-USDT", "okx"),
    Instrument("ETH/USDT", "crypto", "Ethereum", "ETH-USDT", "okx"),
    Instrument("SOL/USDT", "crypto", "Solana", "SOL-USDT", "okx"),
    Instrument("XRP/USDT", "crypto", "XRP", "XRP-USDT", "okx"),
    Instrument("BNB/USDT", "crypto", "BNB", "BNB-USDT", "okx"),
    Instrument("DOGE/USDT", "crypto", "Dogecoin", "DOGE-USDT", "okx"),
    Instrument("AVAX/USDT", "crypto", "Avalanche", "AVAX-USDT", "okx"),
    Instrument("LINK/USDT", "crypto", "Chainlink", "LINK-USDT", "okx"),
)

STOCK_INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument("AAPL", "stock", "Apple", "AAPL", "yahoo"),
    Instrument("MSFT", "stock", "Microsoft", "MSFT", "yahoo"),
    Instrument("NVDA", "stock", "NVIDIA", "NVDA", "yahoo"),
    Instrument("TSLA", "stock", "Tesla", "TSLA", "yahoo"),
    Instrument("AMZN", "stock", "Amazon", "AMZN", "yahoo"),
    Instrument("GOOGL", "stock", "Alphabet", "GOOGL", "yahoo"),
    Instrument("META", "stock", "Meta Platforms", "META", "yahoo"),
    Instrument("SPY", "etf", "SPDR S&P 500 ETF", "SPY", "yahoo"),
    Instrument("QQQ", "etf", "Invesco QQQ Trust", "QQQ", "yahoo"),
)

CRYPTO_OPTION_UNDERLYINGS: tuple[Instrument, ...] = (
    Instrument("BTC-USD", "crypto_option", "Bitcoin options", "BTC-USD", "okx"),
    Instrument("ETH-USD", "crypto_option", "Ethereum options", "ETH-USD", "okx"),
)

STOCK_OPTION_UNDERLYINGS: tuple[Instrument, ...] = (
    Instrument("AAPL", "stock_option", "Apple options", "AAPL", "marketdata.app"),
    Instrument("NVDA", "stock_option", "NVIDIA options", "NVDA", "marketdata.app"),
    Instrument("TSLA", "stock_option", "Tesla options", "TSLA", "marketdata.app"),
    Instrument("SPY", "stock_option", "SPY options", "SPY", "marketdata.app"),
    Instrument("QQQ", "stock_option", "QQQ options", "QQQ", "marketdata.app"),
    Instrument("MSFT", "stock_option", "Microsoft options", "MSFT", "marketdata.app"),
    Instrument("AMZN", "stock_option", "Amazon options", "AMZN", "marketdata.app"),
    Instrument("META", "stock_option", "Meta Platforms options", "META", "marketdata.app"),
    Instrument("GOOGL", "stock_option", "Alphabet options", "GOOGL", "marketdata.app"),
    Instrument("AMD", "stock_option", "AMD options", "AMD", "marketdata.app"),
    Instrument("AVGO", "stock_option", "Broadcom options", "AVGO", "marketdata.app"),
    Instrument("IWM", "stock_option", "iShares Russell 2000 ETF options", "IWM", "marketdata.app"),
)

# Broad liquid US stock/ETF list. Used as the offline fallback for scans when the live
# Nasdaq Trader directory or Yahoo screeners are unavailable, and as the seed for top universes.
LIQUID_STOCK_INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument("SPCX", "stock", "Space Exploration Technologies", "SPCX", "yahoo"),
    Instrument("AAPL", "stock", "Apple", "AAPL", "yahoo"),
    Instrument("MSFT", "stock", "Microsoft", "MSFT", "yahoo"),
    Instrument("NVDA", "stock", "NVIDIA", "NVDA", "yahoo"),
    Instrument("TSLA", "stock", "Tesla", "TSLA", "yahoo"),
    Instrument("AMZN", "stock", "Amazon", "AMZN", "yahoo"),
    Instrument("GOOGL", "stock", "Alphabet", "GOOGL", "yahoo"),
    Instrument("META", "stock", "Meta Platforms", "META", "yahoo"),
    Instrument("AMD", "stock", "Advanced Micro Devices", "AMD", "yahoo"),
    Instrument("AVGO", "stock", "Broadcom", "AVGO", "yahoo"),
    Instrument("NFLX", "stock", "Netflix", "NFLX", "yahoo"),
    Instrument("COST", "stock", "Costco", "COST", "yahoo"),
    Instrument("JPM", "stock", "JPMorgan Chase", "JPM", "yahoo"),
    Instrument("V", "stock", "Visa", "V", "yahoo"),
    Instrument("MA", "stock", "Mastercard", "MA", "yahoo"),
    Instrument("LLY", "stock", "Eli Lilly", "LLY", "yahoo"),
    Instrument("XOM", "stock", "Exxon Mobil", "XOM", "yahoo"),
    Instrument("WMT", "stock", "Walmart", "WMT", "yahoo"),
    Instrument("ORCL", "stock", "Oracle", "ORCL", "yahoo"),
    Instrument("CRM", "stock", "Salesforce", "CRM", "yahoo"),
    Instrument("PLTR", "stock", "Palantir", "PLTR", "yahoo"),
    Instrument("COIN", "stock", "Coinbase", "COIN", "yahoo"),
    Instrument("MSTR", "stock", "Strategy", "MSTR", "yahoo"),
    Instrument("INTC", "stock", "Intel", "INTC", "yahoo"),
    Instrument("BAC", "stock", "Bank of America", "BAC", "yahoo"),
    Instrument("DIS", "stock", "Walt Disney", "DIS", "yahoo"),
    Instrument("BA", "stock", "Boeing", "BA", "yahoo"),
    Instrument("TSM", "stock", "Taiwan Semiconductor", "TSM", "yahoo"),
    Instrument("UBER", "stock", "Uber", "UBER", "yahoo"),
    Instrument("HOOD", "stock", "Robinhood", "HOOD", "yahoo"),
    Instrument("SPY", "etf", "SPDR S&P 500 ETF", "SPY", "yahoo"),
    Instrument("QQQ", "etf", "Invesco QQQ Trust", "QQQ", "yahoo"),
    Instrument("IWM", "etf", "iShares Russell 2000 ETF", "IWM", "yahoo"),
    Instrument("DIA", "etf", "SPDR Dow Jones Industrial Average ETF", "DIA", "yahoo"),
    Instrument("VTI", "etf", "Vanguard Total Stock Market ETF", "VTI", "yahoo"),
    Instrument("GLD", "etf", "SPDR Gold Shares", "GLD", "yahoo"),
    Instrument("SLV", "etf", "iShares Silver Trust", "SLV", "yahoo"),
    Instrument("XLE", "etf", "Energy Select Sector SPDR", "XLE", "yahoo"),
    Instrument("XLF", "etf", "Financial Select Sector SPDR", "XLF", "yahoo"),
    Instrument("TLT", "etf", "iShares 20+ Year Treasury Bond ETF", "TLT", "yahoo"),
)

DEFAULT_WATCHLIST: tuple[tuple[str, str], ...] = (
    ("BTC/USDT", "crypto"),
    ("ETH/USDT", "crypto"),
    ("SOL/USDT", "crypto"),
    ("AAPL", "stock"),
    ("NVDA", "stock"),
    ("TSLA", "stock"),
    ("SPY", "etf"),
    ("QQQ", "etf"),
)

CRYPTO_BY_SYMBOL: dict[str, Instrument] = {item.symbol: item for item in CRYPTO_INSTRUMENTS}
STOCK_BY_SYMBOL: dict[str, Instrument] = {item.symbol: item for item in STOCK_INSTRUMENTS}
UNDERLYING_BY_SYMBOL: dict[str, Instrument] = {
    item.symbol: item for item in (*CRYPTO_OPTION_UNDERLYINGS, *STOCK_OPTION_UNDERLYINGS)
}

STOCK_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
CRYPTO_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,12}/[A-Z]{2,6}$")
OPTION_OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
OPTION_OCC_PARTS_RE = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


def normalize_crypto_symbol(symbol: str) -> str:
    text = str(symbol or "").strip().upper().replace("-", "/").replace("_", "/")
    if "/" in text:
        base, quote = text.split("/", 1)
        return f"{base}/{quote}"
    for quote in ("USDT", "USDC", "USD"):
        if text.endswith(quote) and len(text) > len(quote):
            return f"{text[: -len(quote)]}/{quote}"
    return text


def get_instrument(symbol: str, asset_class: str | None = None) -> Instrument | None:
    """Resolve a display symbol to a curated instrument. Unknown stock tickers pass through."""
    cls = (asset_class or "").lower()
    raw = str(symbol or "").strip().upper()
    if cls in {"crypto", ""}:
        norm = normalize_crypto_symbol(raw)
        inst = CRYPTO_BY_SYMBOL.get(norm)
        if inst is None and norm.endswith("/USD"):
            inst = CRYPTO_BY_SYMBOL.get(norm[:-4] + "/USDT")
        if inst is not None:
            return inst
        if cls == "crypto":
            return None
    if cls in {"stock", "etf", ""}:
        inst = STOCK_BY_SYMBOL.get(raw)
        if inst is not None:
            return inst
        if cls in {"stock", "etf"} or STOCK_SYMBOL_RE.fullmatch(raw):
            return Instrument(raw, cls or "stock", raw, raw, "yahoo")
    return None


def parse_option_occ(symbol: str) -> dict[str, object] | None:
    """Parse an OCC option symbol like AAPL270115C00200000 into its parts."""
    raw = str(symbol or "").strip().upper().replace(" ", "")
    match = OPTION_OCC_PARTS_RE.fullmatch(raw)
    if match is None:
        return None
    root, yy, mm, dd, right, strike_raw = match.groups()
    expiration = f"20{yy}-{mm}-{dd}"
    try:
        datetime.strptime(expiration, "%Y-%m-%d")
    except ValueError:
        return None
    return {
        "symbol": raw,
        "underlying": root,
        "expiration": expiration,
        "right": "call" if right == "C" else "put",
        "strike": round(int(strike_raw) / 1000.0, 3),
    }


def crypto_option_spot_symbol(underlying: str) -> str:
    base = str(underlying or "").upper().split("-")[0]
    return f"{base}/USDT"


def liquid_stock_instruments() -> list[Instrument]:
    """Broad liquid US stock/ETF fallback universe (deduplicated by symbol)."""
    out: list[Instrument] = []
    seen: set[str] = set()
    for inst in LIQUID_STOCK_INSTRUMENTS:
        if inst.symbol not in seen:
            seen.add(inst.symbol)
            out.append(inst)
    return out


def instruments_for_scan(scope: str) -> list[Instrument]:
    scope = (scope or "all").lower()
    crypto = list(CRYPTO_INSTRUMENTS)
    stocks = list(STOCK_INSTRUMENTS)
    if scope == "crypto":
        return crypto
    if scope == "stocks":
        return stocks
    if scope == "options":
        return []
    return crypto + stocks


def option_underlyings_for_scan(scope: str, symbols: list[str] | str | None = None) -> list[Instrument]:
    scope = (scope or "all").lower()
    if isinstance(symbols, str):
        raw_items = [part.strip() for part in symbols.split(",") if part.strip()]
    elif isinstance(symbols, (list, tuple)):
        raw_items = [str(part).strip() for part in symbols if str(part).strip()]
    else:
        raw_items = []
    if raw_items:
        out: list[Instrument] = []
        seen: set[str] = set()
        for raw in raw_items:
            sym = raw.upper()
            inst = UNDERLYING_BY_SYMBOL.get(sym)
            if inst is None:
                # Allow a stock ticker as an option underlying even if not curated.
                if STOCK_SYMBOL_RE.fullmatch(sym):
                    inst = Instrument(sym, "stock_option", f"{sym} options", sym, "marketdata.app")
            if inst is not None and inst.symbol not in seen:
                seen.add(inst.symbol)
                out.append(inst)
        return out
    if scope == "crypto":
        return list(CRYPTO_OPTION_UNDERLYINGS)
    if scope == "stocks":
        return list(STOCK_OPTION_UNDERLYINGS)
    # Both crypto and every preset US stock/ETF option underlying. asset_class stays *_option,
    # so option overlays do not collide with the spot stock candidates for the same ticker.
    return list(CRYPTO_OPTION_UNDERLYINGS) + list(STOCK_OPTION_UNDERLYINGS)


def is_option_asset_class(asset_class: str) -> bool:
    return asset_class in {"crypto_option", "stock_option"}


__all__ = [
    "CRYPTO_INSTRUMENTS",
    "CRYPTO_BY_SYMBOL",
    "CRYPTO_OPTION_UNDERLYINGS",
    "DEFAULT_WATCHLIST",
    "Instrument",
    "LIQUID_STOCK_INSTRUMENTS",
    "OPTION_OCC_RE",
    "STOCK_BY_SYMBOL",
    "STOCK_INSTRUMENTS",
    "STOCK_OPTION_UNDERLYINGS",
    "STOCK_SYMBOL_RE",
    "UNDERLYING_BY_SYMBOL",
    "crypto_option_spot_symbol",
    "get_instrument",
    "instruments_for_scan",
    "is_option_asset_class",
    "liquid_stock_instruments",
    "normalize_crypto_symbol",
    "option_underlyings_for_scan",
    "parse_option_occ",
]
