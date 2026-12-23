"""Order-ticket protections, order journal, and resting-limit order sync.

These helpers live beside ``ticket.py`` so the ledger module stays focused on accounts,
fills, and portfolio totals. No real order is sent here. Protections can be disabled or
tuned with server settings (``DESK_TICKET_PROTECTIONS`` and related env vars).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms

TICKET_ACCOUNT_ID = "sim-ticket"
TICKET_STARTING_CASH = 100_000.0
PROTECTION_COOLDOWN_MS = 60 * 60 * 1000
PROTECTION_MAX_LOSSES_PER_DAY = 3
PROTECTION_DAILY_LOSS_PCT = 0.02
EVENT_COLUMNS = ["event_id", "ts", "account_id", "order_id", "symbol", "event_type", "detail_json"]
EPS = 1e-12


@dataclass(frozen=True)
class ProtectionConfig:
    """Resolved ticket-protection thresholds. Zero values turn one guard off."""

    enabled: bool = True
    cooldown_minutes: float = PROTECTION_COOLDOWN_MS / 60_000
    max_losing_closes_per_day: int = PROTECTION_MAX_LOSSES_PER_DAY
    daily_loss_pct: float = PROTECTION_DAILY_LOSS_PCT


def _clamp(value: Any, low: float, high: float, default: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(low, min(high, num))


def protection_config_from_settings(settings: Any) -> ProtectionConfig:
    """Build a protection config from Settings (or any object with those attributes)."""
    if settings is None:
        return ProtectionConfig()
    return ProtectionConfig(
        enabled=bool(getattr(settings, "ticket_protections_enabled", True)),
        cooldown_minutes=_clamp(getattr(settings, "ticket_cooldown_minutes", 60.0), 0.0, 1440.0, 60.0),
        max_losing_closes_per_day=int(_clamp(getattr(settings, "ticket_max_losing_closes_per_day", 3), 0, 100, 3)),
        daily_loss_pct=_clamp(getattr(settings, "ticket_daily_loss_pct", 0.02), 0.0, 1.0, 0.02),
    )


def _coerce_config(config: Any) -> ProtectionConfig:
    if isinstance(config, ProtectionConfig):
        return config
    if config is None:
        # Callers without a Settings object still honor the server env options.
        return protection_config_from_settings(Settings.from_env())
    return protection_config_from_settings(config)


def ticket_protections(
    db: Database, *, now_ms: int | None = None, config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    """Derive current ticket protections (freqtrade-style) from filled sell history.

    Per-symbol cooldown: after a losing sell fill, new buys of that symbol are blocked for
    the configured cooldown. Book lock: new buys are blocked until the next UTC day when
    losing closes reach the configured daily count or realized PnL today reaches the
    configured percent of starting ticket cash. A disabled or zero setting turns that guard off.
    """
    cfg = _coerce_config(config)
    now = int(now_ms if now_ms is not None else utc_now_ms())
    day_ms = 86_400_000
    day_start = now - (now % day_ms)
    day_end = day_start + day_ms
    account = db.query("SELECT starting_cash FROM ticket_accounts WHERE account_id = ?", [TICKET_ACCOUNT_ID])
    starting_cash = float(account.iloc[0]["starting_cash"]) if not account.empty else TICKET_STARTING_CASH
    cooldown_ms = int(cfg.cooldown_minutes * 60_000)
    max_losses = int(cfg.max_losing_closes_per_day)
    pct = float(cfg.daily_loss_pct)
    limit_usd = max(1.0, pct * starting_cash) if pct > 0 else 0.0
    window_start = min(day_start, now - (cooldown_ms if cooldown_ms > 0 else day_ms))
    frame = db.query(
        "SELECT symbol, ts, realized_pnl FROM ticket_orders WHERE account_id = ? AND status = 'filled' "
        "AND side = 'sell' AND realized_pnl < 0 AND ts >= ? ORDER BY ts ASC",
        [TICKET_ACCOUNT_ID, int(window_start)],
    )
    rows = frame.to_dict(orient="records") if not frame.empty else []
    symbols: dict[str, dict[str, Any]] = {}
    for row in rows:
        sym = str(row.get("symbol") or "")
        ts = int(row.get("ts") or 0)
        pnl = float(row.get("realized_pnl") or 0.0)
        info = symbols.setdefault(sym, {
            "symbol": sym, "losing_closes_24h": 0, "realized_pnl_24h": 0.0, "cooldown_until": None,
        })
        if ts >= now - day_ms:
            info["losing_closes_24h"] += 1
            info["realized_pnl_24h"] = round(float(info["realized_pnl_24h"]) + pnl, 6)
        if cfg.enabled and cooldown_ms > 0:
            until = ts + cooldown_ms
            if until > now and (info["cooldown_until"] is None or until > int(info["cooldown_until"])):
                info["cooldown_until"] = int(until)
    today = [r for r in rows if int(r.get("ts") or 0) >= day_start]
    realized_today = round(sum(float(r.get("realized_pnl") or 0.0) for r in today), 6)
    losing_today = len(today)
    buy_blocked = False
    block_reason: str | None = None
    block_until: int | None = None
    if not cfg.enabled:
        pass
    elif pct > 0 and realized_today <= -limit_usd + 1e-9:
        buy_blocked = True
        block_reason = (
            f"daily loss limit hit: realized PnL {realized_today:,.2f} today (limit -{limit_usd:,.2f}); "
            "new ticket buys are paused until the next UTC day"
        )
        block_until = day_end
    elif max_losses > 0 and losing_today >= max_losses:
        buy_blocked = True
        block_reason = (
            f"loss-streak guard: {losing_today} losing closes today (limit {max_losses}); "
            "new ticket buys are paused until the next UTC day"
        )
        block_until = day_end
    return {
        "enabled": bool(cfg.enabled),
        "cooldown_minutes": int(cfg.cooldown_minutes) if float(cfg.cooldown_minutes).is_integer() else round(cfg.cooldown_minutes, 2),
        "cooldown_ms": cooldown_ms,
        "max_losing_closes_per_day": max_losses,
        "daily_loss_limit_pct": pct,
        "daily_loss_limit_usd": round(limit_usd, 2),
        "realized_pnl_today": realized_today,
        "losing_closes_today": losing_today,
        "buy_blocked": buy_blocked,
        "block_reason": block_reason,
        "block_until": block_until,
        "symbols": {k: symbols[k] for k in sorted(symbols)},
        "as_of": now,
    }


def _record_event(
    db: Database, *, order_id: str | None, symbol: str, event_type: str, detail: dict[str, Any] | None = None,
    ts: int | None = None, account_id: str = TICKET_ACCOUNT_ID,
) -> None:
    """Append one order-lifecycle event to the ticket journal."""
    db.insert_rows(
        "ticket_events", EVENT_COLUMNS,
        [{
            "event_id": new_id("tevt"), "ts": int(ts if ts is not None else utc_now_ms()),
            "account_id": account_id, "order_id": order_id, "symbol": str(symbol or ""),
            "event_type": str(event_type or "event"), "detail_json": json_dumps(detail or {}),
        }],
    )


def ticket_events(db: Database, *, limit: int = 25) -> list[dict[str, Any]]:
    frame = db.query(
        "SELECT event_id, ts, order_id, symbol, event_type, detail_json FROM ticket_events "
        "WHERE account_id = ? ORDER BY ts DESC, event_id DESC LIMIT ?",
        [TICKET_ACCOUNT_ID, int(limit)],
    )
    out: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        item = dict(row)
        raw = item.pop("detail_json", None)
        try:
            parsed = json.loads(raw) if raw else {}
            item["detail"] = parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            item["detail"] = {}
        out.append(item)
    return out


def _parse_order_row(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    raw = out.pop("meta_json", None)
    try:
        parsed = json.loads(raw) if raw else {}
        out["meta"] = parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        out["meta"] = {}
    return out


def process_open_ticket_orders(
    settings: Any, db: Database, providers: Any, *, now_ms: int | None = None,
    config: ProtectionConfig | Any | None = None,
) -> dict[str, Any]:
    """Re-check open resting limit orders and fill any whose limit is now marketable.

    Called by the manual sync endpoint, automation, and the background paper loop. No real
    order is sent. The ledger lock, preview, and fill helpers stay in ticket.py.
    """
    from . import ticket as ledger

    cfg = _coerce_config(config if config is not None else settings)
    with ledger._LEDGER_LOCK:
        frame = db.query(
            "SELECT * FROM ticket_orders WHERE account_id = ? AND status = 'open' ORDER BY ts ASC, order_id ASC",
            [ledger.TICKET_ACCOUNT_ID],
        )
        rows = [_parse_order_row(r) for r in frame.to_dict(orient="records")] if not frame.empty else []
        filled: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for row in rows:
            oid = str(row.get("order_id") or "")
            payload = {
                "asset_class": row.get("asset_class"), "symbol": row.get("symbol"), "side": row.get("side"),
                "order_type": "limit", "quantity": row.get("quantity"), "limit_price": row.get("limit_price"),
            }
            try:
                preview = ledger._build_preview(db, providers, settings, payload, protection_config=cfg)
            except Exception as exc:  # noqa: BLE001 - keep other open orders processing
                skipped.append({"order_id": oid, "symbol": row.get("symbol"), "reason": f"{type(exc).__name__}: {exc}"[:200]})
                continue
            if preview.get("status") != "would_fill":
                continue
            if not preview.get("ok"):
                skipped.append({"order_id": oid, "symbol": row.get("symbol"), "reason": preview.get("reason") or "blocked by checks"})
                continue
            now = int(now_ms if now_ms is not None else utc_now_ms())
            meta = dict(row.get("meta") or {})
            meta.update({
                "filled_by": "order_sync", "sync_quote": preview["quote"],
                "sync_checks": preview["checks"], "filled_at": now,
            })
            try:
                realized_pnl = ledger._apply_fill_locked(db, preview, now)
            except ValueError as exc:
                skipped.append({"order_id": oid, "symbol": row.get("symbol"), "reason": str(exc)})
                continue
            db.execute(
                "UPDATE ticket_orders SET status = 'filled', fill_price = ?, fee = ?, slippage_cost = ?, "
                "notional = ?, realized_pnl = ?, meta_json = ?, error = NULL WHERE account_id = ? AND order_id = ?",
                [
                    float(preview["fill_price"]), float(preview["fee"]), float(preview["slippage_cost"]),
                    float(preview["notional"]), float(realized_pnl), json_dumps(meta), ledger.TICKET_ACCOUNT_ID, oid,
                ],
            )
            _record_event(
                db, order_id=oid, symbol=str(row.get("symbol") or ""), event_type="filled", ts=now,
                detail={
                    "status": "filled", "by": "order_sync", "side": row.get("side"),
                    "order_type": "limit", "quantity": row.get("quantity"), "limit_price": row.get("limit_price"),
                    "fill_price": preview["fill_price"], "fee": preview["fee"], "realized_pnl": realized_pnl,
                },
            )
            updated = db.query(
                "SELECT * FROM ticket_orders WHERE account_id = ? AND order_id = ?", [ledger.TICKET_ACCOUNT_ID, oid]
            ).iloc[0].to_dict()
            filled.append(_parse_order_row(updated))
        still_open = int(db.scalar(
            "SELECT COUNT(*) FROM ticket_orders WHERE account_id = ? AND status = 'open'", [ledger.TICKET_ACCOUNT_ID]
        ) or 0)
    if rows:
        message = f"Order sync checked {len(rows)} open order(s): {len(filled)} filled, {still_open} still open."
        if skipped:
            examples = "; ".join(
                f"{s.get('symbol') or s.get('order_id')}: {s.get('reason')}" for s in skipped[:2]
            )
            message += f" {len(skipped)} skipped ({examples})."
    else:
        message = "No open resting limit orders to sync."
    return {
        "checked": len(rows), "filled": filled, "skipped": skipped, "still_open": still_open,
        "message": message,
        "ticket": ledger.ticket_portfolio(db, order_limit=30, providers=providers, protection_config=cfg),
    }


__all__ = [
    "EVENT_COLUMNS",
    "EPS",
    "PROTECTION_COOLDOWN_MS",
    "PROTECTION_DAILY_LOSS_PCT",
    "PROTECTION_MAX_LOSSES_PER_DAY",
    "ProtectionConfig",
    "TICKET_ACCOUNT_ID",
    "TICKET_STARTING_CASH",
    "_parse_order_row",
    "_record_event",
    "process_open_ticket_orders",
    "protection_config_from_settings",
    "ticket_events",
    "ticket_protections",
]
