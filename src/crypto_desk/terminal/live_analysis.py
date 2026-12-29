"""Read-only analysis of a live brokerage account against current scan and watchlist data.

Turns a broker account snapshot (cash, buying power, options level, positions) into a
plain-language affordability view: which Sniper setups and watchlist symbols fit one
live order, what each unit costs, and which broker/platform rules apply. It never
submits orders and does not give investment advice.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from .universe import parse_option_occ


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


BUYING_POWER_BUFFER_PCT = 0.02
BUYING_POWER_BUFFER_MIN = 0.25


def usable_buying_power(buying_power: Any, cash: Any = None) -> tuple[float, float]:
    """Return (usable buying power, safety buffer) for order sizing.

    Public.com can require a little more than the order notional to cover initial
    requirements. Sizing against 98% of buying power (at least $0.25, capped at 25%
    of very small balances) keeps orders inside the broker requirement.
    """
    raw = _num(buying_power)
    if raw is None:
        raw = _num(cash)
    raw = max(0.0, raw or 0.0)
    if raw <= 0:
        return 0.0, 0.0
    reserve = min(max(raw * BUYING_POWER_BUFFER_PCT, BUYING_POWER_BUFFER_MIN), raw * 0.25)
    return max(0.0, raw - reserve), reserve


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


def _expiry_iso(expiration: Any, dte: Any = None, now_ms: int | None = None) -> str | None:
    try:
        ts = int(float(expiration))
    except (TypeError, ValueError):
        return None
    if ts > 0:
        return datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc).date().isoformat()
    return None


def _option_row(
    raw: dict[str, Any],
    *,
    option_budget: float,
    max_loss_cap: float,
) -> dict[str, Any] | None:
    contract = str(raw.get("contract") or raw.get("symbol") or "").strip().upper()
    if not contract:
        return None
    side = str(raw.get("side") or raw.get("right") or "").strip().lower()
    if side not in {"call", "put"}:
        occ = parse_option_occ(contract)
        if occ is not None:
            side = str(occ.get("right") or side).lower()
    strike = _num(raw.get("strike"))
    if side not in {"call", "put"} or strike is None or strike <= 0:
        return None
    ask = _num(raw.get("ask"))
    bid = _num(raw.get("bid"))
    mid = _num(raw.get("mid"))
    last = _num(raw.get("last"))
    if mid is None and bid is not None and ask is not None and bid > 0 and ask >= bid:
        mid = (bid + ask) / 2.0
    premium = None
    for candidate in (ask, mid, last):
        if candidate is not None and candidate > 0:
            premium = float(candidate)
            break
    dte_raw = _num(raw.get("dte"))
    expiration_ms = raw.get("expiration")
    expiry = _expiry_iso(expiration_ms)
    if expiry is None:
        occ = parse_option_occ(contract)
        expiry = str(occ["expiration"]) if occ is not None else None
    dte = int(dte_raw) if dte_raw is not None else None
    if dte is None and expiry is not None:
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
            dte = max(0, (exp_date - datetime.now(timezone.utc).date()).days)
        except ValueError:
            dte = None
    occ = parse_option_occ(contract)
    live_eligible = occ is not None
    base = {
        "contract": contract,
        "underlying": str(raw.get("underlying") or (occ or {}).get("underlying") or "").upper(),
        "side": side,
        "strike": round(float(strike), 4),
        "expiration": expiry,
        "expiration_ms": int(float(expiration_ms)) if _num(expiration_ms) is not None else None,
        "dte": dte,
        "bid": round(bid, 4) if bid is not None else None,
        "ask": round(ask, 4) if ask is not None else None,
        "mid": round(mid, 4) if mid is not None else None,
        "last": round(last, 4) if last is not None else None,
        "premium_per_share": round(premium, 4) if premium is not None else None,
        "premium_per_contract": round(premium * 100.0, 2) if premium is not None else None,
        "breakeven": round(strike + premium if side == "call" else strike - premium, 4) if premium is not None else None,
        "max_loss_per_contract": round(premium * 100.0, 2) if premium is not None else None,
        "contracts_affordable": 0,
        "suggested_contracts": 0,
        "estimated_cost": 0.0,
        "max_loss": 0.0,
        "defined_risk": True,
        "live_ticket_eligible": live_eligible,
        "fits": False,
        "reason": "premium quote unavailable",
    }
    if premium is None or premium <= 0:
        return base
    per_contract = premium * 100.0
    affordable = int(math.floor((option_budget + 1e-9) / per_contract)) if option_budget > 0 else 0
    limit_reason = ""
    if max_loss_cap > 0 and affordable > 0:
        affordable_cap = int(math.floor((max_loss_cap + 1e-9) / per_contract))
        if affordable_cap < affordable:
            affordable = affordable_cap
            limit_reason = f" (defined-risk max-loss cap ${max_loss_cap:,.2f})"
    estimated = affordable * per_contract
    if affordable > 0:
        reason = (
            f"{affordable} contract(s) fit; each costs ${per_contract:,.2f} (premium ${premium:,.2f} x 100), "
            f"max loss ${estimated:,.2f} within ${option_budget:,.2f} usable budget{limit_reason}"
        )
    else:
        multiple = (per_contract / option_budget) if option_budget > 0 else None
        reason = (
            f"one contract costs ${per_contract:,.2f}, {multiple:.1f}x usable budget (${option_budget:,.2f})"
            if multiple is not None and multiple > 1
            else f"usable budget ${option_budget:,.2f} is below one contract at ${per_contract:,.2f}"
        )
    if not live_eligible:
        reason += "; informational only — not an OCC stock option symbol, so the live ticket cannot place it"
    base.update({
        "contracts_affordable": affordable,
        "suggested_contracts": affordable if live_eligible else 0,
        "estimated_cost": round(estimated, 2) if live_eligible else 0.0,
        "max_loss": round(estimated, 2) if live_eligible else 0.0,
        "fits": bool(live_eligible and affordable > 0),
        "reason": reason,
    })
    return base


def analyze_live_account(
    account: dict[str, Any] | None,
    *,
    readiness: dict[str, Any] | None = None,
    scan_candidates: list[dict[str, Any]] | None = None,
    watchlist_quotes: list[dict[str, Any]] | None = None,
    option_contracts: list[dict[str, Any]] | None = None,
    max_notional: float = 5000.0,
    options_max_loss: float = 500.0,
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
        budget, bp_buffer = usable_buying_power(buying_power, cash)
    else:
        bp_buffer = 0.0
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
            "detail": (
                f"${buying_power if buying_power is not None else 0:,.2f} broker-reported buying power; "
                f"${budget:,.2f} usable after a ${bp_buffer:,.2f} safety buffer for broker initial requirements. "
                f"Cash ${cash if cash is not None else 0:,.2f} · equity ${equity if equity is not None else 0:,.2f}."
            ),
        })
        if cap > 0:
            binding = "buying power" if budget < cap else "server order cap"
            checks.append({
                "key": "order_ceiling",
                "label": "Order ceiling",
                "status": "ok",
                "detail": f"One live order can use up to ${effective_ceiling:,.2f} (min of usable buying power ${budget:,.2f} and the ${cap:,.2f} server cap). Binding limit: {binding}.",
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
                f"One option contract costs 100x its per-share premium. With ${budget:,.2f} usable buying power, "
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
        if bp_buffer > 0:
            notes.append(
                f"Sizing keeps a ${bp_buffer:,.2f} safety buffer below buying power because brokers can "
                "require a little more than the order notional to cover initial requirements."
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

    # Single-leg options affordability: premium, breakeven, max loss, expiry, contracts that fit.
    options_cap = max(0.0, float(options_max_loss or 0.0))
    option_budget = effective_ceiling
    if options_cap > 0:
        option_budget = min(option_budget, options_cap)
    option_rows: list[dict[str, Any]] = []
    if account:
        seen_contracts: set[str] = set()
        for raw in option_contracts or []:
            if not isinstance(raw, dict):
                continue
            row = _option_row(raw, option_budget=option_budget, max_loss_cap=options_cap)
            if row is None or row["contract"] in seen_contracts:
                continue
            seen_contracts.add(row["contract"])
            option_rows.append(row)
        option_rows.sort(key=lambda r: (
            0 if r["fits"] else 1,
            0 if r.get("live_ticket_eligible") else 1,
            r.get("premium_per_contract") if r.get("premium_per_contract") is not None else 10**12,
            str(r.get("contract")),
        ))
        if option_rows:
            option_fitting = [r for r in option_rows if r["fits"]]
            notes.append(
                f"{len(option_fitting)} of {len(option_rows)} single-leg option contract(s) fit within "
                f"${option_budget:,.2f} usable option budget (single-leg long premium is the defined max loss)."
            )
    option_fitting = [r for r in option_rows if r.get("fits") and r.get("live_ticket_eligible")]
    return {
        "account": account,
        "account_error": account_error,
        "basis": {
            "equity": equity, "cash": cash, "buying_power": buying_power,
            "usable_buying_power": round(budget, 2),
            "buying_power_buffer": round(bp_buffer, 2),
            "buying_power_buffer_pct": BUYING_POWER_BUFFER_PCT,
            "max_order_notional": cap, "effective_order_ceiling": round(effective_ceiling, 2),
            "options_level": options_level,
            "options_level_rank": _options_level_rank(options_level),
            "max_option_premium_per_share": round(effective_ceiling / 100.0, 4) if effective_ceiling > 0 else 0.0,
            "options_budget": round(option_budget, 2),
            "options_max_loss_cap": round(options_cap, 2),
            "option_premium_budget_per_share": round(option_budget / 100.0, 4) if option_budget > 0 else 0.0,
            "currency": (account or {}).get("currency") or "USD",
        },
        "checks": checks,
        "notes": notes,
        "opportunities": opportunities[:40],
        "option_contracts": option_rows[:30],
        "n_option_contracts": len(option_rows),
        "n_option_fitting": len(option_fitting),
        "n_fitting": len(fitting),
        "n_tracked": len(opportunities),
        "as_of": as_of,
        "source": "Public.com account snapshot and public market data",
        "note": "Read-only analysis. Not investment advice. No order is sent from this view without the live ticket, an armed session, and real-money confirmation.",
    }


__all__ = ["analyze_live_account", "usable_buying_power"]
