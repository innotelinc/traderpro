"""Read-only Public.com reconciliation loop.

Fetches the live account snapshot (positions, open orders, fills, cash, credential health)
through the existing read-only gateway, persists each attempt in DuckDB, and computes
stale-data and drift warnings for the Live and Portfolio panels. It never submits, cancels,
or changes an order. Credential secrets and bearer tokens never enter this module.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from ..db import Database
from ..utils import json_dumps, new_id, stable_hash, utc_now_ms
from . import live as live_mod

SNAPSHOT_COLUMNS = [
    "snapshot_id", "ts", "broker", "ok", "credential_ok", "cash", "buying_power", "equity",
    "positions_value", "open_orders_count", "fills_count", "positions_json", "open_orders_json",
    "fills_json", "drift_json", "summary_json", "error",
]
EVENT_COLUMNS = [
    "event_key", "ts", "broker", "broker_order_id", "symbol", "asset_class", "side",
    "quantity", "fill_price", "status", "source", "detail_json",
]
_RECONCILE_LOCK = threading.RLock()
STALE_WARNING_PREFIX = "Stale live data"


def _iso(ts_ms: Any) -> str | None:
    try:
        value = int(ts_ms)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _loads(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _rows(db: Database, sql: str, params: list[Any]) -> list[dict[str, Any]]:
    try:
        frame = db.query(sql, params)
    except Exception:  # noqa: BLE001 - keep view available if storage fails
        return []
    return frame.to_dict(orient="records") if not frame.empty else []


def _record_live_check(db: Database, broker: str, environment: str, ok: bool, snapshot: dict[str, Any] | None, error: str | None = None) -> None:
    safe_summary = {
        "buying_power": (snapshot or {}).get("buying_power"),
        "cash": (snapshot or {}).get("cash"),
        "equity": (snapshot or {}).get("equity"),
        "options_trading_level": (snapshot or {}).get("options_trading_level"),
        "status": (snapshot or {}).get("status"),
    }
    try:
        db.insert_rows(
            "live_checks",
            ["check_id", "ts", "broker", "ok", "environment", "real_money", "summary_json", "error"],
            [{
                "check_id": new_id("livechk"), "ts": int(utc_now_ms()), "broker": str(broker or ""),
                "ok": bool(ok), "environment": str(environment or ""),
                "real_money": bool((snapshot or {}).get("real_money")),
                "summary_json": json_dumps(safe_summary), "error": str(error)[:300] if error else None,
            }],
        )
    except Exception:  # noqa: BLE001
        pass


def _insert_event(db: Database, *, broker: str, broker_order_id: str, symbol: str, asset_class: str,
                  side: str, quantity: float | None, fill_price: float | None, status: str,
                  source: str, detail: dict[str, Any] | None = None) -> bool:
    """Append a broker order/fill observation. Returns True when the event was new."""
    event_key = "lev_" + stable_hash({
        "broker": broker, "order_id": broker_order_id, "status": status, "source": source,
        "quantity": quantity, "price": fill_price, "symbol": symbol,
    }, 24)
    existing = int(db.scalar("SELECT COUNT(*) FROM live_order_events WHERE event_key = ?", [event_key]) or 0)
    if existing:
        return False
    try:
        db.insert_ignore_rows(
            "live_order_events", EVENT_COLUMNS,
            [{
                "event_key": event_key, "ts": int(utc_now_ms()), "broker": broker,
                "broker_order_id": broker_order_id[:120], "symbol": symbol[:60], "asset_class": asset_class[:24],
                "side": side[:12], "quantity": quantity, "fill_price": fill_price,
                "status": status[:32], "source": source, "detail_json": json_dumps(detail or {}),
            }],
        )
        return True
    except Exception:  # noqa: BLE001 - observation must not break reconciliation
        return False


def _position_map(positions: list[dict[str, Any]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for row in positions:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        qty = _num(row.get("quantity"))
        if sym and qty is not None:
            out[sym] = out.get(sym, 0.0) + qty
    return out


def _fill_keys(fills: list[dict[str, Any]]) -> set[str]:
    keys: set[str] = set()
    for row in fills:
        if not isinstance(row, dict):
            continue
        keys.add(str(row.get("fill_id") or row.get("order_id") or stable_hash(row, 12)))
    return keys


def _order_keys(rows: list[dict[str, Any]]) -> set[str]:
    keys: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = str(row.get("order_id") or row.get("id") or "").strip()
        if key:
            keys.add(key)
        client = str(row.get("client_order_id") or "").strip()
        if client:
            keys.add(client)
    return keys


def _drift(
    db: Database,
    *,
    broker: str,
    now: int,
    snapshot: dict[str, Any],
    previous: dict[str, Any] | None,
    open_rows: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    new_events: int,
) -> list[str]:
    warnings: list[str] = []
    open_ids = _order_keys(open_rows)
    fill_ids = _order_keys(fills)
    broker_ids = {x for x in (open_ids | fill_ids) if x}
    for fill in fills:
        fid = str(fill.get("fill_id") or "").strip()
        if fid:
            broker_ids.add(fid)

    audit_rows = _rows(
        db,
        "SELECT audit_id, ts, symbol, status, broker_order_id, request_json FROM execution_audit "
        "WHERE broker = ? AND mode = 'live' ORDER BY ts DESC LIMIT 200",
        [broker],
    )
    audit_ids: set[str] = set()
    recent_missing: list[str] = []
    for row in audit_rows:
        order_id = str(row.get("broker_order_id") or "").strip()
        req = _loads(row.get("request_json"), {})
        client_id = str((req or {}).get("client_order_id") or "").strip() if isinstance(req, dict) else ""
        if order_id:
            audit_ids.add(order_id)
        if client_id:
            audit_ids.add(client_id)
        ts = _num(row.get("ts")) or 0.0
        if (
            str(row.get("status") or "") in {"submitted", "unknown"}
            and now - int(ts) <= 15 * 60 * 1000
            and (not order_id or order_id not in broker_ids)
            and (not client_id or client_id not in broker_ids)
            and not any(eid in broker_ids for eid in (order_id, client_id) if eid)
        ):
            recent_missing.append(str(row.get("symbol") or order_id or "order"))
    # Broker orders/fills are managed only when the terminal execution audit trail has them.
    # Sync observations in live_order_events are display history and do not clear drift.
    known_ids = audit_ids
    unmanaged_orders = []
    for row in open_rows:
        ids = {str(row.get("order_id") or "").strip(), str(row.get("client_order_id") or "").strip()} - {""}
        if ids and not (ids & known_ids):
            unmanaged_orders.append(str(row.get("symbol") or row.get("order_id") or "order"))
    unmanaged_fills = []
    for fill in fills:
        ids = {str(fill.get("order_id") or "").strip(), str(fill.get("fill_id") or "").strip()} - {""}
        if ids and not (ids & known_ids):
            unmanaged_fills.append(str(fill.get("symbol") or "fill"))
    if unmanaged_orders:
        sample = ", ".join(sorted(set(unmanaged_orders))[:3])
        warnings.append(
            f"Broker drift: {len(unmanaged_orders)} open order(s) are not in the terminal audit trail ({sample})."
        )
    if unmanaged_fills:
        sample = ", ".join(sorted(set(unmanaged_fills))[:3])
        warnings.append(
            f"Broker drift: {len(unmanaged_fills)} fill(s) are not in the terminal audit trail ({sample})."
        )
    if recent_missing:
        sample = ", ".join(sorted(set(recent_missing))[:3])
        warnings.append(
            f"Drift: {len(recent_missing)} recent terminal live order(s) are not in the broker snapshot yet ({sample})."
        )

    if previous is not None:
        prev_positions = _position_map(_loads(previous.get("positions_json"), []))
        cur_positions = _position_map(snapshot.get("positions") or [])
        prev_fills = _loads(previous.get("fills_json"), [])
        cur_fill_keys = _fill_keys(fills)
        new_fills = cur_fill_keys - _fill_keys(prev_fills if isinstance(prev_fills, list) else [])
        prev_open = _loads(previous.get("open_orders_json"), [])
        open_changed = _order_keys(open_rows) != _order_keys(prev_open if isinstance(prev_open, list) else [])
        if not new_fills and not open_changed and new_events == 0:
            all_syms = sorted(set(prev_positions) | set(cur_positions))
            for sym in all_syms:
                before = prev_positions.get(sym)
                after = cur_positions.get(sym)
                if before is None and after is None:
                    continue
                if before is None or after is None or abs(after - before) > 1e-9:
                    warnings.append(
                        f"Position drift: {sym} quantity changed ({before if before is not None else 0:g} -> "
                        f"{after if after is not None else 0:g}) without a new broker fill or open-order change."
                    )
            prev_cash = _num(previous.get("cash"))
            cur_cash = _num(snapshot.get("cash"))
            if prev_cash is not None and cur_cash is not None and abs(cur_cash - prev_cash) > 0.01:
                warnings.append(
                    f"Cash drift: cash changed by ${cur_cash - prev_cash:+,.2f} since the last sync without a "
                    "new broker fill or open-order change."
                )
    return warnings[:12]


def _view_from_row(
    db: Database,
    settings: Any,
    row: dict[str, Any] | None,
    *,
    now_ms: int,
    cached: bool = False,
    fallback_error: str | None = None,
) -> dict[str, Any]:
    interval = float(getattr(settings, "live_sync_interval_seconds", 60.0) or 60.0)
    stale_after = float(getattr(settings, "live_sync_stale_seconds", 180.0) or 180.0)
    latest_ok = None
    if row is not None and bool(row.get("ok")):
        latest_ok = row
    else:
        rows = _rows(
            db, "SELECT * FROM live_sync_snapshots WHERE ok = TRUE ORDER BY ts DESC, snapshot_id DESC LIMIT 1", []
        )
        latest_ok = rows[0] if rows else None
    last_sync_ts = int(row.get("ts")) if row and row.get("ts") is not None else None
    last_ok_ts = int(latest_ok.get("ts")) if latest_ok and latest_ok.get("ts") is not None else None
    age_seconds = max(0, int((now_ms - last_ok_ts) / 1000)) if last_ok_ts else None
    stale = last_ok_ts is None or age_seconds is None or age_seconds > stale_after
    latest_ok_row = bool(row.get("ok")) if row is not None else False
    credential_ok = bool(row.get("credential_ok")) if row is not None else False
    status = "ok"
    if latest_ok is None:
        status = "failed" if row is not None and not bool(row.get("ok")) else "not_configured"
    elif not latest_ok_row or not credential_ok:
        status = "failed"
    elif stale:
        status = "stale"
    credential_message = "Credential health has not been checked yet."
    if row is not None:
        if credential_ok:
            credential_message = "Public.com read-only snapshot succeeded with server credentials."
        else:
            credential_message = str(row.get("error") or "Credential or broker check failed.")[:240]
    elif fallback_error:
        credential_message = str(fallback_error)[:240]

    snapshot_payload: dict[str, Any] | None = None
    positions: list[dict[str, Any]] = []
    open_orders: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []
    drift: dict[str, Any] = {}
    if latest_ok is not None:
        positions = _loads(latest_ok.get("positions_json"), []) or []
        open_orders = _loads(latest_ok.get("open_orders_json"), []) or []
        fills = _loads(latest_ok.get("fills_json"), []) or []
        drift = _loads(latest_ok.get("drift_json"), {}) or {}
        snapshot_payload = {
            "ok": True,
            "broker": latest_ok.get("broker") or "public",
            "broker_label": "Public.com" if str(latest_ok.get("broker") or "") == "public" else None,
            "environment": "live",
            "real_money": str(latest_ok.get("broker") or "") == "public",
            "currency": "USD",
            "cash": _num(latest_ok.get("cash")),
            "buying_power": _num(latest_ok.get("buying_power")),
            "equity": _num(latest_ok.get("equity")),
            "positions_value": _num(latest_ok.get("positions_value")),
            "positions": positions,
            "open_orders": int(latest_ok.get("open_orders_count") or len(open_orders)),
            "open_order_rows": open_orders,
            "fills": fills,
            "synced_at": _iso(last_ok_ts),
            "reconciliation": True,
        }
        summary = _loads(latest_ok.get("summary_json"), {}) or {}
        for key in ("options_trading_level", "account_type", "status", "cash_only_buying_power",
                    "options_buying_power", "day_trade_buying_power", "trade_permissions"):
            if key in summary:
                snapshot_payload[key] = summary.get(key)
        if not snapshot_payload.get("broker_label"):
            snapshot_payload.pop("broker_label", None)

    drift_warnings = [str(w) for w in (drift.get("warnings") or [])]
    warnings: list[str] = []
    if stale and last_ok_ts is not None:
        minutes = int(age_seconds // 60) if age_seconds is not None else 0
        warnings.append(
            f"{STALE_WARNING_PREFIX}: last successful sync was {age_seconds if age_seconds is not None else 'unknown'}s ago "
            f"({minutes}m); refresh to update (limit {int(stale_after)}s)."
        )
    elif stale and last_ok_ts is None and status != "not_configured":
        warnings.append(f"{STALE_WARNING_PREFIX}: no successful live sync yet.")
    if row is not None and (not credential_ok or not latest_ok_row):
        warnings.append("Credential health warning: " + credential_message)
    if fallback_error and (row is None or str(row.get("error") or "") != fallback_error):
        warnings.append("Live sync warning: " + str(fallback_error)[:240])
    warnings.extend(drift_warnings)
    stale_warning = next((w for w in warnings if w.startswith(STALE_WARNING_PREFIX)), None)
    return {
        "read_only": True,
        "configured": bool(latest_ok is not None or (row is not None)),
        "broker": str((row or latest_ok or {}).get("broker") or "public"),
        "source": "Public.com read-only portfolio snapshot (reconciliation sync)",
        "status": status,
        "ok": bool(latest_ok_row and not stale and credential_ok),
        "cached": cached,
        "last_sync_at": _iso(last_sync_ts),
        "last_success_at": _iso(last_ok_ts),
        "age_seconds": age_seconds,
        "stale": bool(stale),
        "stale_warning": stale_warning,
        "stale_after_seconds": stale_after,
        "interval_seconds": interval,
        "credential_ok": bool(credential_ok),
        "credential_health": {
            "ok": bool(credential_ok),
            "message": credential_message,
            "last_checked_at": _iso(last_sync_ts),
            "broker": str((row or latest_ok or {}).get("broker") or "public"),
        },
        "drift": drift,
        "drift_warnings": drift_warnings,
        "warnings": warnings,
        "positions": positions,
        "open_orders": open_orders,
        "open_orders_count": len(open_orders) if latest_ok is not None else int((row or {}).get("open_orders_count") or 0),
        "fills": fills,
        "cash": _num((latest_ok or row or {}).get("cash")),
        "buying_power": _num((latest_ok or row or {}).get("buying_power")),
        "equity": _num((latest_ok or row or {}).get("equity")),
        "positions_value": _num((latest_ok or row or {}).get("positions_value")),
        "snapshot": snapshot_payload,
        "error": str((row or {}).get("error") or fallback_error)[:300] if ((row is not None and row.get("error")) or fallback_error) else None,
        "as_of": _iso(now_ms),
    }


def live_reconciliation_view(settings: Any, db: Database, *, now_ms: int | None = None) -> dict[str, Any]:
    """Read the stored reconciliation state without calling the broker."""
    now = int(now_ms if now_ms is not None else utc_now_ms())
    rows = _rows(db, "SELECT * FROM live_sync_snapshots ORDER BY ts DESC, snapshot_id DESC LIMIT 1", [])
    return _view_from_row(db, settings, rows[0] if rows else None, now_ms=now, cached=True)


def reconcile_live_account(
    settings: Any,
    db: Database,
    gateway: Any,
    *,
    force: bool = False,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Run one read-only reconciliation sync when due, or return the stored view."""
    now = int(now_ms if now_ms is not None else utc_now_ms())
    with _RECONCILE_LOCK:
        rows = _rows(db, "SELECT * FROM live_sync_snapshots ORDER BY ts DESC, snapshot_id DESC LIMIT 1", [])
        latest = rows[0] if rows else None
        interval_ms = int(float(getattr(settings, "live_sync_interval_seconds", 60.0) or 60.0) * 1000)
        if not force and latest is not None and now - int(latest.get("ts") or 0) < interval_ms:
            return _view_from_row(db, settings, latest, now_ms=now, cached=True)

        readiness = {}
        try:
            readiness = gateway.readiness() if gateway is not None else {}
        except Exception as exc:  # noqa: BLE001
            readiness = {"configured": False, "reasons": [f"{type(exc).__name__}: {exc}"]}
        if not readiness.get("configured") or gateway is None:
            reason = "; ".join(readiness.get("reasons") or ["live broker is not configured"])
            # Do not persist a failure row every poll for a broker that was never configured.
            rows = _rows(db, "SELECT * FROM live_sync_snapshots ORDER BY ts DESC, snapshot_id DESC LIMIT 1", [])
            return _view_from_row(
                db, settings, rows[0] if rows else None, now_ms=now,
                cached=True, fallback_error=reason[:240],
            )

        broker = str(getattr(gateway, "broker", "") or readiness.get("broker") or "public")
        environment = str(getattr(gateway, "environment", "") or readiness.get("environment") or "live")
        previous_rows = _rows(
            db, "SELECT * FROM live_sync_snapshots WHERE ok = TRUE ORDER BY ts DESC, snapshot_id DESC LIMIT 1", []
        )
        previous = previous_rows[0] if previous_rows else None
        try:
            snapshot_fn = getattr(gateway, "account_snapshot", None) or gateway.test_connection
            raw = snapshot_fn()
            if not isinstance(raw, dict):
                raise live_mod.LiveOrderError("unexpected live account response")
            if raw.get("ok") is False:
                raise live_mod.LiveOrderError(str(raw.get("error") or "broker account snapshot was not ok"))
        except Exception as exc:  # noqa: BLE001 - record the failed sync and keep the view up
            error = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:300]
            snapshot_id = new_id("lsync")
            fail_row = {
                "snapshot_id": snapshot_id, "ts": now, "broker": broker, "ok": False, "credential_ok": False,
                "cash": None, "buying_power": None, "equity": None, "positions_value": None,
                "open_orders_count": None, "fills_count": None, "positions_json": "[]",
                "open_orders_json": "[]", "fills_json": "[]", "drift_json": json_dumps({"warnings": []}),
                "summary_json": json_dumps({}), "error": error,
            }
            try:
                db.insert_rows("live_sync_snapshots", SNAPSHOT_COLUMNS, [fail_row])
            except Exception:  # noqa: BLE001
                pass
            _record_live_check(db, broker, environment, False, None, error)
            return _view_from_row(db, settings, fail_row, now_ms=now, cached=False)

        positions = raw.get("positions") if isinstance(raw.get("positions"), list) else []
        open_rows = raw.get("open_order_rows") if isinstance(raw.get("open_order_rows"), list) else []
        fills = raw.get("fills") if isinstance(raw.get("fills"), list) else []
        open_count = int(raw.get("open_orders") or 0) if _num(raw.get("open_orders")) is not None else len(open_rows)
        new_events = 0
        for row in open_rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol") or "—")
            if _insert_event(
                db, broker=broker, broker_order_id=str(row.get("order_id") or ""),
                symbol=symbol, asset_class=str(row.get("asset_class") or ""),
                side=str(row.get("side") or ""), quantity=_num(row.get("quantity")),
                fill_price=_num(row.get("limit_price")), status=str(row.get("status") or "open"),
                source="open_order", detail=row,
            ):
                new_events += 1
        for fill in fills:
            if not isinstance(fill, dict):
                continue
            if _insert_event(
                db, broker=broker, broker_order_id=str(fill.get("order_id") or fill.get("fill_id") or ""),
                symbol=str(fill.get("symbol") or "—"), asset_class=str(fill.get("asset_class") or ""),
                side=str(fill.get("side") or ""), quantity=_num(fill.get("quantity")),
                fill_price=_num(fill.get("price")), status=str(fill.get("status") or "filled"),
                source="fill", detail=fill,
            ):
                new_events += 1

        drift_warnings = _drift(
            db, broker=broker, now=now, snapshot=raw, previous=previous,
            open_rows=open_rows, fills=fills, new_events=new_events,
        )
        summary = {
            "options_trading_level": raw.get("options_trading_level"),
            "account_type": raw.get("account_type"),
            "status": raw.get("status"),
            "cash_only_buying_power": raw.get("cash_only_buying_power"),
            "options_buying_power": raw.get("options_buying_power"),
            "day_trade_buying_power": raw.get("day_trade_buying_power"),
            "trade_permissions": raw.get("trade_permissions"),
            "new_events": new_events,
        }
        drift_payload = {
            "warnings": drift_warnings,
            "warnings_count": len(drift_warnings),
            "new_events": new_events,
            "checked_at": now,
        }
        snapshot_id = new_id("lsync")
        row = {
            "snapshot_id": snapshot_id, "ts": now, "broker": broker, "ok": True, "credential_ok": True,
            "cash": _num(raw.get("cash")), "buying_power": _num(raw.get("buying_power")),
            "equity": _num(raw.get("equity")), "positions_value": _num(raw.get("positions_value")),
            "open_orders_count": open_count, "fills_count": len(fills),
            "positions_json": json_dumps(positions[:100]), "open_orders_json": json_dumps(open_rows[:100]),
            "fills_json": json_dumps(fills[:100]), "drift_json": json_dumps(drift_payload),
            "summary_json": json_dumps(summary), "error": None,
        }
        try:
            db.insert_rows("live_sync_snapshots", SNAPSHOT_COLUMNS, [row])
            # Keep the table bounded; reconciliation history is useful but not unbounded.
            old = _rows(
                db,
                "SELECT snapshot_id FROM live_sync_snapshots ORDER BY ts DESC, snapshot_id DESC OFFSET 500",
                [],
            )
            if old:
                db.execute(
                    "DELETE FROM live_sync_snapshots WHERE snapshot_id IN (SELECT snapshot_id FROM live_sync_snapshots "
                    "ORDER BY ts DESC, snapshot_id DESC OFFSET 500)",
                    [],
                )
        except Exception:  # noqa: BLE001 - still return the fetched view
            pass
        _record_live_check(db, broker, environment, True, raw)
        return _view_from_row(db, settings, row, now_ms=now, cached=False)


def reconciliation_loop(
    settings: Any,
    db: Database,
    gateway: Any,
    *,
    stop_event: threading.Event | None = None,
    poll_seconds: float = 15.0,
    log: Callable[[str], None] | None = None,
) -> None:
    """Blocking background loop for read-only live reconciliation."""
    say = log or (lambda _message: None)
    say("read-only live reconciliation loop started; no live orders are ever sent")
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            view = reconcile_live_account(settings, db, gateway)
            if not view.get("cached") and view.get("last_sync_at"):
                say(
                    f"live reconciliation {view.get('status')}: {len(view.get('positions') or [])} position(s), "
                    f"{view.get('open_orders_count', 0)} open order(s), {len(view.get('fills') or [])} fill(s), "
                    f"{len(view.get('drift_warnings') or [])} drift warning(s)"
                )
        except Exception as exc:  # noqa: BLE001 - keep the dashboard alive
            say(f"live reconciliation error: {type(exc).__name__}: {exc}")
        if stop_event is not None:
            if stop_event.wait(max(2.0, float(poll_seconds))):
                break
        else:
            time.sleep(max(2.0, float(poll_seconds)))


__all__ = [
    "SNAPSHOT_COLUMNS",
    "live_reconciliation_view",
    "reconcile_live_account",
    "reconciliation_loop",
]
