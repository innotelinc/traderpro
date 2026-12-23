"""Options chain analytics for crypto options (OKX) and US stock options (MarketData.app).

The analytics are descriptive: ATM implied volatility, put/call ratios, 25-delta skew,
max pain, and an expected move. Nothing here is a recommendation or a guarantee.
"""

from __future__ import annotations

import datetime as _dt
import math
import time
from collections import Counter
from typing import Any

DAY_MS = 86_400_000


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _clean_iv(value: Any, *, upper: float = 3.0) -> float | None:
    out = _num(value)
    if out is None or out <= 0 or out > upper:
        return None
    return out


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _empty(symbol: str, asset_class: str, source: str, error: str) -> dict[str, Any]:
    return {
        "underlying": symbol,
        "asset_class": asset_class,
        "source": source,
        "delayed": asset_class == "stock_option",
        "error": error,
        "spot": None,
        "expiration": None,
        "dte": None,
        "expirations": [],
        "atm_iv": None,
        "skew": None,
        "skew_basis": None,
        "pcr_oi": None,
        "pcr_volume": None,
        "max_pain": None,
        "max_pain_basis": None,
        "expected_move": None,
        "expected_move_pct": None,
        "total_oi": None,
        "total_volume": None,
        "call_oi": None,
        "put_oi": None,
        "call_volume": None,
        "put_volume": None,
        "idea": "Options data unavailable",
        "idea_detail": error,
        "tags": [],
        "contracts": [],
        "notes": "",
        "data_ts": None,
        "premium_unit": "USD per share; one contract covers 100 shares" if asset_class == "stock_option" else "coin premium per contract",
    }


def _summarize(
    symbol: str,
    asset_class: str,
    contracts: list[dict[str, Any]],
    spot: float | None,
    *,
    source: str,
    delayed: bool,
    expirations: list[int] | None,
    data_ts: int | None,
    notes: str,
    premium_unit: str,
) -> dict[str, Any]:
    now_ms = int(time.time() * 1000)
    if not contracts:
        return _empty(symbol, asset_class, source, "no option contracts returned")
    if spot is None or not math.isfinite(spot) or spot <= 0:
        prices = [c["underlying_price"] for c in contracts if c.get("underlying_price")]
        spot = _mean([float(p) for p in prices]) if prices else None
    if spot is None or spot <= 0:
        return _empty(symbol, asset_class, source, "underlying price unavailable")

    expiry_counts = Counter(c["expiration"] for c in contracts if c.get("expiration"))
    expiration = expiry_counts.most_common(1)[0][0] if expiry_counts else None
    dtes = [int(c["dte"]) for c in contracts if c.get("dte") is not None]
    if dtes:
        dte = int(sorted(dtes)[len(dtes) // 2])
    elif expiration:
        dte = max(0, int(math.ceil((expiration - now_ms) / DAY_MS)))
    else:
        dte = None

    calls = [c for c in contracts if c.get("side") == "call"]
    puts = [c for c in contracts if c.get("side") == "put"]

    call_volume = sum(float(c.get("volume") or 0.0) for c in calls)
    put_volume = sum(float(c.get("volume") or 0.0) for c in puts)
    has_oi = any(c.get("open_interest") is not None for c in contracts)
    call_oi = sum(float(c.get("open_interest") or 0.0) for c in calls) if has_oi else None
    put_oi = sum(float(c.get("open_interest") or 0.0) for c in puts) if has_oi else None
    pcr_volume = (put_volume / call_volume) if call_volume > 0 else None
    pcr_oi = (put_oi / call_oi) if (has_oi and call_oi and call_oi > 0) else None

    # ATM implied volatility: nearest strike to spot, average valid call/put IVs.
    iv_contracts = [c for c in contracts if _clean_iv(c.get("iv")) is not None]
    atm_iv: float | None = None
    if iv_contracts:
        nearest = min(contracts, key=lambda c: abs(float(c["strike"]) - spot))
        near = [c for c in iv_contracts if abs(float(c["strike"]) - float(nearest["strike"])) <= max(spot * 0.01, 1e-9)]
        vals = [_clean_iv(c.get("iv")) for c in near]
        vals = [v for v in vals if v is not None]
        if not vals:
            closest_iv = min(iv_contracts, key=lambda c: abs(float(c["strike"]) - spot))
            value = _clean_iv(closest_iv.get("iv"))
            vals = [value] if value is not None else []
        atm_iv = _mean(vals)

    # 25-delta skew: put IV minus call IV, using contracts closest to +/-0.25 delta.
    skew: float | None = None
    skew_basis = "25-delta"
    put_iv = _iv_near_delta(puts, -0.25)
    call_iv = _iv_near_delta(calls, 0.25)
    if put_iv is not None and call_iv is not None:
        skew = put_iv - call_iv
    else:
        # Fallback: average OTM put IV (92-98% of spot) minus OTM call IV (102-108%).
        otm_puts = [
            _clean_iv(c.get("iv")) for c in puts
            if spot * 0.92 <= float(c["strike"]) <= spot * 0.98
        ]
        otm_calls = [
            _clean_iv(c.get("iv")) for c in calls
            if spot * 1.02 <= float(c["strike"]) <= spot * 1.08
        ]
        pvals = [v for v in otm_puts if v is not None]
        cvals = [v for v in otm_calls if v is not None]
        if pvals and cvals:
            skew = _mean(pvals) - _mean(cvals)
            skew_basis = "OTM 2-8%"

    expected_move = (spot * atm_iv * math.sqrt(max(dte or 1, 1) / 365.0)) if atm_iv is not None else None
    expected_move_pct = (expected_move / spot) if expected_move is not None and spot > 0 else None

    # Max pain: strike where total option value paid at expiry is smallest.
    max_pain: float | None = None
    max_pain_basis: str | None = None
    basis_key: str | None = None
    if has_oi and (call_oi or 0) + (put_oi or 0) > 0:
        basis_key = "open_interest"
    elif call_volume + put_volume > 0:
        basis_key = "volume"
    if basis_key is not None:
        all_strikes = sorted({float(c["strike"]) for c in contracts})
        candidates = [s for s in all_strikes if spot * 0.75 <= s <= spot * 1.25] or all_strikes
        best_strike, best_pain = None, math.inf
        for s in candidates:
            pain = 0.0
            for c in calls:
                basis = float(c.get("open_interest") or 0.0) if basis_key == "open_interest" else float(c.get("volume") or 0.0)
                pain += basis * max(0.0, s - float(c["strike"]))
            for c in puts:
                basis = float(c.get("open_interest") or 0.0) if basis_key == "open_interest" else float(c.get("volume") or 0.0)
                pain += basis * max(0.0, float(c["strike"]) - s)
            if pain < best_pain - 1e-9:
                best_pain, best_strike = pain, s
        max_pain = best_strike
        max_pain_basis = basis_key

    # Chain table: up to 9 strikes nearest spot for each side.
    def _select(side_contracts: list[dict[str, Any]], limit: int = 9) -> list[dict[str, Any]]:
        ordered = sorted(side_contracts, key=lambda c: (abs(float(c["strike"]) - spot), float(c["strike"])))
        return sorted(ordered[:limit], key=lambda c: float(c["strike"]))

    table = _select(calls) + _select(puts)
    cleaned: list[dict[str, Any]] = []
    for c in table:
        bid, ask = c.get("bid"), c.get("ask")
        mid = ((bid + ask) / 2.0) if bid is not None and ask is not None and bid > 0 and ask >= bid else c.get("mid")
        iv_clean = _clean_iv(c.get("iv"))
        cleaned.append(
            {
                "contract": str(c.get("contract") or ""),
                "side": c.get("side"),
                "strike": round(float(c["strike"]), 4),
                "expiration": int(c["expiration"]) if c.get("expiration") else None,
                "bid": bid,
                "ask": ask,
                "mid": round(float(mid), 8) if mid is not None else None,
                "last": c.get("last"),
                "iv": round(float(iv_clean), 6) if iv_clean is not None else None,
                "delta": round(float(c["delta"]), 5) if c.get("delta") is not None else None,
                "gamma": round(float(c["gamma"]), 6) if c.get("gamma") is not None else None,
                "theta": round(float(c["theta"]), 6) if c.get("theta") is not None else None,
                "vega": round(float(c["vega"]), 6) if c.get("vega") is not None else None,
                "volume": float(c.get("volume") or 0.0),
                "open_interest": float(c["open_interest"]) if c.get("open_interest") is not None else None,
            }
        )

    high_threshold = 0.70 if asset_class == "crypto_option" else 0.45
    low_threshold = 0.35 if asset_class == "crypto_option" else 0.18
    tags: list[str] = []
    if atm_iv is None:
        iv_title = "Implied volatility unavailable"
        iv_detail = "Valid IV quotes were not present in this chain."
        tags.append("IV n/a")
    elif atm_iv >= high_threshold:
        iv_title = "Elevated implied volatility"
        iv_detail = (
            f"ATM IV is about {atm_iv * 100:.1f}%. Long premium is expensive here; "
            "defined-risk debit spreads may fit better than outright long options."
        )
        tags.append("High IV")
    elif atm_iv <= low_threshold:
        iv_title = "Low implied volatility"
        iv_detail = (
            f"ATM IV is about {atm_iv * 100:.1f}%. Options are relatively cheap, so long premium "
            "or breakout structures may fit better than premium selling."
        )
        tags.append("Low IV")
    else:
        iv_title = "Balanced implied volatility"
        iv_detail = f"ATM IV is about {atm_iv * 100:.1f}%, inside the mid range."
        tags.append("Mid IV")

    if skew is not None:
        if skew > 0.05:
            skew_detail = "Puts trade richer than calls (downside protection demand)."
            tags.append("Put skew")
        elif skew < -0.05:
            skew_detail = "Calls trade richer than puts (upside demand)."
            tags.append("Call skew")
        else:
            skew_detail = "Put/call skew is near balance."
            tags.append("Flat skew")
    else:
        skew_detail = "Skew needs valid IV and delta quotes on both sides."

    pcr_used = pcr_oi if pcr_oi is not None else pcr_volume
    if pcr_used is not None:
        if pcr_used >= 1.2:
            flow_detail = f"Put/call ratio is {pcr_used:.2f}: positioning leans defensive."
        elif pcr_used <= 0.7:
            flow_detail = f"Put/call ratio is {pcr_used:.2f}: positioning leans call-heavy."
        else:
            flow_detail = f"Put/call ratio is {pcr_used:.2f}: positioning is fairly balanced."
        tags.append(f"PCR {pcr_used:.2f}")
    else:
        flow_detail = "Put/call ratio is unavailable because the call side has no volume or open interest."

    return {
        "underlying": symbol,
        "asset_class": asset_class,
        "source": source,
        "delayed": delayed,
        "error": None,
        "spot": round(float(spot), 6),
        "expiration": int(expiration) if expiration else None,
        "dte": dte,
        "expirations": sorted(int(x) for x in (expirations or []))[:24],
        "atm_iv": round(atm_iv, 6) if atm_iv is not None else None,
        "skew": round(skew, 6) if skew is not None else None,
        "skew_basis": skew_basis if skew is not None else None,
        "pcr_oi": round(pcr_oi, 4) if pcr_oi is not None else None,
        "pcr_volume": round(pcr_volume, 4) if pcr_volume is not None else None,
        "max_pain": round(max_pain, 4) if max_pain is not None else None,
        "max_pain_basis": max_pain_basis,
        "expected_move": round(expected_move, 6) if expected_move is not None else None,
        "expected_move_pct": round(expected_move_pct, 6) if expected_move_pct is not None else None,
        "total_oi": round(call_oi + put_oi, 4) if has_oi and call_oi is not None and put_oi is not None else None,
        "total_volume": round(call_volume + put_volume, 4),
        "call_oi": round(call_oi, 4) if call_oi is not None else None,
        "put_oi": round(put_oi, 4) if put_oi is not None else None,
        "call_volume": round(call_volume, 4),
        "put_volume": round(put_volume, 4),
        "idea": iv_title,
        "idea_detail": " ".join([iv_detail, skew_detail, flow_detail]),
        "tags": tags,
        "contracts": cleaned,
        "notes": notes,
        "premium_unit": premium_unit,
        "data_ts": data_ts,
    }


def _iv_near_delta(side_contracts: list[dict[str, Any]], target_delta: float) -> float | None:
    best: tuple[float, float] | None = None
    for c in side_contracts:
        iv = _clean_iv(c.get("iv"))
        delta = _num(c.get("delta"))
        if iv is None or delta is None:
            continue
        dist = abs(delta - target_delta)
        if dist > 0.35:
            continue
        if best is None or dist < best[0]:
            best = (dist, iv)
    return best[1] if best else None


def _first_valid(arrays: dict[str, Any], key: str) -> float | None:
    arr = arrays.get(key)
    if isinstance(arr, list):
        for v in arr:
            x = _num(v)
            if x is not None:
                return x
    return None


def summarize_stock_chain(
    symbol: str,
    payload: dict[str, Any],
    *,
    expirations: list[str] | None = None,
    source: str = "marketdata.app",
) -> dict[str, Any]:
    """Analyze a MarketData.app column-oriented option-chain payload."""
    sym = str(symbol or "").upper()
    if not isinstance(payload, dict) or payload.get("s") not in (None, "ok"):
        msg = str(payload.get("errmsg") if isinstance(payload, dict) else "invalid payload")[:200]
        return _empty(sym, "stock_option", source, f"options feed error: {msg or 'not ok'}")
    strikes = payload.get("strike")
    if not isinstance(strikes, list) or not strikes:
        return _empty(sym, "stock_option", source, "no option contracts returned")

    def col(key: str, index: int) -> Any:
        arr = payload.get(key)
        return arr[index] if isinstance(arr, list) and index < len(arr) else None

    now_s = time.time()
    contracts: list[dict[str, Any]] = []
    for i in range(len(strikes)):
        strike = _num(col("strike", i))
        if strike is None or strike <= 0:
            continue
        side_raw = str(col("side", i) or "").lower()
        side = "call" if side_raw.startswith("c") else ("put" if side_raw.startswith("p") else side_raw)
        if side not in {"call", "put"}:
            continue
        exp = _num(col("expiration", i))
        exp_ms = int(exp * 1000) if exp is not None and exp < 1e11 else (int(exp) if exp is not None else None)
        dte_raw = _num(col("dte", i))
        dte = int(dte_raw) if dte_raw is not None else (
            max(0, int(math.ceil((exp_ms - now_s * 1000) / DAY_MS))) if exp_ms else None
        )
        bid = _num(col("bid", i))
        ask = _num(col("ask", i))
        last = _num(col("last", i))
        mid = _num(col("mid", i))
        if mid is None and bid is not None and ask is not None and bid > 0 and ask >= bid:
            mid = (bid + ask) / 2.0
        contracts.append(
            {
                "contract": str(col("optionSymbol", i) or f"{sym}-{strike}-{side}"),
                "side": side,
                "strike": strike,
                "expiration": exp_ms,
                "dte": dte,
                "bid": bid,
                "ask": ask,
                "last": last,
                "mid": mid,
                "volume": _num(col("volume", i)) or 0.0,
                "open_interest": _num(col("openInterest", i)),
                "iv": _num(col("iv", i)),
                "delta": _num(col("delta", i)),
                "gamma": _num(col("gamma", i)),
                "theta": _num(col("theta", i)),
                "vega": _num(col("vega", i)),
                "underlying_price": _num(col("underlyingPrice", i)),
            }
        )

    spot = _first_valid(payload, "underlyingPrice")
    updated = _first_valid(payload, "updated")
    data_ts = int(updated * 1000) if updated is not None and updated < 1e11 else (int(updated) if updated is not None else None)
    exp_ts: list[int] = []
    for raw in expirations or []:
        try:
            parts = str(raw).split("-")
            if len(parts) == 3:
                dt = _dt.datetime(int(parts[0]), int(parts[1]), int(parts[2]), tzinfo=_dt.timezone.utc)
                exp_ts.append(int(dt.timestamp() * 1000))
        except (TypeError, ValueError):
            continue
    for c in contracts:
        if c.get("expiration") and c["expiration"] not in exp_ts:
            exp_ts.append(c["expiration"])
    notes = (
        "US stock/ETF options via MarketData.app public free tier. Quotes may be delayed. "
        "Premiums are per share; multiply by 100 for one contract."
    )
    return _summarize(
        sym, "stock_option", contracts, spot,
        source=source, delayed=True, expirations=exp_ts, data_ts=data_ts,
        notes=notes, premium_unit="USD per share; one contract covers 100 shares",
    )


def summarize_yahoo_stock_chain(
    symbol: str,
    payload: dict[str, Any],
    *,
    expiration: str | None = None,
    source: str = "yahoo_finance",
) -> dict[str, Any]:
    """Analyze a Yahoo Finance v7 options payload.

    Yahoo supplies implied volatility and open interest but no greeks, so 25-delta skew is
    unavailable and the summary falls back to the OTM 2-8% implied-volatility skew.
    """
    sym = str(symbol or "").upper()
    chain_root = payload.get("optionChain") if isinstance(payload, dict) else None
    results = chain_root.get("result") if isinstance(chain_root, dict) else None
    result = results[0] if isinstance(results, list) and results and isinstance(results[0], dict) else None
    if result is None:
        err = ""
        if isinstance(chain_root, dict) and isinstance(chain_root.get("error"), dict):
            err = str(chain_root["error"].get("description") or "")[:160]
        return _empty(sym, "stock_option", source, f"Yahoo options feed error: {err or 'no chain returned'}")

    exp_ts_all = [int(x) for x in (result.get("expirationDates") or []) if _num(x)]
    entries = [o for o in (result.get("options") or []) if isinstance(o, dict)]
    entry: dict[str, Any] | None = None
    if expiration:
        try:
            wanted = int(
                _dt.datetime.strptime(str(expiration), "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).timestamp()
            )
        except (TypeError, ValueError):
            wanted = None
        if wanted is not None:
            entry = next((o for o in entries if int(_num(o.get("expirationDate")) or 0) == wanted), None)
    if entry is None and entries:
        entry = entries[0]
    if not isinstance(entry, dict):
        return _empty(sym, "stock_option", source, "Yahoo options chain is empty")

    quote = result.get("quote") if isinstance(result.get("quote"), dict) else {}
    spot = _num(quote.get("regularMarketPrice"))
    rows: list[tuple[str, dict[str, Any]]] = []
    for key, side in (("calls", "call"), ("puts", "put")):
        for contract in entry.get(key) or []:
            if isinstance(contract, dict):
                rows.append((side, contract))
    if not rows:
        return _empty(sym, "stock_option", source, "no option contracts returned")

    n = len(rows)
    iv_values: list[float | None] = []
    for _, contract in rows:
        bid = _num(contract.get("bid"))
        ask = _num(contract.get("ask"))
        quoted = bid is not None and ask is not None and bid > 0 and ask >= bid
        # Outside US market hours Yahoo often returns zero bids and placeholder IVs (e.g. 0.0039).
        iv = _clean_iv(contract.get("impliedVolatility")) if quoted else None
        iv_values.append(iv if iv is not None and iv >= 0.01 else None)
    columns: dict[str, Any] = {
        "s": "ok",
        "strike": [_num(c.get("strike")) for _, c in rows],
        "side": [side for side, _ in rows],
        "expiration": [_num(c.get("expiration")) for _, c in rows],
        "bid": [_num(c.get("bid")) for _, c in rows],
        "ask": [_num(c.get("ask")) for _, c in rows],
        "last": [_num(c.get("lastPrice")) for _, c in rows],
        "volume": [_num(c.get("volume")) or 0.0 for _, c in rows],
        "openInterest": [_num(c.get("openInterest")) for _, c in rows],
        "iv": iv_values,
        "optionSymbol": [str(c.get("contractSymbol") or "") for _, c in rows],
        "underlyingPrice": [spot] * n if spot is not None else [],
    }
    updated = _num(quote.get("regularMarketTime"))
    if updated is not None:
        columns["updated"] = [updated] * n
    exps = [_dt.datetime.fromtimestamp(ts, tz=_dt.timezone.utc).strftime("%Y-%m-%d") for ts in exp_ts_all]
    summary = summarize_stock_chain(sym, columns, expirations=exps, source=source)
    if not summary.get("error"):
        summary["delayed"] = True
        summary["notes"] = (
            "US stock/ETF options via Yahoo Finance public endpoint. Quotes may be delayed; "
            "when the US market is closed, bids and implied volatility can be zero or stale. "
            "Greeks are not provided; skew uses OTM implied volatility. "
            "Premiums are per share; multiply by 100 for one contract."
        )
    return summary


def summarize_crypto_chain(
    underlying: str,
    instruments: list[dict[str, Any]],
    tickers: list[dict[str, Any]],
    summaries: list[dict[str, Any]],
    *,
    spot: float | None,
    now_ms: int | None = None,
    source: str = "okx",
    expiration: str | None = None,
) -> dict[str, Any]:
    """Analyze OKX coin-margined crypto options for the nearest or selected expiry."""
    sym = str(underlying or "").upper()
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    ticker_by_id = {str(t.get("instId")): t for t in tickers if isinstance(t, dict)}
    summary_by_id = {str(s.get("instId")): s for s in summaries if isinstance(s, dict)}
    family = [i for i in instruments if isinstance(i, dict) and str(i.get("instFamily") or i.get("uly") or "") == sym]
    if not family:
        return _empty(sym, "crypto_option", source, f"no OKX option instruments for {sym}")
    all_expiries = sorted({int(_num(i.get("expTime")) or 0) for i in family if _num(i.get("expTime"))})
    active = [e for e in all_expiries if e > now - 3_600_000]
    selected_expiry: int | None = None
    if expiration:
        try:
            wanted_date = _dt.datetime.strptime(str(expiration)[:10], "%Y-%m-%d").date()
        except ValueError:
            wanted_date = None
        if wanted_date is not None:
            matches = [
                e for e in all_expiries
                if _dt.datetime.fromtimestamp(e / 1000.0, tz=_dt.timezone.utc).date() == wanted_date
            ]
            if matches:
                live_matches = [e for e in matches if e > now - 3_600_000]
                selected_expiry = live_matches[0] if live_matches else matches[0]
    if selected_expiry is None:
        selected_expiry = active[0] if active else (all_expiries[0] if all_expiries else None)
    if selected_expiry is None:
        return _empty(sym, "crypto_option", source, "no expirations listed")

    contracts: list[dict[str, Any]] = []
    for inst in family:
        if int(_num(inst.get("expTime")) or 0) != selected_expiry:
            continue
        inst_id = str(inst.get("instId") or "")
        tick = ticker_by_id.get(inst_id)
        if tick is None:
            continue
        opt_type = str(inst.get("optType") or "").upper()
        side = "call" if opt_type == "C" else ("put" if opt_type == "P" else None)
        if side is None:
            continue
        strike = _num(inst.get("strike"))
        if strike is None:
            strike = _num(inst.get("stk"))  # OKX instruments use "stk" for option strike
        if strike is None or strike <= 0:
            continue
        smy = summary_by_id.get(inst_id, {})
        bid = _num(tick.get("bidPx"))
        ask = _num(tick.get("askPx"))
        last = _num(tick.get("last"))
        mid = ((bid + ask) / 2.0) if bid is not None and ask is not None and bid > 0 and ask >= bid else None
        dte = max(0, int(math.ceil((selected_expiry - now) / DAY_MS)))
        contracts.append(
            {
                "contract": inst_id,
                "side": side,
                "strike": strike,
                "expiration": selected_expiry,
                "dte": dte,
                "bid": bid,
                "ask": ask,
                "last": last,
                "mid": mid,
                "volume": _num(tick.get("vol24h")) or 0.0,
                "open_interest": None,
                "iv": _num(smy.get("markVol")),
                "delta": _num(smy.get("delta")),
                "gamma": _num(smy.get("gamma")),
                "theta": _num(smy.get("theta")),
                "vega": _num(smy.get("vega")),
                "underlying_price": spot,
            }
        )

    if spot is None or spot <= 0:
        fwd = [c for c in (_num(s.get("fwdPx")) for s in summaries) if c]
        spot = _mean(fwd) if fwd else None
    exp_ts = [e for e in all_expiries if e > now - DAY_MS]
    if selected_expiry not in exp_ts:
        exp_ts.append(selected_expiry)
    exp_ts = sorted(set(exp_ts))[:24]
    notes = (
        "OKX coin-margined crypto options; premiums are quoted in the base coin (for example BTC). "
        "Open interest is not in the public option summary feed, so put/call ratios use volume."
    )
    return _summarize(
        sym, "crypto_option", contracts, spot,
        source=source, delayed=False, expirations=exp_ts, data_ts=now,
        notes=notes, premium_unit="coin premium per contract",
    )


__all__ = ["summarize_crypto_chain", "summarize_stock_chain", "summarize_yahoo_stock_chain"]
