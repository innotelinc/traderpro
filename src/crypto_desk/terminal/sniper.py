"""Sniper scanner: causal multi-factor setups with an ATR-based risk plan.

The scanner grades public-data setups for crypto spot, stocks/ETFs, and options underlyings.
It never places orders. Results are persisted so the dashboard and automation can audit them.
Scoring is transparent and rule-based; it is not a prediction or investment advice.
"""

from __future__ import annotations

import copy
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms
from .indicators import compute_indicators
from .universe import (
    CRYPTO_INSTRUMENTS,
    Instrument,
    STOCK_INSTRUMENTS,
    STOCK_SYMBOL_RE,
    UNDERLYING_BY_SYMBOL,
    get_instrument,
    instruments_for_scan,
    liquid_stock_instruments,
    normalize_crypto_symbol,
    option_underlyings_for_scan,
)

GRADE_ORDER: dict[str, int] = {"A+": 5, "A": 4, "B": 3, "C": 2, "D": 1}
GRADE_SCORES: tuple[tuple[str, float], ...] = (("A+", 85.0), ("A", 75.0), ("B", 65.0), ("C", 55.0))

DEFAULT_FILTERS: dict[str, Any] = {
    "min_score": 65.0,
    "max_spread_bps": 25.0,
    "min_quote_volume": 250_000.0,
    "max_atr_pct": 0.12,
    "min_rr": 1.5,
    "equity": 100_000.0,
    "risk_pct": 1.0,
    "stop_atr": 1.5,
    "target_atr": 3.0,
    "allow_short": True,
    "require_trend": True,
}

SCAN_COLUMNS = [
    "scan_id", "ts", "asset_class", "timeframe", "universe_json", "filters_json", "status",
    "n_scanned", "n_candidates", "error", "errors_json", "duration_ms",
]
CANDIDATE_COLUMNS = [
    "scan_id", "ts", "symbol", "asset_class", "name", "timeframe", "price", "change_pct", "score",
    "grade", "bias", "setup", "entry", "stop", "target", "reward_risk", "atr", "atr_pct", "rsi",
    "volume_ratio", "quote_volume", "spread_bps", "trend", "sma20", "sma50", "position_size",
    "position_notional", "risk_amount", "reasons_json", "reject_reasons_json", "eligible", "extra_json",
]
VALID_SCOPES = {"all", "crypto", "stocks", "options"}
VALID_TIMEFRAMES = {"auto", "15m", "1h", "4h", "1d"}
STOCK_SCAN_LIMIT = 40
ALL_STOCK_SCAN_LIMIT = 24
OPTION_SCAN_LIMIT = 20
MAX_UNIVERSE_LIMIT = 120


def _num(value: Any, default: float | None = None) -> float | None:
    if value in (None, ""):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def normalize_filters(raw: Any = None) -> dict[str, Any]:
    """Merge caller filters with defaults and clamp them to safe bounds."""
    data = raw if isinstance(raw, dict) else {}

    def number(name: str, low: float, high: float) -> float:
        default = float(DEFAULT_FILTERS[name])
        value = _num(data.get(name), default)
        if value is None:
            value = default
        return max(low, min(high, float(value)))

    return {
        "min_score": number("min_score", 0.0, 100.0),
        "max_spread_bps": number("max_spread_bps", 0.5, 1000.0),
        "min_quote_volume": number("min_quote_volume", 0.0, 1e12),
        "max_atr_pct": number("max_atr_pct", 0.01, 0.60),
        "min_rr": number("min_rr", 0.0, 20.0),
        "equity": number("equity", 1_000.0, 1e9),
        "risk_pct": number("risk_pct", 0.05, 10.0),
        "stop_atr": number("stop_atr", 0.5, 6.0),
        "target_atr": number("target_atr", 0.5, 12.0),
        "allow_short": _bool(data.get("allow_short"), bool(DEFAULT_FILTERS["allow_short"])),
        "require_trend": _bool(data.get("require_trend"), bool(DEFAULT_FILTERS["require_trend"])),
    }


def grade_for(score: float) -> str:
    for grade, threshold in GRADE_SCORES:
        if score >= threshold:
            return grade
    return "D"


def grade_rank(grade: str) -> int:
    return GRADE_ORDER.get(str(grade or "").upper(), 0)


def _price(value: float) -> float:
    x = float(value)
    if abs(x) < 10:
        return round(x, 8)
    if abs(x) < 1000:
        return round(x, 4)
    return round(x, 2)


def _spread_points(spread_bps: float | None) -> float:
    if spread_bps is None:
        return 4.0
    if spread_bps <= 2:
        return 10.0
    if spread_bps <= 5:
        return 8.0
    if spread_bps <= 10:
        return 6.0
    if spread_bps <= 20:
        return 4.0
    if spread_bps <= 50:
        return 2.0
    return 0.0


def _volume_points(volume_ratio: float) -> float:
    if volume_ratio >= 2.0:
        return 20.0
    if volume_ratio >= 1.5:
        return 16.0
    if volume_ratio >= 1.2:
        return 12.0
    if volume_ratio >= 1.0:
        return 8.0
    if volume_ratio >= 0.7:
        return 4.0
    return 1.0


def _volatility_points(atr_pct: float) -> float:
    if 0.0035 <= atr_pct <= 0.04:
        return 10.0
    if 0.0015 <= atr_pct < 0.0035:
        return 7.0
    if 0.04 < atr_pct <= 0.06:
        return 7.0
    if 0.06 < atr_pct <= 0.10:
        return 4.0
    if atr_pct > 0.10:
        return 1.0
    return 4.0


def _blank_candidate(symbol: str, asset_class: str, name: str, timeframe: str) -> dict[str, Any]:
    return {
        "symbol": symbol, "asset_class": asset_class, "name": name or symbol, "timeframe": timeframe,
        "price": None, "change_pct": None, "score": 0.0, "grade": "D", "bias": "NEUTRAL",
        "setup": "No setup", "entry": None, "stop": None, "target": None, "reward_risk": None,
        "atr": None, "atr_pct": None, "rsi": None, "volume_ratio": None, "quote_volume": None,
        "spread_bps": None, "trend": "unknown", "sma20": None, "sma50": None, "position_size": 0.0,
        "position_notional": 0.0, "risk_amount": 0.0, "reasons": [], "reject_reasons": [],
        "eligible": False, "extra": {},
    }


def analyze_bars(
    symbol: str,
    asset_class: str,
    name: str,
    timeframe: str,
    bars: list[dict[str, Any]],
    *,
    quote: dict[str, Any] | None = None,
    filters: Any = None,
) -> dict[str, Any]:
    """Grade one instrument from causal OHLCV bars and an optional top-of-book quote."""
    f = normalize_filters(filters)
    out = _blank_candidate(symbol, asset_class, name, timeframe)
    ind = compute_indicators(bars or [])
    if not ind.get("ok"):
        out["reject_reasons"] = [f"insufficient or invalid price history: {ind.get('error', 'unknown')}"]
        return out
    n_bars = int(ind["n_bars"])
    if n_bars < 55:
        out["reject_reasons"] = [f"need at least 55 bars for SMA50 and RSI warmup (got {n_bars})"]
        return out

    close = _num(ind.get("close_now"))
    sma20 = _num(ind.get("sma20_now"))
    sma50 = _num(ind.get("sma50_now"))
    rsi_v = _num(ind.get("rsi_now"))
    atr_v = _num(ind.get("atr_now"))
    atr_pct = _num(ind.get("atr_pct"))
    if None in (close, sma20, sma50, rsi_v, atr_v, atr_pct) or close <= 0 or atr_v <= 0:
        out["reject_reasons"] = ["indicator values unavailable on the latest bar"]
        return out

    change_pct = _num(ind.get("change_pct"), 0.0) or 0.0
    vol_ratio = _num(ind.get("vol_ratio"), 0.0) or 0.0
    avg_dollar_volume = _num(ind.get("avg_dollar_volume"), 0.0) or 0.0
    prior_high = _num(ind.get("prior_high20"), close) or close
    prior_low = _num(ind.get("prior_low20"), close) or close
    slope20 = _num(ind.get("sma20_slope"), 0.0) or 0.0
    atr_percentile = _num(ind.get("atr_percentile"))
    quote = quote or {}
    bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
    spread_bps: float | None = None
    if bid is not None and ask is not None and bid > 0 and ask >= bid:
        mid = 0.5 * (bid + ask)
        if mid > 0:
            spread_bps = ((ask - bid) / mid) * 10_000.0

    long_trend = close > sma20 and sma20 > sma50
    short_trend = close < sma20 and sma20 < sma50
    breakout_up = close > prior_high
    breakout_down = close < prior_low
    if long_trend:
        bias, trend = "LONG", "aligned_up"
    elif short_trend:
        bias, trend = "SHORT", "aligned_down"
    elif breakout_up:
        bias, trend = "LONG", "breakout_only"
    elif breakout_down:
        bias, trend = "SHORT", "breakout_only"
    else:
        bias, trend = ("LONG" if close >= sma20 else "SHORT"), "mixed"

    if bias == "LONG":
        trend_pts = (8.0 if close > sma20 else 0.0) + (8.0 if sma20 > sma50 else 0.0) + (9.0 if slope20 > 0 else 0.0)
        if 50.0 <= rsi_v <= 68.0:
            mom_pts = 20.0
        elif 45.0 <= rsi_v < 50.0:
            mom_pts = 13.0
        elif 68.0 < rsi_v <= 75.0:
            mom_pts = 14.0
        elif 75.0 < rsi_v <= 82.0:
            mom_pts = 7.0
        elif 35.0 <= rsi_v < 45.0:
            mom_pts = 7.0
        else:
            mom_pts = 3.0
        if close >= prior_high:
            breakout_pts, proximity = 15.0, "breakout above the prior 20-bar high"
        elif prior_high - close <= atr_v:
            breakout_pts, proximity = 11.0, f"{((prior_high - close) / atr_v):.2f} ATR below the prior 20-bar high"
        elif prior_high - close <= 2.0 * atr_v:
            breakout_pts, proximity = 6.0, f"{((prior_high - close) / atr_v):.2f} ATR below the prior 20-bar high"
        else:
            breakout_pts, proximity = 2.0, f"{((prior_high - close) / atr_v):.2f} ATR below the prior 20-bar high"
        if close >= prior_high:
            setup = "Breakout"
        elif vol_ratio >= 1.5 and change_pct >= 0.75 * atr_pct:
            setup = "Momentum"
        elif abs(close - sma20) <= 1.2 * atr_v and rsi_v <= 66.0:
            setup = "Trend Pullback"
        elif atr_percentile is not None and atr_percentile <= 0.30:
            setup = "Squeeze"
        else:
            setup = "Trend Continuation"
    else:
        trend_pts = (8.0 if close < sma20 else 0.0) + (8.0 if sma20 < sma50 else 0.0) + (9.0 if slope20 < 0 else 0.0)
        if 32.0 <= rsi_v <= 50.0:
            mom_pts = 20.0
        elif 50.0 < rsi_v <= 55.0:
            mom_pts = 13.0
        elif 25.0 <= rsi_v < 32.0:
            mom_pts = 14.0
        elif 18.0 <= rsi_v < 25.0:
            mom_pts = 7.0
        elif 55.0 < rsi_v <= 65.0:
            mom_pts = 7.0
        else:
            mom_pts = 3.0
        if close <= prior_low:
            breakout_pts, proximity = 15.0, "breakdown below the prior 20-bar low"
        elif close - prior_low <= atr_v:
            breakout_pts, proximity = 11.0, f"{((close - prior_low) / atr_v):.2f} ATR above the prior 20-bar low"
        elif close - prior_low <= 2.0 * atr_v:
            breakout_pts, proximity = 6.0, f"{((close - prior_low) / atr_v):.2f} ATR above the prior 20-bar low"
        else:
            breakout_pts, proximity = 2.0, f"{((close - prior_low) / atr_v):.2f} ATR above the prior 20-bar low"
        if close <= prior_low:
            setup = "Breakdown"
        elif vol_ratio >= 1.5 and change_pct <= -0.75 * atr_pct:
            setup = "Momentum"
        elif abs(close - sma20) <= 1.2 * atr_v and rsi_v >= 34.0:
            setup = "Trend Pullback"
        elif atr_percentile is not None and atr_percentile <= 0.30:
            setup = "Squeeze"
        else:
            setup = "Trend Continuation"

    vol_pts = _volume_points(vol_ratio)
    spread_pts = _spread_points(spread_bps)
    vola_pts = _volatility_points(atr_pct)
    score = round(min(100.0, max(0.0, trend_pts + mom_pts + vol_pts + breakout_pts + spread_pts + vola_pts)), 1)
    grade = grade_for(score)

    stop_distance = atr_v * f["stop_atr"]
    target_distance = atr_v * f["target_atr"]
    if bias == "LONG":
        stop, target = close - stop_distance, close + target_distance
    else:
        stop, target = close + stop_distance, close - target_distance
    rr = target_distance / stop_distance if stop_distance > 0 else 0.0
    risk_amount = f["equity"] * (f["risk_pct"] / 100.0)
    qty_risk = risk_amount / stop_distance if stop_distance > 0 else 0.0
    notional_risk = qty_risk * close
    max_notional = f["equity"] * 0.25
    position_notional = min(notional_risk, max_notional)
    position_size = position_notional / close if close > 0 else 0.0
    risk_capped = notional_risk > max_notional + 1e-9

    reject_reasons: list[str] = []
    if f["require_trend"] and trend == "mixed":
        reject_reasons.append("no aligned trend (price, SMA20, and SMA50 are not stacked)")
    if bias == "SHORT" and not f["allow_short"]:
        reject_reasons.append("short setups are disabled")
    if score < f["min_score"]:
        reject_reasons.append(f"score {score:.1f} is below minimum {f['min_score']:.0f}")
    if spread_bps is not None and spread_bps > f["max_spread_bps"]:
        reject_reasons.append(f"spread {spread_bps:.1f} bps is above limit {f['max_spread_bps']:.1f} bps")
    if avg_dollar_volume < f["min_quote_volume"]:
        reject_reasons.append(
            f"average dollar volume {avg_dollar_volume:,.0f} is below minimum {f['min_quote_volume']:,.0f}"
        )
    if atr_pct > f["max_atr_pct"]:
        reject_reasons.append(f"ATR {atr_pct * 100:.1f}% of price is above limit {f['max_atr_pct'] * 100:.1f}%")
    if rr < f["min_rr"]:
        reject_reasons.append(f"reward/risk {rr:.2f} is below minimum {f['min_rr']:.2f}")

    reasons = [
        f"{setup}: {bias.lower()} bias, close {_price(close)} vs SMA20 {_price(sma20)} and SMA50 {_price(sma50)}",
        f"RSI(14) {rsi_v:.1f}",
        f"Volume {vol_ratio:.2f}x the 20-bar average",
        f"Structure: {proximity}",
        f"Liquidity: spread {spread_bps:.1f} bps" if spread_bps is not None else "Liquidity: spread unavailable; score reduced",
        f"Volatility: ATR {atr_pct * 100:.2f}% of price; stop {f['stop_atr']:.1f} ATR, target {f['target_atr']:.1f} ATR",
    ]

    out.update(
        {
            "price": _price(close),
            "change_pct": round(change_pct, 6),
            "score": score,
            "grade": grade,
            "bias": bias,
            "setup": setup,
            "entry": _price(close),
            "stop": _price(stop),
            "target": _price(target),
            "reward_risk": round(rr, 2),
            "atr": _price(atr_v),
            "atr_pct": round(atr_pct, 6),
            "rsi": round(rsi_v, 2),
            "volume_ratio": round(vol_ratio, 3),
            "quote_volume": round(avg_dollar_volume, 2),
            "spread_bps": round(spread_bps, 2) if spread_bps is not None else None,
            "trend": trend,
            "sma20": _price(sma20),
            "sma50": _price(sma50),
            "position_size": round(position_size, 8),
            "position_notional": round(position_notional, 2),
            "risk_amount": round(risk_amount, 2),
            "reasons": reasons,
            "reject_reasons": reject_reasons,
            "eligible": not reject_reasons,
            "extra": {
                "risk_capped": risk_capped,
                "atr_percentile": round(atr_percentile, 3) if atr_percentile is not None else None,
                "n_bars": n_bars,
                "risk_per_unit": _price(stop_distance),
                "score_parts": {
                    "trend": trend_pts, "momentum": mom_pts, "volume": vol_pts,
                    "structure": breakout_pts, "spread": spread_pts, "volatility": vola_pts,
                },
            },
        }
    )
    return out


def _apply_option_overlay(
    base: dict[str, Any],
    summary: dict[str, Any],
    *,
    symbol: str,
    name: str,
    asset_class: str,
    filters: dict[str, Any],
) -> dict[str, Any]:
    """Turn an underlying trend setup into an options structure idea."""
    out = copy.deepcopy(base)
    out["asset_class"] = asset_class
    out["symbol"] = symbol
    out["name"] = name
    is_crypto = asset_class == "crypto_option"
    high_threshold = 0.70 if is_crypto else 0.45
    low_threshold = 0.35 if is_crypto else 0.18
    iv = _num(summary.get("atm_iv"))
    if base.get("bias") == "LONG":
        setup = "Bull Call Spread" if (iv is not None and iv >= high_threshold) else "Long Call"
    else:
        setup = "Bear Put Spread" if (iv is not None and iv >= high_threshold) else "Long Put"
    if iv is None:
        adj = -2.0
    elif iv >= high_threshold:
        adj = -3.0
    elif iv <= low_threshold:
        adj = 4.0
    else:
        adj = 0.0
    new_score = round(min(100.0, max(0.0, float(base.get("score") or 0.0) + adj)), 1)
    out["score"] = new_score
    out["grade"] = grade_for(new_score)
    out["setup"] = setup
    out["extra"] = {
        **dict(base.get("extra") or {}),
        "underlying_setup": base.get("setup"),
        "underlying_symbol": base.get("symbol"),
        "option_metrics": {
            "spot": summary.get("spot"),
            "expiration": summary.get("expiration"),
            "dte": summary.get("dte"),
            "atm_iv": summary.get("atm_iv"),
            "skew": summary.get("skew"),
            "pcr_oi": summary.get("pcr_oi"),
            "pcr_volume": summary.get("pcr_volume"),
            "max_pain": summary.get("max_pain"),
            "expected_move_pct": summary.get("expected_move_pct"),
            "idea": summary.get("idea"),
            "source": summary.get("source"),
            "delayed": summary.get("delayed"),
        },
    }
    reject = [r for r in (base.get("reject_reasons") or []) if not str(r).startswith("score ")]
    if summary.get("error"):
        reject.append(f"options chain unavailable: {summary.get('error')}")
    elif not summary.get("contracts"):
        reject.append("no option quotes in the selected expiry")
    elif iv is None:
        reject.append("ATM implied volatility unavailable")
    if new_score < filters["min_score"]:
        reject.append(f"score {new_score:.1f} is below minimum {filters['min_score']:.0f}")
    reasons = []
    if iv is not None:
        vol_state = "rich" if iv >= high_threshold else ("cheap" if iv <= low_threshold else "mid-range")
        reasons.append(f"{setup}: {vol_state} implied volatility (ATM IV {iv * 100:.1f}%)")
        reasons.append(str(summary.get("idea") or ""))
        parts = []
        if summary.get("pcr_volume") is not None:
            parts.append(f"put/call volume {summary['pcr_volume']:.2f}")
        if summary.get("skew") is not None:
            parts.append(f"25d skew {summary['skew'] * 100:+.1f} vol pts")
        if summary.get("max_pain") is not None:
            parts.append(f"max pain {summary['max_pain']:.4g}")
        if parts:
            reasons.append("Options read: " + ", ".join(parts))
    else:
        reasons.append(f"{setup}: ATM implied volatility unavailable")
    reasons.extend((base.get("reasons") or [])[:4])
    out["reasons"] = [r for r in reasons if r]
    out["reject_reasons"] = list(dict.fromkeys(reject))
    out["eligible"] = not out["reject_reasons"]
    return out


def _scan_spot_task(
    providers: Any,
    inst: Instrument,
    timeframe: str,
    filters: dict[str, Any],
    tickers: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if inst.asset_class == "crypto":
        tf = timeframe if timeframe in {"15m", "1h", "4h", "1d"} else "1h"
        bars = providers.crypto_candles(inst.symbol, tf)
        quote = tickers.get(inst.symbol)
    else:
        tf = "15m" if timeframe == "15m" else ("1h" if timeframe == "1h" else "1d")
        bars = providers.stock_candles(inst.symbol, tf)
        try:
            quote = providers.stock_quote(inst.symbol)
        except Exception:  # noqa: BLE001 - keep the bar-based analysis; spread is marked unavailable
            quote = None
    return analyze_bars(inst.symbol, inst.asset_class, inst.name, tf, bars, quote=quote, filters=filters)


def _scan_option_task(
    providers: Any,
    inst: Instrument,
    timeframe: str,
    filters: dict[str, Any],
    tickers: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    summary = providers.option_summary(inst.asset_class, inst.symbol)
    if summary.get("error"):
        raise RuntimeError(summary["error"])
    spot_symbol, bars = providers.underlying_bars(inst.symbol, timeframe)
    if inst.asset_class == "crypto_option":
        tf = timeframe if timeframe in {"15m", "1h", "4h", "1d"} else "1h"
        quote = tickers.get(spot_symbol)
        spot_class = "crypto"
    else:
        tf = "15m" if timeframe == "15m" else ("1h" if timeframe == "1h" else "1d")
        try:
            quote = providers.stock_quote(spot_symbol)
        except Exception:  # noqa: BLE001
            quote = None
        spot_class = "stock"
    base = analyze_bars(
        spot_symbol, spot_class, inst.name, tf, bars, quote=quote, filters=filters
    )
    return _apply_option_overlay(
        base, summary, symbol=inst.symbol, name=inst.name, asset_class=inst.asset_class, filters=filters
    )


def _candidate_row(scan_id: str, ts: int, c: dict[str, Any]) -> dict[str, Any]:
    row = {"scan_id": scan_id, "ts": ts}
    for key in CANDIDATE_COLUMNS:
        if key in {"scan_id", "ts", "reasons_json", "reject_reasons_json", "extra_json"}:
            continue
        row[key] = c.get(key)
    row["reasons_json"] = json_dumps(c.get("reasons") or [])
    row["reject_reasons_json"] = json_dumps(c.get("reject_reasons") or [])
    row["extra_json"] = json_dumps(c.get("extra") or {})
    return row


def _candidate_from_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    for key, src in (("reasons", "reasons_json"), ("reject_reasons", "reject_reasons_json"), ("extra", "extra_json")):
        raw = out.pop(src, None)
        try:
            out[key] = json_loads(raw, [] if key != "extra" else {})
        except Exception:  # noqa: BLE001
            out[key] = [] if key != "extra" else {}
    out["eligible"] = bool(out.get("eligible"))
    # DuckDB -> pandas turns SQL NULL doubles into NaN; normalize so API JSON stays valid.
    for key, value in list(out.items()):
        if isinstance(value, float) and not math.isfinite(value):
            out[key] = None
    return out


def json_loads(raw: Any, default: Any) -> Any:
    import json

    if raw in (None, ""):
        return default
    return json.loads(raw) if isinstance(raw, str) else raw


def _grade_counts(candidates: list[dict[str, Any]]) -> dict[str, int]:
    counts = {g: 0 for g in ("A+", "A", "B", "C", "D")}
    for c in candidates:
        g = str(c.get("grade") or "D")
        counts[g] = counts.get(g, 0) + 1
    return counts


def _watchlist_instruments(db: Database, classes: tuple[str, ...] = ("stock", "etf")) -> list[Instrument]:
    try:
        frame = db.query("SELECT symbol, asset_class, name FROM watchlist ORDER BY added_at ASC, symbol ASC")
    except Exception:  # noqa: BLE001 - watchlist is optional for scanners
        return []
    out: list[Instrument] = []
    for row in frame.to_dict(orient="records") if not frame.empty else []:
        cls = str(row.get("asset_class") or "").strip().lower()
        if cls not in classes:
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        inst = get_instrument(sym, cls)
        if inst is None:
            continue
        out.append(Instrument(inst.symbol, inst.asset_class, str(row.get("name") or inst.name), inst.provider_symbol, inst.exchange))
    return out


def _default_stock_universe(providers: Any, db: Database, limit: int) -> list[Instrument]:
    """Watchlist + core names + dynamic top US movers + liquid fallback (deduplicated)."""
    watch = _watchlist_instruments(db)
    cap = max(int(limit), len(watch))
    ordered: list[Instrument] = []
    seen: set[str] = set()

    def add(inst: Instrument) -> None:
        sym = str(inst.symbol or "").upper()
        if not sym or sym in seen or len(ordered) >= cap:
            return
        seen.add(sym)
        ordered.append(inst)

    for inst in watch:
        add(inst)
    top: list[Instrument] = []
    top_fn = getattr(providers, "top_stock_universe", None)
    if callable(top_fn):
        try:
            top = list(top_fn(limit=limit) or [])
        except Exception:  # noqa: BLE001 - fall back to the static liquid list
            top = []
    if not top:
        top = liquid_stock_instruments()
    for group in (STOCK_INSTRUMENTS, top, liquid_stock_instruments()):
        for inst in group:
            if len(ordered) >= cap:
                break
            add(inst)
    return ordered


def _default_option_universe(scope: str, db: Database, providers: Any = None) -> list[Instrument]:
    """Option underlyings: crypto pairs, watchlist, top US movers, and preset stock/ETF names."""
    base = option_underlyings_for_scan(scope)
    if scope != "options":
        return base
    crypto = [i for i in base if i.asset_class == "crypto_option"]
    preset = option_underlyings_for_scan("stocks")
    watch_opts = [
        Instrument(w.symbol, "stock_option", f"{w.name} options", w.symbol, "marketdata.app")
        for w in _watchlist_instruments(db)
    ]
    top_opts: list[Instrument] = []
    top_fn = getattr(providers, "top_stock_universe", None)
    if callable(top_fn):
        try:
            top = list(top_fn(limit=12) or [])
        except Exception:  # noqa: BLE001 - fall back to the static presets
            top = []
        for inst in top:
            if inst.asset_class in {"stock", "etf"}:
                top_opts.append(Instrument(inst.symbol, "stock_option", f"{inst.name} options", inst.provider_symbol or inst.symbol, "marketdata.app"))
    merged: list[Instrument] = []
    seen: set[str] = set()
    for inst in (*crypto, *watch_opts, *top_opts, *preset):
        if inst.symbol in seen:
            continue
        seen.add(inst.symbol)
        merged.append(inst)
        if len(merged) >= OPTION_SCAN_LIMIT:
            break
    return merged


def _resolve_symbols(scope: str, raw_symbols: Any) -> tuple[list[Instrument], list[dict[str, Any]]]:
    if raw_symbols in (None, "", []):
        return instruments_for_scan(scope), []
    if isinstance(raw_symbols, str):
        raw_list = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    elif isinstance(raw_symbols, (list, tuple)):
        raw_list = [str(s).strip() for s in raw_symbols if str(s).strip()]
    else:
        raw_list = []
    selected: list[Instrument] = []
    errors: list[dict[str, Any]] = []
    for raw in raw_list:
        if raw.upper() in UNDERLYING_BY_SYMBOL and raw.upper().endswith("-USD"):
            # An option underlying (for example BTC-USD) is handled by the options task.
            if scope == "options":
                selected.append(UNDERLYING_BY_SYMBOL[raw.upper()])
            continue
        inst = get_instrument(raw)
        cls_ok = inst is not None and (
            (inst.asset_class == "crypto" and scope in {"all", "crypto"})
            or (inst.asset_class in {"stock", "etf"} and scope in {"all", "stocks"})
        )
        if cls_ok:
            selected.append(inst)
            continue
        if scope in {"all", "stocks"} and STOCK_SYMBOL_RE.fullmatch(raw.upper()):
            selected.append(Instrument(raw.upper(), "stock", raw.upper(), raw.upper(), "yahoo"))
            continue
        errors.append({"symbol": raw, "error": f"symbol not supported in the {scope} scan scope"})
    return selected, errors


def run_sniper_scan(
    settings: Any,
    db: Database,
    providers: Any,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one scan, persist it, and return eligible setups plus a rejected summary."""
    body = dict(payload or {})
    scope = str(body.get("asset_class") or "all").strip().lower()
    if scope not in VALID_SCOPES:
        raise ValueError("asset_class must be one of: all, crypto, stocks, options")
    timeframe = str(body.get("timeframe") or "auto").strip().lower()
    if timeframe not in VALID_TIMEFRAMES:
        timeframe = "auto"
    raw_filters: dict[str, Any] = {}
    if isinstance(body.get("filters"), dict):
        raw_filters.update(body["filters"])
    for key in DEFAULT_FILTERS:
        if key in body and key not in raw_filters:
            raw_filters[key] = body[key]
    filters = normalize_filters(raw_filters)
    symbols = body.get("symbols")
    raw_limit = _num(body.get("universe_limit"), None)
    universe_limit = None
    if raw_limit is not None:
        universe_limit = int(max(5, min(MAX_UNIVERSE_LIMIT, raw_limit)))

    scan_id = new_id("scan")
    started_ms = utc_now_ms()
    t0 = time.monotonic()
    errors: list[dict[str, Any]] = []
    tasks: list[tuple[str, str, Callable[[], dict[str, Any]]]] = []

    spot_instruments: list[Instrument] = []
    if scope in {"all", "crypto", "stocks"}:
        if symbols in (None, "", []) and scope in {"all", "stocks"}:
            limit = universe_limit or (STOCK_SCAN_LIMIT if scope == "stocks" else ALL_STOCK_SCAN_LIMIT)
            spot_instruments = _default_stock_universe(providers, db, limit)
            if scope == "all":
                spot_instruments = list(CRYPTO_INSTRUMENTS) + spot_instruments
        else:
            spot_instruments, sym_errors = _resolve_symbols(scope, symbols)
            errors.extend(sym_errors)

    option_instruments: list[Instrument] = []
    if scope in {"all", "options"}:
        option_symbols = symbols if symbols not in (None, "", []) else None
        if option_symbols is None:
            option_instruments = _default_option_universe(scope, db, providers)
        else:
            option_instruments = option_underlyings_for_scan("options" if scope == "options" else "all", option_symbols)

    need_crypto = any(i.asset_class == "crypto" for i in spot_instruments) or any(
        i.asset_class == "crypto_option" for i in option_instruments
    )
    tickers: dict[str, dict[str, Any]] = {}
    if need_crypto:
        try:
            tickers = providers.crypto_tickers_map()
        except Exception as exc:  # noqa: BLE001 - per-symbol errors follow
            errors.append({"symbol": "crypto_tickers", "error": str(exc)[:200]})

    for inst in spot_instruments:
        tasks.append(
            (
                inst.symbol,
                inst.asset_class,
                lambda inst=inst: _scan_spot_task(providers, inst, timeframe, filters, tickers),
            )
        )
    for inst in option_instruments:
        tasks.append(
            (
                inst.symbol,
                inst.asset_class,
                lambda inst=inst: _scan_option_task(providers, inst, timeframe, filters, tickers),
            )
        )

    analyzed: list[dict[str, Any]] = []
    if tasks:
        with ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            futures = {pool.submit(fn): (sym, cls) for sym, cls, fn in tasks}
            for fut in as_completed(futures):
                sym, cls = futures[fut]
                try:
                    analyzed.append(fut.result())
                except Exception as exc:  # noqa: BLE001 - record and continue other symbols
                    errors.append({"symbol": sym, "asset_class": cls, "error": str(exc)[:240]})
    if not tasks and not errors:
        errors.append({"symbol": "*", "error": "no instruments matched this scan"})

    analyzed.sort(key=lambda c: (0 if c.get("eligible") else 1, -float(c.get("score") or 0.0), str(c.get("symbol"))))
    eligible = [c for c in analyzed if c.get("eligible")]
    rejected = [c for c in analyzed if not c.get("eligible")]
    if analyzed:
        status = "partial" if errors else "ok"
    else:
        status = "error"
    duration_ms = int((time.monotonic() - t0) * 1000)
    error_text = "; ".join(f"{e.get('symbol')}: {e.get('error')}" for e in errors[:3])[:600] or None
    scan_row = {
        "scan_id": scan_id,
        "ts": started_ms,
        "asset_class": scope,
        "timeframe": timeframe,
        "universe_json": json_dumps([f"{sym}|{cls}" for sym, cls, _ in tasks]),
        "filters_json": json_dumps(filters),
        "status": status,
        "n_scanned": len(tasks),
        "n_candidates": len(eligible),
        "error": error_text,
        "errors_json": json_dumps(errors[:20]),
        "duration_ms": duration_ms,
    }
    rows = [_candidate_row(scan_id, started_ms, c) for c in analyzed]
    with db.session():
        db.insert_rows("terminal_scans", SCAN_COLUMNS, [scan_row])
        if rows:
            db.insert_rows("sniper_candidates", CANDIDATE_COLUMNS, rows)

    return {
        "scan_id": scan_id,
        "ts": started_ms,
        "asset_class": scope,
        "timeframe": timeframe,
        "status": status,
        "n_scanned": len(tasks),
        "n_candidates": len(eligible),
        "n_analyzed": len(analyzed),
        "n_rejected": len(rejected),
        "grade_counts": _grade_counts(eligible),
        "duration_ms": duration_ms,
        "filters": filters,
        "errors": errors,
        "candidates": eligible,
        "rejected": rejected[:12],
        "read_only_market_data": True,
    }


def latest_scan(db: Database, *, limit: int = 60) -> dict[str, Any] | None:
    frame = db.query("SELECT * FROM terminal_scans ORDER BY ts DESC, scan_id DESC LIMIT 1")
    if frame.empty:
        return None
    row = frame.iloc[0].to_dict()
    scan_id = str(row["scan_id"])
    cand_frame = db.query(
        "SELECT * FROM sniper_candidates WHERE scan_id = ? ORDER BY eligible DESC, score DESC, symbol ASC",
        [scan_id],
    )
    candidates = [_candidate_from_row(r) for r in cand_frame.to_dict(orient="records")]
    eligible = [c for c in candidates if c.get("eligible")]
    rejected = [c for c in candidates if not c.get("eligible")]
    out = dict(row)
    out["universe"] = json_loads(out.pop("universe_json", None), [])
    out["filters"] = json_loads(out.pop("filters_json", None), {})
    out["errors"] = json_loads(out.pop("errors_json", None), [])
    out["n_scanned"] = int(out.get("n_scanned") or 0)
    out["n_candidates"] = int(out.get("n_candidates") or 0)
    out["n_rejected"] = len(rejected)
    out["n_analyzed"] = len(candidates)
    out["grade_counts"] = _grade_counts(eligible)
    out["candidates"] = eligible[:limit]
    out["rejected"] = rejected[:12]
    return out


def scan_history(db: Database, *, limit: int = 12) -> list[dict[str, Any]]:
    frame = db.query(
        "SELECT scan_id, ts, asset_class, timeframe, status, n_scanned, n_candidates, error, duration_ms "
        "FROM terminal_scans ORDER BY ts DESC, scan_id DESC LIMIT ?",
        [int(limit)],
    )
    return frame.to_dict(orient="records") if not frame.empty else []


__all__ = [
    "CANDIDATE_COLUMNS",
    "DEFAULT_FILTERS",
    "GRADE_ORDER",
    "SCAN_COLUMNS",
    "analyze_bars",
    "grade_for",
    "grade_rank",
    "latest_scan",
    "normalize_filters",
    "run_sniper_scan",
    "scan_history",
]
