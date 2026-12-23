"""Read-only analysis of a live brokerage account against current scan and watchlist data.

Turns a broker account snapshot (cash, buying power, options level, positions) into a
plain-language affordability view: which Sniper setups and watchlist symbols fit one
live order, what each unit costs, and which broker/platform rules apply. It never
submits orders and does not give investment advice.
"""

from __future__ import annotations

import math
from typing import Any


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _options_level_rank(level: Any) -> int:
    text = str(level or "").strip().upper()
    if not text:
        return 0
    digits = "".join(ch for ch in text if ch.isdigit())
    if digits:
        try:
            return int(digits)
        except ValueError:
            return 0
    if text in {"NONE", "DISABLED", "UNSUPPORTED"}:
        return 0
    return 1 if "OPTION" in text else 0


def _row(
    *,
    symbol: str,
    asset_class: str,
    name: str,
    price: float | None,
    budget: float,
    source: str,
    score: float | None = None,
    grade: str | None = None,
    setup: str | None = None,
    change_pct: float | None = None,
) -> dict[str, Any]:
    cls = str(asset_class or "stock").lower()
    price_num = _num(price)
    if price_num is None or price_num <= 0:
        return {
            "symbol": symbol, "asset_class": cls, "name": name, "price": None,
            "source": source, "score": score, "grade": grade, "setup": setup,
            "change_pct": change_pct, "one_unit_cost": None, "whole_units": 0,
            "fractional_units": None, "suggested_qty": 0.0, "estimated_cost": 0.0,
            "fits_whole_unit": False, "reason": "quote unavailable",
        }
    is_crypto = cls == "crypto"
    if is_crypto:
        whole_units = None
        frac_units = math.floor((budget / price_num) * 1_000_000.0) / 1_000_000.0 if budget > 0 else 0.0
        suggested = frac_units
        est_cost = frac_units * price_num
        fits = frac_units > 0 and est_cost <= budget + 1e-9
        reason = (
            f"fits within ${budget:,.2f} buying power" if fits
            else f"price ${price_num:,.2f} is above ${budget:,.2f} buying power"
        )
    else:
        whole_units = int(math.floor((budget + 1e-9) / price_num)) if budget > 0 else 0
        frac_units = None
        suggested = float(whole_units)
        est_cost = whole_units * price_num
        fits = whole_units > 0
        if fits:
            reason = f"{whole_units} whole unit(s) fit within ${budget:,.2f} buying power"
        else:
            multiple = (price_num / budget) if budget > 0 else None
            if multiple is not None and multiple > 1:
                reason = f"one unit costs ${price_num:,.2f}, {multiple:.1f}x buying power (${budget:,.2f})"
            else:
                reason = f"buying power ${budget:,.2f} is too low for one unit at ${price_num:,.2f}"
    return {
        "symbol": symbol, "asset_class": cls, "name": name, "price": price_num,
        "source": source, "score": score, "grade": grade, "setup": setup,
        "change_pct": change_pct, "one_unit_cost": round(price_num, 4),
        "whole_units": whole_units, "fractional_units": frac_units,
        "suggested_qty": suggested, "estimated_cost": round(est_cost, 2),
        "fits_whole_unit": fits, "reason": reason,
    }


def analyze_live_account(
    account: dict[str, Any] | None,
    *,
    readiness: dict[str, Any] | None = None,
    scan_candidates: list[dict[str, Any]] | None = None,
    watchlist_quotes: list[dict[str, Any]] | None = None,
    max_notional: float = 5000.0,
    account_error: str | None = None,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Return checks, notes, and affordability rows for a live account snapshot."""
    readiness = readiness or {}
    budget = 0.0
    equity = cash = buying_power = None
    options_level = None
    if isinstance(account, dict) and account:
        equity = _num(account.get("equity"))
        cash = _num(account.get("cash"))
        buying_power = _num(account.get("buying_power"))
        options_level = account.get("options_trading_level")
        budget = max(0.0, buying_power if buying_power is not None else (cash or 0.0))
    cap = max(0.0, float(max_notional or 0.0))
    effective_ceiling = min(budget, cap) if cap > 0 else budget

    checks: list[dict[str, Any]] = []
    notes: list[str] = []
    verified = bool(readiness.get("verified_with_credentials"))
    checks.append({
        "key": "credentials",
        "label": "Account access",
        "status": "ok" if verified else "warn",
        "detail": (
            f"Verified with credentials at {readiness.get('credential_test', {}).get('checked_at') or 'last test'}."
            if verified else "Not verified with credentials yet. Run Test connection."
        ),
    })
    if not readiness.get("submit_unlocked"):
        checks.append({
            "key": "gate",
            "label": "Live order gate",
            "status": "blocked",
            "detail": "Live routing is locked by server keys or DESK_LIVE_TRADING.",
        })
    elif not readiness.get("armed"):
        checks.append({
            "key": "session",
            "label": "Live session",
            "status": "warn",
            "detail": "Server gate is unlocked. Arm a short live session before placing an order.",
        })
    else:
        checks.append({
            "key": "session",
            "label": "Live session",
            "status": "ok",
            "detail": "Session is armed. The live limit ticket is enabled with a second real-money confirmation.",
        })

    if not account:
        checks.append({
            "key": "account",
            "label": "Live account",
            "status": "blocked",
            "detail": account_error or "No live account snapshot available. Check server keys.",
        })
        notes.append("No live account data is available. Run Test connection after the server keys are set.")
    else:
        checks.append({
            "key": "buying_power",
            "label": "Buying power",
            "status": "ok" if budget > 0 else "blocked",
            "detail": f"${budget:,.2f} available (broker-reported). Cash ${cash if cash is not None else 0:,.2f} · equity ${equity if equity is not None else 0:,.2f}.",
        })
        if cap > 0:
            binding = "buying power" if budget < cap else "server order cap"
            checks.append({
                "key": "order_ceiling",
                "label": "Order ceiling",
                "status": "ok",
                "detail": f"One live order can use up to ${effective_ceiling:,.2f} (min of buying power and the ${cap:,.2f} server cap). Binding limit: {binding}.",
            })
        rank = _options_level_rank(options_level)
        checks.append({
            "key": "options",
            "label": "Options permission",
            "status": "ok" if rank >= 2 else "warn",
            "detail": (
                f"Account options level {options_level}. The live ticket supports single-leg OCC calls and puts only."
                if rank >= 2 else f"Account options level {options_level or 'unknown'}. Single-leg option orders may be limited."
            ),
        })
        checks.append({
            "key": "order_rules",
            "label": "Order rules",
            "status": "ok",
            "detail": "Limit DAY orders only. Every real-money order needs the session armed and the confirmation checkbox.",
        })
        checks.append({
            "key": "automation",
            "label": "Automation",
            "status": "ok",
            "detail": "Automation rules cannot send live orders. Automated orders stay on the paper ticket.",
        })
        if options_level:
            notes.append(
                f"One option contract costs 100x its per-share premium. With ${budget:,.2f} buying power, "
                f"only contracts at or below ${budget / 100.0:,.2f} per share fit one contract."
            )
        if budget <= 0:
            notes.append("Buying power is $0.00. New buy orders will be rejected until the account has funds.")
        elif equity is not None and equity > 0:
            notes.append(
                f"Account equity is ${equity:,.2f} with ${cash if cash is not None else 0:,.2f} cash. "
                f"The ${cap:,.2f} server cap is larger than buying power, so buying power is the practical limit."
                if cap > budget else
                f"Account equity is ${equity:,.2f} with ${cash if cash is not None else 0:,.2f} cash."
            )
        notes.append("Whole-unit sizing is shown for stocks and ETFs. Fractional quantities depend on broker support.")

    # Opportunities: latest Sniper spot/ETF/crypto candidates merged with watchlist quotes.
    # Without a live account snapshot there is no buying power to analyze, so no rows are shown.
    opportunities: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Keep the 12 best Sniper setups so every watchlist quote (up to 12) also stays visible in the 24-row table.
    for cand in list(scan_candidates or [])[:12] if account else []:
        if not isinstance(cand, dict):
            continue
        cls = str(cand.get("asset_class") or "").lower()
        if cls not in {"stock", "etf", "crypto"}:
            continue
        sym = str(cand.get("symbol") or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        price = _num(cand.get("entry")) or _num(cand.get("price"))
        opportunities.append(_row(
            symbol=sym, asset_class=cls, name=str(cand.get("name") or sym), price=price,
            budget=budget, source="sniper", score=_num(cand.get("score")),
            grade=cand.get("grade"), setup=cand.get("setup"),
            change_pct=_num(cand.get("change_pct")),
        ))
    for quote in (watchlist_quotes or []) if account else []:
        if not isinstance(quote, dict):
            continue
        cls = str(quote.get("asset_class") or "").lower()
        if cls not in {"stock", "etf", "crypto"}:
            continue
        sym = str(quote.get("symbol") or "").upper()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        opportunities.append(_row(
            symbol=sym, asset_class=cls, name=str(quote.get("name") or sym),
            price=_num(quote.get("price")), budget=budget, source="watchlist",
            change_pct=_num(quote.get("change_pct")),
        ))
    opportunities.sort(key=lambda r: (0 if r.get("fits_whole_unit") else 1, 0 if r.get("source") == "sniper" else 1, -(r.get("score") or 0.0), str(r.get("symbol"))))
    fitting = [r for r in opportunities if r.get("fits_whole_unit")]
    if account and opportunities:
        notes.append(
            f"{len(fitting)} of {len(opportunities)} tracked symbol(s) fit within ${budget:,.2f} buying power (whole units for stocks/ETFs, fractional for crypto)."
        )
    return {
        "account": account,
        "account_error": account_error,
        "basis": {
            "equity": equity, "cash": cash, "buying_power": buying_power,
            "max_order_notional": cap, "effective_order_ceiling": round(effective_ceiling, 2),
            "options_level": options_level,
            "options_level_rank": _options_level_rank(options_level),
            "max_option_premium_per_share": round(effective_ceiling / 100.0, 4) if effective_ceiling > 0 else 0.0,
            "currency": (account or {}).get("currency") or "USD",
        },
        "checks": checks,
        "notes": notes,
        "opportunities": opportunities[:40],
        "n_fitting": len(fitting),
        "n_tracked": len(opportunities),
        "as_of": as_of,
        "source": "Public.com account snapshot and public market data",
        "note": "Read-only analysis. Not investment advice. No order is sent from this view without the live ticket, an armed session, and real-money confirmation.",
    }


__all__ = ["analyze_live_account"]
