"""Simulated order ticket ("Ticket book") with costs, cash, positions, and realized PnL.

The ticket is a separate paper ledger from the strategy paper account. Market orders and
marketable limit orders fill against the current public top of book. Resting limit orders
are recorded as open and fill later on order sync (manual sync, automation, or the background
paper loop). Protections, the order event journal, and order sync live in the sibling module
ticket_ops.py. No real order is sent here.
"""

from __future__ import annotations

import json
import math
import threading
from typing import Any

from ..config import CostConfig, Settings
from ..db import Database
from ..paper.broker import PaperBroker
from ..utils import json_dumps, new_id, utc_now_ms
from .ticket_ops import (
    EPS,
    EVENT_COLUMNS,
    PROTECTION_COOLDOWN_MS,
    PROTECTION_DAILY_LOSS_PCT,
    PROTECTION_MAX_LOSSES_PER_DAY,
    TICKET_ACCOUNT_ID,
    TICKET_STARTING_CASH,
    ProtectionConfig,
    _parse_order_row,
    _record_event,
    process_open_ticket_orders as _process_open_ticket_orders_impl,
    protection_config_from_settings,
    ticket_events,
    ticket_protections as _ticket_protections_impl,
)
from .universe import get_instrument

MAX_ORDER_PCT = 0.25
STOCK_COSTS = CostConfig(fee_bps=0.0, slippage_bps=2.0, impact_coeff_bps=5.0, max_impact_bps=30.0)
TICKET_ASSET_CLASSES = {"crypto", "stock", "etf"}

ORDER_COLUMNS = [
    "order_id", "account_id", "ts", "symbol", "asset_class", "side", "order_type", "quantity",
    "limit_price", "status", "fill_price", "fee", "slippage_cost", "notional", "realized_pnl",
    "mode", "broker", "broker_order_id", "error", "meta_json",
]
POSITION_COLUMNS = ["account_id", "symbol", "asset_class", "quantity", "avg_entry_price", "updated_at"]

_LEDGER_LOCK = threading.RLock()


def _num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def ensure_ticket_account(
    db: Database, *, account_id: str = TICKET_ACCOUNT_ID, starting_cash: float = TICKET_STARTING_CASH,
    now_ms: int | None = None,
) -> dict[str, Any]:
    now = int(now_ms if now_ms is not None else utc_now_ms())
    db.insert_ignore_rows(
        "ticket_accounts",
        ["account_id", "created_at", "updated_at", "starting_cash", "cash"],
        [{"account_id": account_id, "created_at": now, "updated_at": now, "starting_cash": float(starting_cash), "cash": float(starting_cash)}],
    )
    row = db.query("SELECT * FROM ticket_accounts WHERE account_id = ?", [account_id]).iloc[0]
    return row.to_dict()


def ticket_protections(
    db: Database, *, now_ms: int | None = None, config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper: resolve the clock here and delegate to ticket_ops."""
    return _ticket_protections_impl(
        db, now_ms=now_ms if now_ms is not None else int(utc_now_ms()), config=config,
    )


def _normalize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("order payload must be a JSON object")
    side = str(payload.get("side") or "").strip().lower()
    if side not in {"buy", "sell"}:
        raise ValueError("side must be 'buy' or 'sell'")
    cls = str(payload.get("asset_class") or "").strip().lower()
    if cls not in TICKET_ASSET_CLASSES:
        raise ValueError("asset_class must be crypto, stock, or etf for the sim ticket")
    symbol_raw = str(payload.get("symbol") or "").strip()
    inst = get_instrument(symbol_raw, "crypto" if cls == "crypto" else cls)
    if inst is None:
        raise ValueError(f"unsupported {cls} symbol: {symbol_raw or '(empty)'}")
    if cls == "crypto" and inst.asset_class != "crypto":
        raise ValueError(f"unsupported crypto symbol: {symbol_raw}")
    if cls in {"stock", "etf"} and inst.asset_class not in {"stock", "etf"}:
        raise ValueError(f"unsupported stock symbol: {symbol_raw}")
    order_type = str(payload.get("order_type") or "market").strip().lower()
    if order_type not in {"market", "limit"}:
        raise ValueError("order_type must be 'market' or 'limit'")
    limit_price = _num(payload.get("limit_price"))
    if order_type == "limit" and (limit_price is None or limit_price <= 0):
        raise ValueError("limit_price must be a positive number for a limit order")
    quantity = _num(payload.get("quantity"))
    notional = _num(payload.get("notional"))
    if quantity is not None and quantity <= 0:
        raise ValueError("quantity must be positive")
    if notional is not None and notional <= 0:
        raise ValueError("notional must be positive")
    if quantity is None and notional is None:
        raise ValueError("provide a quantity or a notional amount")
    return {
        "side": side,
        "order_type": order_type,
        "limit_price": limit_price,
        "quantity": quantity,
        "notional": notional,
        "instrument": inst,
        "asset_class": inst.asset_class,
    }


def _positions_map(db: Database, account_id: str) -> dict[str, dict[str, Any]]:
    frame = db.query("SELECT * FROM ticket_positions WHERE account_id = ? ORDER BY symbol", [account_id])
    return {str(r["symbol"]): r for r in frame.to_dict(orient="records")}


def _build_preview(
    db: Database,
    providers: Any,
    settings: Settings,
    payload: dict[str, Any],
    *,
    max_all_in: float | None = None,
    require_spread: bool = False,
    max_quote_age_seconds: float | None = None,
    protection_config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    order = _normalize_payload(payload)
    inst = order["instrument"]
    side = order["side"]
    account = ensure_ticket_account(db)
    account_id = str(account["account_id"])
    positions = _positions_map(db, account_id)
    held_row = positions.get(inst.symbol)
    held_qty = float(held_row["quantity"]) if held_row is not None else 0.0
    avg_entry = float(held_row["avg_entry_price"]) if held_row is not None else 0.0
    cash = float(account["cash"])

    quote = providers.quote_for(order["asset_class"], inst.symbol)
    price = _num(quote.get("price"))
    bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
    if price is None or price <= 0:
        raise ValueError(f"no public price for {inst.symbol}")
    spread_available = bid is not None and ask is not None and bid > 0 and ask >= bid
    if not spread_available:
        bid = ask = price
    assert bid is not None and ask is not None
    reference = ask if side == "buy" else bid

    if order["quantity"] is not None:
        qty = float(order["quantity"])
    else:
        qty = float(order["notional"]) / reference if reference > 0 else 0.0
    if not math.isfinite(qty) or qty <= 0:
        raise ValueError("order quantity is not positive")

    is_stock = order["asset_class"] in {"stock", "etf"}
    costs = STOCK_COSTS if is_stock else settings.costs
    broker = PaperBroker(costs)
    reference_volume = _num(quote.get("quote_volume"))
    market_quote = broker.quote(side, qty, bid, ask, reference_quote_volume=reference_volume if reference_volume and reference_volume > 0 else None)

    order_type = order["order_type"]
    limit_price = order["limit_price"]
    marketable = True
    fill_price: float | None = market_quote.fill_price
    fee = market_quote.fee
    slippage_cost = market_quote.slippage_cost
    notional = qty * market_quote.fill_price
    if order_type == "limit":
        assert limit_price is not None
        marketable = (side == "buy" and limit_price >= ask) or (side == "sell" and limit_price <= bid)
        if marketable:
            fill_price = min(limit_price, ask) if side == "buy" else max(limit_price, bid)
            fee = qty * fill_price * (max(0.0, float(costs.fee_bps)) / 10_000.0)
            slippage_cost = qty * abs(fill_price - reference)
            notional = qty * fill_price
        else:
            fill_price = None
            fee = 0.0
            slippage_cost = 0.0
            notional = qty * limit_price
    will_fill = order_type == "market" or bool(marketable)
    required_cash = (notional + fee) if will_fill else (qty * float(limit_price or 0.0))

    equity_at_cost = cash + sum(float(p["quantity"]) * float(p["avg_entry_price"]) for p in positions.values())
    max_order_notional = MAX_ORDER_PCT * max(equity_at_cost, 0.0)
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    if side == "buy":
        check("cash", required_cash <= cash + 1e-9, f"required {required_cash:,.2f}, available {cash:,.2f}")
        check(
            "max_order_size",
            notional <= max_order_notional + 1e-9,
            f"order {notional:,.2f}, limit {max_order_notional:,.2f} (25% of ticket equity)",
        )
        check(
            "min_notional",
            notional >= float(settings.min_trade_notional),
            f"order {notional:,.2f}, minimum {float(settings.min_trade_notional):,.2f}",
        )
        protections = ticket_protections(
            db, config=protection_config if protection_config is not None else protection_config_from_settings(settings),
        )
        sym_prot = (protections.get("symbols") or {}).get(inst.symbol) or {}
        cooldown_until = sym_prot.get("cooldown_until")
        if not protections.get("enabled", True):
            check("protection", True, "ticket protections are disabled by server setting")
        elif protections.get("buy_blocked"):
            check("protection", False, protections.get("block_reason") or "ticket protection active")
        elif cooldown_until and int(cooldown_until) > utc_now_ms():
            minutes = max(1, math.ceil((int(cooldown_until) - utc_now_ms()) / 60_000))
            check(
                "protection", False,
                f"{inst.symbol} cooldown active for {minutes} more minute(s) after a losing close",
            )
        else:
            check("protection", True, "no ticket protection active")
    else:
        check(
            "position_available",
            held_qty > EPS and qty <= held_qty + 1e-9,
            f"sell {qty:,.8g}, held {held_qty:,.8g} (no shorting in the sim ticket)",
        )
        if qty > held_qty and qty <= held_qty + 1e-9:
            qty = held_qty
    check("price_available", price > 0, f"public price {price:,.6g} from {quote.get('source') or 'public feed'}")
    if require_spread and not spread_available:
        spread_detail = "valid public bid/ask spread is required for automated orders"
    elif spread_available:
        spread_detail = f"spread {((ask - bid) / ((ask + bid) / 2.0) * 10_000.0):.2f} bps"
    else:
        spread_detail = "top-of-book spread unavailable; using last price for the estimate"
    check("spread_data", (not require_spread) or spread_available, spread_detail)
    if max_quote_age_seconds is not None:
        raw_ts = _num(quote.get("ts"))
        ts_ms = int(raw_ts * 1000) if raw_ts is not None and raw_ts < 1e11 else (int(raw_ts) if raw_ts is not None else None)
        age = max(0.0, (utc_now_ms() - ts_ms) / 1000.0) if ts_ms is not None else None
        limit = float(max_quote_age_seconds)
        fresh = age is not None and age <= limit
        check(
            "quote_freshness",
            fresh,
            f"quote age {age:.0f}s, limit {limit:.0f}s" if age is not None and fresh
            else (f"stale quote: age {age:.0f}s exceeds {limit:.0f}s" if age is not None else "quote has no timestamp"),
        )
    if max_all_in is not None:
        all_in = (notional + fee) if side == "buy" else fee
        check(
            "automation_cap",
            all_in <= float(max_all_in) + 1e-9,
            f"all-in debit {all_in:,.2f}, cap {float(max_all_in):,.2f}",
        )
    ok = all(c["passed"] for c in checks)
    reason = "; ".join(c["detail"] for c in checks if not c["passed"]) or None

    if will_fill:
        assert fill_price is not None
        if side == "buy":
            cash_after = cash - notional - fee
            position_after = held_qty + qty
        else:
            cash_after = cash + notional - fee
            position_after = max(0.0, held_qty - qty)
    else:
        cash_after = cash
        position_after = held_qty

    cost_model = (
        f"US stock/ETF: {costs.fee_bps:g} bps fee, {costs.slippage_bps:g} bps slippage, impact cap {costs.max_impact_bps:g} bps"
        if is_stock
        else f"Crypto: {costs.fee_bps:g} bps fee, {costs.slippage_bps:g} bps slippage, impact cap {costs.max_impact_bps:g} bps"
    )
    return {
        "ok": ok,
        "reason": reason,
        "checks": checks,
        "mode": "paper",
        "account_id": account_id,
        "symbol": inst.symbol,
        "name": inst.name,
        "asset_class": order["asset_class"],
        "side": side,
        "order_type": order_type,
        "quantity": float(qty),
        "limit_price": float(limit_price) if limit_price is not None else None,
        "marketable": bool(marketable),
        "status": "would_fill" if will_fill else "would_rest",
        "quote": {
            "price": price, "bid": bid, "ask": ask, "ts": quote.get("ts"),
            "source": quote.get("source"), "delayed": bool(quote.get("delayed")),
            "spread_available": bool(spread_available),
        },
        "fill_price": float(fill_price) if fill_price is not None else None,
        "fee": float(fee),
        "slippage_cost": float(slippage_cost),
        "notional": float(notional),
        "cash_before": cash,
        "cash_after": cash_after,
        "position_before": held_qty,
        "position_after": position_after,
        "avg_entry_price": avg_entry if held_qty > 0 else None,
        "cost_model": cost_model,
        "fee_bps": float(costs.fee_bps),
    }


def preview_ticket(
    db: Database,
    providers: Any,
    settings: Settings,
    payload: dict[str, Any],
    *,
    max_all_in: float | None = None,
    require_spread: bool = False,
    max_quote_age_seconds: float | None = None,
) -> dict[str, Any]:
    return _build_preview(
        db, providers, settings, payload,
        max_all_in=max_all_in, require_spread=require_spread, max_quote_age_seconds=max_quote_age_seconds,
    )


def _order_row(order_id: str, account_id: str, ts: int, preview: dict[str, Any], *, status: str, fill_price: float | None, fee: float, slippage_cost: float, notional: float, realized_pnl: float, meta: dict[str, Any]) -> dict[str, Any]:
    return {
        "order_id": order_id, "account_id": account_id, "ts": ts, "symbol": preview["symbol"],
        "asset_class": preview["asset_class"], "side": preview["side"], "order_type": preview["order_type"],
        "quantity": preview["quantity"], "limit_price": preview["limit_price"], "status": status,
        "fill_price": fill_price, "fee": fee, "slippage_cost": slippage_cost, "notional": notional,
        "realized_pnl": realized_pnl, "mode": "paper", "broker": "sim-ticket", "broker_order_id": None,
        "error": None, "meta_json": json_dumps(meta),
    }


def _submit_ticket_order_locked(
    settings: Settings,
    db: Database,
    providers: Any,
    payload: dict[str, Any],
    *,
    origin: dict[str, Any] | None = None,
    max_all_in: float | None = None,
    require_spread: bool = False,
    max_quote_age_seconds: float | None = None,
) -> dict[str, Any]:
    preview = _build_preview(
        db, providers, settings, payload,
        max_all_in=max_all_in, require_spread=require_spread, max_quote_age_seconds=max_quote_age_seconds,
    )
    if not preview["ok"]:
        raise ValueError(preview["reason"] or "order blocked by risk checks")
    account_id = preview["account_id"]
    order_id = new_id("torder")
    now = int(utc_now_ms())
    meta = {
        "quote": preview["quote"], "cost_model": preview["cost_model"], "checks": preview["checks"],
        "simulated": True,
    }
    if origin is not None:
        meta["origin"] = dict(origin)
    if preview["status"] == "would_rest":
        row = _order_row(
            order_id, account_id, now, preview, status="open", fill_price=None, fee=0.0,
            slippage_cost=0.0, notional=float(preview["quantity"] * float(preview["limit_price"] or 0.0)),
            realized_pnl=0.0, meta=meta | {"note": "resting limit order; fills on sync when the public quote crosses the limit"},
        )
        db.insert_rows("ticket_orders", ORDER_COLUMNS, [row])
        _record_event(
            db, order_id=order_id, symbol=preview["symbol"], event_type="submitted", ts=now,
            detail={
                "status": "open", "side": preview["side"], "order_type": "limit",
                "limit_price": preview["limit_price"], "quantity": preview["quantity"],
            },
        )
        return {
            "status": "open", "order": _parse_order_row(row), "preview": preview,
            "message": "Resting limit order recorded as open. Sync open orders or wait for the paper loop to fill it when the quote crosses the limit.",
        }

    realized_pnl = _apply_fill_locked(db, preview, now)
    side = preview["side"]
    fill_price = float(preview["fill_price"])
    fee = float(preview["fee"])
    notional = float(preview["notional"])
    slippage_cost = float(preview["slippage_cost"])
    row = _order_row(
        order_id, account_id, now, preview, status="filled", fill_price=fill_price, fee=fee,
        slippage_cost=slippage_cost, notional=notional, realized_pnl=realized_pnl, meta=meta,
    )
    db.insert_rows("ticket_orders", ORDER_COLUMNS, [row])
    _record_event(
        db, order_id=order_id, symbol=preview["symbol"], event_type="filled", ts=now,
        detail={
            "status": "filled", "side": side, "order_type": preview["order_type"],
            "quantity": preview["quantity"], "fill_price": fill_price, "fee": fee, "realized_pnl": realized_pnl,
        },
    )
    return {"status": "filled", "order": _parse_order_row(row), "preview": preview, "message": f"Simulated {side} filled at {fill_price:,.6g}."}


def _cancel_unbacked_sell_orders_locked(db: Database, symbol: str, remaining_qty: float, now: int) -> None:
    """Cancel resting sell limits that exceed the remaining position after a sell fill."""
    frame = db.query(
        "SELECT * FROM ticket_orders WHERE account_id = ? AND symbol = ? AND status = 'open' AND side = 'sell'",
        [TICKET_ACCOUNT_ID, symbol],
    )
    if frame.empty:
        return
    reason = f"position {symbol} closed" if remaining_qty <= 1e-10 else f"position {symbol} reduced"
    for raw in frame.to_dict(orient="records"):
        oid = str(raw.get("order_id") or "")
        qty = float(raw.get("quantity") or 0.0)
        if qty <= remaining_qty + EPS:
            continue
        meta = _parse_order_row(raw).get("meta") or {}
        meta["cancelled_at"] = now
        meta["cancel_reason"] = reason
        db.execute(
            "UPDATE ticket_orders SET status = 'cancelled', meta_json = ? WHERE account_id = ? AND order_id = ?",
            [json_dumps(meta), TICKET_ACCOUNT_ID, oid],
        )
        _record_event(
            db, order_id=oid, symbol=symbol, event_type="cancelled", ts=now,
            detail={"status": "cancelled", "reason": reason, "unbacked": True},
        )


def _apply_fill_locked(
    db: Database, preview: dict[str, Any], now: int
) -> float:
    """Apply cash and position changes for one fill preview. Caller must hold the ledger lock."""
    account_id = str(preview["account_id"])
    side = preview["side"]
    qty = float(preview["quantity"])
    fill_price = float(preview["fill_price"])
    fee = float(preview["fee"])
    notional = float(preview["notional"])
    realized_pnl = 0.0
    with db.session() as con:
        acc_row = con.execute("SELECT cash FROM ticket_accounts WHERE account_id = ?", [account_id]).fetchone()
        if acc_row is None:
            raise ValueError("ticket account missing")
        cash = float(acc_row[0])
        pos_row = con.execute(
            "SELECT quantity, avg_entry_price FROM ticket_positions WHERE account_id = ? AND symbol = ?",
            [account_id, preview["symbol"]],
        ).fetchone()
        held_qty = float(pos_row[0]) if pos_row else 0.0
        avg_entry = float(pos_row[1]) if pos_row else 0.0
        if side == "buy":
            if notional + fee > cash + 1e-9:
                raise ValueError("insufficient simulated cash at fill time")
            cash = cash - notional - fee
            new_qty = held_qty + qty
            # Cost basis includes the buy fee so realized PnL and cash reconcile on a round trip.
            new_avg = ((avg_entry * held_qty) + (fill_price * qty) + fee) / new_qty if new_qty > 0 else fill_price
            con.execute("DELETE FROM ticket_positions WHERE account_id = ? AND symbol = ?", [account_id, preview["symbol"]])
            con.execute(
                "INSERT INTO ticket_positions (account_id, symbol, asset_class, quantity, avg_entry_price, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                [account_id, preview["symbol"], preview["asset_class"], float(new_qty), float(new_avg), now],
            )
        else:
            if held_qty <= 0 or qty > held_qty + 1e-9:
                raise ValueError("cannot sell more than the simulated position")
            qty = min(qty, held_qty)
            cash = cash + notional - fee
            new_qty = max(0.0, held_qty - qty)
            realized_pnl = qty * (fill_price - avg_entry) - fee
            if new_qty <= 1e-10:
                con.execute("DELETE FROM ticket_positions WHERE account_id = ? AND symbol = ?", [account_id, preview["symbol"]])
            else:
                con.execute(
                    "UPDATE ticket_positions SET quantity = ?, updated_at = ? WHERE account_id = ? AND symbol = ?",
                    [float(new_qty), now, account_id, preview["symbol"]],
                )
        con.execute("UPDATE ticket_accounts SET cash = ?, updated_at = ? WHERE account_id = ?", [float(cash), now, account_id])
    if side == "sell":
        _cancel_unbacked_sell_orders_locked(db, preview["symbol"], float(new_qty), now)
    return float(realized_pnl)


def process_open_ticket_orders(
    settings: Settings, db: Database, providers: Any, *, now_ms: int | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper: resolve the clock here and delegate order sync to ticket_ops."""
    return _process_open_ticket_orders_impl(
        settings, db, providers,
        now_ms=now_ms if now_ms is not None else int(utc_now_ms()),
        config=protection_config_from_settings(settings),
    )


def submit_ticket_order(
    settings: Settings,
    db: Database,
    providers: Any,
    payload: dict[str, Any],
    *,
    origin: dict[str, Any] | None = None,
    max_all_in: float | None = None,
    require_spread: bool = False,
    max_quote_age_seconds: float | None = None,
) -> dict[str, Any]:
    """Serialize preview, checks, fill, and ledger writes through one ticket lock."""
    with _LEDGER_LOCK:
        return _submit_ticket_order_locked(
            settings, db, providers, payload,
            origin=origin, max_all_in=max_all_in,
            require_spread=require_spread, max_quote_age_seconds=max_quote_age_seconds,
        )


def automation_orders_since(db: Database, since_ms: int, *, rule_id: str | None = None) -> dict[str, Any]:
    """Count automation-origin ticket orders and all-in debit since a timestamp (optional rule filter)."""
    frame = db.query(
        "SELECT notional, fee, meta_json FROM ticket_orders "
        "WHERE account_id = ? AND ts >= ? AND mode = 'paper' ORDER BY ts ASC",
        [TICKET_ACCOUNT_ID, int(since_ms)],
    )
    count = 0
    debit = 0.0
    if not frame.empty:
        for row in frame.to_dict(orient="records"):
            try:
                meta = json.loads(row.get("meta_json") or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            origin = meta.get("origin") if isinstance(meta, dict) else None
            if not isinstance(origin, dict) or origin.get("type") != "automation":
                continue
            if rule_id is not None and origin.get("rule_id") != rule_id:
                continue
            count += 1
            debit += float(row.get("notional") or 0.0) + float(row.get("fee") or 0.0)
    return {"count": count, "debit": round(debit, 6)}


def _market_price(providers: Any, asset_class: str, symbol: str) -> tuple[float | None, str]:
    """Return a public mark for a ticket position, or None when no fresh quote is available."""
    if providers is None:
        return None, "cost_basis"
    try:
        quote = providers.quote_for(asset_class, symbol)
    except Exception:  # noqa: BLE001 - a missing quote must not hide the ticket ledger
        return None, "cost_basis"
    price = _num(quote.get("price"))
    if price is None or price <= 0:
        bid, ask = _num(quote.get("bid")), _num(quote.get("ask"))
        if bid is not None and ask is not None and bid > 0 and ask >= bid:
            price = 0.5 * (bid + ask)
    if price is None or price <= 0:
        return None, "cost_basis"
    return float(price), str(quote.get("source") or "public")


def cancel_ticket_order(
    db: Database, order_id: str, *, providers: Any = None, protection_config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    """Cancel one open resting limit order. Filled or already-cancelled orders are rejected."""
    oid = str(order_id or "").strip()
    if not oid:
        raise ValueError("order_id is required")
    with _LEDGER_LOCK:
        frame = db.query(
            "SELECT * FROM ticket_orders WHERE account_id = ? AND order_id = ?", [TICKET_ACCOUNT_ID, oid]
        )
        if frame.empty:
            raise ValueError("ticket order not found")
        row = frame.iloc[0].to_dict()
        if str(row.get("status") or "").lower() != "open":
            raise ValueError(f"only open orders can be cancelled (status: {row.get('status')})")
        meta = _parse_order_row(row).get("meta") or {}
        cancelled_at = int(utc_now_ms())
        meta["cancelled_at"] = cancelled_at
        meta["cancel_reason"] = "user cancel"
        db.execute(
            "UPDATE ticket_orders SET status = ?, meta_json = ? WHERE account_id = ? AND order_id = ?",
            ["cancelled", json_dumps(meta), TICKET_ACCOUNT_ID, oid],
        )
        _record_event(
            db, order_id=oid, symbol=str(row.get("symbol") or ""), event_type="cancelled", ts=cancelled_at,
            detail={"status": "cancelled", "reason": "user cancel"},
        )
    return {
        "cancelled": True, "order_id": oid, "message": "Resting limit order cancelled.",
        "ticket": ticket_portfolio(db, order_limit=30, providers=providers, protection_config=protection_config),
    }


def close_ticket_position(
    settings: Settings, db: Database, providers: Any, symbol: str,
) -> dict[str, Any]:
    """Close one open ticket position with a simulated market sell for the full quantity."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise ValueError("symbol is required")
    with _LEDGER_LOCK:
        frame = db.query(
            "SELECT * FROM ticket_positions WHERE account_id = ? AND symbol = ?", [TICKET_ACCOUNT_ID, sym]
        )
        if frame.empty:
            raise ValueError(f"no open ticket position for {sym}")
        pos = frame.iloc[0].to_dict()
        qty = float(pos.get("quantity") or 0.0)
        if qty <= EPS:
            raise ValueError(f"no open ticket position for {sym}")
        result = submit_ticket_order(settings, db, providers, {
            "asset_class": pos.get("asset_class"), "symbol": sym, "side": "sell",
            "order_type": "market", "quantity": qty,
        })
    fill_price = (result.get("preview") or {}).get("fill_price")
    result["message"] = f"Closed ticket position {sym}: simulated sell {qty:,.8g} filled at {float(fill_price or 0.0):,.6g}."
    result["ticket"] = ticket_portfolio(
        db, order_limit=30, providers=providers, protection_config=protection_config_from_settings(settings),
    )
    return result


def ticket_portfolio(
    db: Database, *, order_limit: int = 25, providers: Any = None,
    protection_config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    frame = db.query("SELECT * FROM ticket_accounts WHERE account_id = ?", [TICKET_ACCOUNT_ID])
    if frame.empty:
        return {
            "exists": False, "account_id": TICKET_ACCOUNT_ID, "positions": [], "orders": [], "events": [],
            "protections": ticket_protections(db, config=protection_config), "cashflow": {},
        }
    account = frame.iloc[0].to_dict()
    raw_positions = db.query(
        "SELECT * FROM ticket_positions WHERE account_id = ? ORDER BY symbol", [TICKET_ACCOUNT_ID]
    ).to_dict(orient="records")
    positions: list[dict[str, Any]] = []
    positions_cost_basis = 0.0
    positions_value = 0.0
    for item in raw_positions:
        pos = dict(item)
        qty = float(pos.get("quantity") or 0.0)
        avg = float(pos.get("avg_entry_price") or 0.0)
        cost = qty * avg
        mark, mark_source = _market_price(providers, str(pos.get("asset_class") or "stock"), str(pos.get("symbol") or ""))
        if mark is None:
            mark = avg
        market_value = qty * mark
        pos.update({
            "cost_basis": cost, "market_price": mark, "market_value": market_value,
            "unrealized_pnl": market_value - cost, "mark_source": mark_source,
        })
        positions.append(pos)
        positions_cost_basis += cost
        positions_value += market_value
    orders_frame = db.query(
        "SELECT * FROM ticket_orders WHERE account_id = ? ORDER BY ts DESC, order_id DESC LIMIT ?",
        [TICKET_ACCOUNT_ID, int(order_limit)],
    )
    orders = [_parse_order_row(r) for r in orders_frame.to_dict(orient="records")]
    open_orders = int(db.scalar(
        "SELECT COUNT(*) FROM ticket_orders WHERE account_id = ? AND status = 'open'", [TICKET_ACCOUNT_ID]
    ) or 0)
    filled = db.query("SELECT side, notional, fee, realized_pnl FROM ticket_orders WHERE account_id = ? AND status = 'filled'", [TICKET_ACCOUNT_ID])
    fees_paid = float(filled["fee"].astype(float).sum()) if not filled.empty else 0.0
    realized_pnl = float(filled["realized_pnl"].astype(float).sum()) if not filled.empty else 0.0
    buys = float(filled.loc[filled["side"] == "buy", "notional"].astype(float).sum()) if not filled.empty else 0.0
    sells = float(filled.loc[filled["side"] == "sell", "notional"].astype(float).sum()) if not filled.empty else 0.0
    starting_cash = float(account["starting_cash"])
    cash = float(account["cash"])
    equity_at_cost = cash + positions_cost_basis
    equity = cash + positions_value
    exposure = (positions_value / equity) if equity > 0 else 0.0
    return {
        "exists": True,
        "account_id": TICKET_ACCOUNT_ID,
        "starting_cash": starting_cash,
        "cash": cash,
        "positions_cost_basis": positions_cost_basis,
        "positions_value": positions_value,
        "equity_at_cost": equity_at_cost,
        "equity": equity,
        "exposure": exposure,
        "unrealized_pnl": positions_value - positions_cost_basis,
        "open_positions": len(positions),
        "positions": positions,
        "orders": orders,
        "events": ticket_events(db, limit=25),
        "protections": ticket_protections(db, config=protection_config),
        "open_orders": open_orders,
        "cashflow": {
            "starting_cash": starting_cash,
            "buy_notional": buys,
            "sell_notional": sells,
            "fees_paid": fees_paid,
            "realized_pnl": realized_pnl,
            "net_trade_cash": sells - buys - fees_paid,
            "cash": cash,
            "positions_cost_basis": positions_cost_basis,
            "positions_value": positions_value,
            "equity_at_cost": equity_at_cost,
            "equity": equity,
            "exposure": exposure,
            "unrealized_pnl": positions_value - positions_cost_basis,
        },
    }


__all__ = [
    "EPS",
    "EVENT_COLUMNS",
    "MAX_ORDER_PCT",
    "ORDER_COLUMNS",
    "POSITION_COLUMNS",
    "PROTECTION_COOLDOWN_MS",
    "PROTECTION_DAILY_LOSS_PCT",
    "PROTECTION_MAX_LOSSES_PER_DAY",
    "ProtectionConfig",
    "STOCK_COSTS",
    "TICKET_ACCOUNT_ID",
    "TICKET_ASSET_CLASSES",
    "TICKET_STARTING_CASH",
    "automation_orders_since",
    "cancel_ticket_order",
    "close_ticket_position",
    "ensure_ticket_account",
    "preview_ticket",
    "process_open_ticket_orders",
    "protection_config_from_settings",
    "submit_ticket_order",
    "ticket_events",
    "ticket_portfolio",
    "ticket_protections",
]
