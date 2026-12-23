"""Automation rules for the terminal: scheduled scans, options reviews, paper cycles, reports.

A rule stores its schedule, scope, filters, and actions in DuckDB. Runs are append-only.
Rules only call public-data scans, the simulated paper ticket, paper trading, notifications,
and report generation. Sniper rules can place capped long buys on the sim ticket via the
`paper_ticket` action. No automation rule can submit a live broker order.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from ..db import Database
from ..notify.telegram import TelegramNotifier
from ..paper.trader import PaperTrader
from ..reports.daily import generate_daily_report
from ..utils import iso_utc, json_dumps, new_id, utc_now_ms
from . import ticket as ticket_mod
from .sniper import DEFAULT_FILTERS, grade_rank, normalize_filters, run_sniper_scan
from .universe import STOCK_OPTION_UNDERLYINGS

RULE_KINDS = {"sniper_scan", "options_scan", "paper_cycle", "daily_report"}
VALID_SCOPES = {"all", "crypto", "stocks", "options"}
VALID_TIMEFRAMES = {"auto", "15m", "1h", "4h", "1d"}
VALID_ACTIONS = {"store", "notify", "paper_ticket"}
NOTIFY_GRADES = {"A+", "A", "B", "C"}
PAPER_DEFAULT_MIN_GRADE = "A"
PAPER_DEFAULT_MAX_ORDERS_PER_RUN = 1
PAPER_DEFAULT_MAX_ORDER_NOTIONAL = 250.0
PAPER_DEFAULT_MAX_ORDERS_PER_DAY = 2
PAPER_MAX_ORDERS_PER_RUN_LIMIT = 5
PAPER_MAX_ORDERS_PER_DAY_LIMIT = 20
PAPER_MIN_ORDER_NOTIONAL = 10.0
PAPER_MAX_ORDER_NOTIONAL_LIMIT = 10_000.0
GLOBAL_PAPER_MAX_ORDERS_PER_DAY = 20
GLOBAL_PAPER_MAX_DEBIT_PER_DAY = 5_000.0
AUTOMATION_QUOTE_MAX_AGE_SECONDS = {"crypto": 120.0, "stock": 1800.0, "etf": 1800.0}
OLD_DEFAULT_RULE_NAMES = {
    "Sniper scan - all markets", "Options opportunity review", "Paper strategy cycle", "Hourly report refresh",
}
OLD_DEFAULT_OPTION_SYMBOLS = ["BTC-USD", "ETH-USD", "AAPL", "NVDA", "SPY"]
DEFAULT_OPTION_SYMBOLS = ["BTC-USD", "ETH-USD", *(item.symbol for item in STOCK_OPTION_UNDERLYINGS)]
DAY_MS = 86_400_000

RULE_COLUMNS = [
    "rule_id", "name", "kind", "asset_class", "symbols_json", "timeframe", "conditions_json",
    "actions_json", "interval_seconds", "enabled", "created_at", "updated_at", "last_run_at",
    "next_run_at", "last_status", "last_summary",
]
RUN_COLUMNS = [
    "run_id", "rule_id", "started_at", "finished_at", "status", "summary", "details_json", "trigger",
]

_RUNNING: set[str] = set()
_RUNNING_LOCK = threading.Lock()
_TICKET_LOCK = threading.Lock()


def _loads(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if not isinstance(raw, str):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _finite(value: Any, default: float | None = None) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if out == out and out not in (float("inf"), float("-inf")) else default


def _clamped_int(value: Any, default: int, low: int, high: int) -> int:
    number = _finite(value, float(default))
    if number is None:
        number = float(default)
    return int(max(low, min(high, round(number))))


def _rule_to_dict(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["symbols"] = _loads(out.pop("symbols_json", None), []) or []
    out["conditions"] = _loads(out.pop("conditions_json", None), {}) or {}
    out["actions"] = _loads(out.pop("actions_json", None), []) or []
    out["enabled"] = bool(out.get("enabled"))
    out["interval_seconds"] = int(out.get("interval_seconds") or 300)
    return out


def _clean_symbols(raw: Any) -> list[str]:
    if raw in (None, "", []):
        return []
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(s).strip() for s in raw if str(s).strip()]
    else:
        raise ValueError("symbols must be a comma-separated string or a list")
    out: list[str] = []
    for item in items:
        text = item.upper()
        if text not in out:
            out.append(text)
    if len(out) > 50:
        raise ValueError("at most 50 symbols per rule")
    return out


def _clean_paper_caps(raw: Any) -> dict[str, Any]:
    """Single owner for automation ticket cap defaults and clamps."""
    data = raw if isinstance(raw, dict) else {}
    grade = str(data.get("paper_min_grade") or PAPER_DEFAULT_MIN_GRADE).upper()
    if grade not in NOTIFY_GRADES:
        grade = PAPER_DEFAULT_MIN_GRADE
    max_notional = _finite(data.get("paper_max_order_notional"), PAPER_DEFAULT_MAX_ORDER_NOTIONAL)
    if max_notional is None:
        max_notional = PAPER_DEFAULT_MAX_ORDER_NOTIONAL
    max_notional = max(PAPER_MIN_ORDER_NOTIONAL, min(PAPER_MAX_ORDER_NOTIONAL_LIMIT, float(max_notional)))
    return {
        "paper_min_grade": grade,
        "paper_max_orders_per_run": _clamped_int(
            data.get("paper_max_orders_per_run"), PAPER_DEFAULT_MAX_ORDERS_PER_RUN, 1, PAPER_MAX_ORDERS_PER_RUN_LIMIT
        ),
        "paper_max_order_notional": round(float(max_notional), 2),
        "paper_max_orders_per_day": _clamped_int(
            data.get("paper_max_orders_per_day"), PAPER_DEFAULT_MAX_ORDERS_PER_DAY, 1, PAPER_MAX_ORDERS_PER_DAY_LIMIT
        ),
    }


def _clean_conditions(kind: str, raw: Any) -> dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    if kind == "sniper_scan":
        filters = normalize_filters({k: data.get(k) for k in DEFAULT_FILTERS if k in data})
        grade = str(data.get("notify_min_grade") or "A").upper()
        if grade not in NOTIFY_GRADES:
            grade = "A"
        return {
            **filters,
            "notify_min_grade": grade,
            **_clean_paper_caps(data),
        }
    if kind == "options_scan":
        iv = _finite(data.get("notify_min_atm_iv"), 0.8) or 0.8
        return {"notify_min_atm_iv": max(0.1, min(5.0, iv))}
    if kind == "paper_cycle":
        caps = _clean_paper_caps(data)
        out: dict[str, Any] = {
            "paper_max_orders_per_run": caps["paper_max_orders_per_run"],
            "paper_max_order_notional": caps["paper_max_order_notional"],
            "paper_max_orders_per_day": caps["paper_max_orders_per_day"],
            "live_orders": False,
        }
        strategy_id = str(data.get("source_strategy_id") or "").strip()
        if strategy_id:
            out["source_strategy_id"] = strategy_id
        if data.get("promoted_from") == "research_lab":
            out["promoted_from"] = "research_lab"
        return out
    return {}


def _clean_actions(kind: str, raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple, set)):
        items = [str(a).strip().lower() for a in raw]
    elif isinstance(raw, str):
        items = [a.strip().lower() for a in raw.split(",") if a.strip()]
    else:
        items = []
    if kind == "sniper_scan":
        out = [a for a in items if a in VALID_ACTIONS]
    elif kind == "options_scan":
        out = [a for a in items if a in {"store", "notify"}]
    else:
        out = ["store"]
    if "store" not in out:
        out.insert(0, "store")
    return list(dict.fromkeys(out))


def _validate_payload(payload: dict[str, Any], *, existing: dict[str, Any] | None = None, now: int | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("rule payload must be a JSON object")
    now = int(now if now is not None else utc_now_ms())
    base = existing or {}
    kind = str(payload.get("kind") or base.get("kind") or "sniper_scan").strip().lower()
    if kind not in RULE_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(sorted(RULE_KINDS)))
    if existing is not None and existing.get("kind") and kind != existing["kind"]:
        raise ValueError("rule kind cannot be changed; create a new rule instead")
    name = str(payload.get("name") if payload.get("name") is not None else base.get("name") or kind.replace("_", " ").title()).strip()
    if not name:
        name = kind.replace("_", " ").title()
    if len(name) > 80:
        raise ValueError("rule name must be at most 80 characters")
    asset_class = str(payload.get("asset_class") or base.get("asset_class") or "all").strip().lower()
    if asset_class not in VALID_SCOPES:
        raise ValueError("asset_class must be one of: all, crypto, stocks, options")
    timeframe = str(payload.get("timeframe") or base.get("timeframe") or "auto").strip().lower()
    if timeframe not in VALID_TIMEFRAMES:
        raise ValueError("timeframe must be one of: auto, 15m, 1h, 4h, 1d")
    if "symbols" in payload:
        symbols = _clean_symbols(payload.get("symbols"))
    else:
        symbols = _clean_symbols(base.get("symbols") or [])
    if "conditions" in payload:
        conditions = _clean_conditions(kind, payload.get("conditions"))
    else:
        conditions = _clean_conditions(kind, base.get("conditions") or {})
    if "actions" in payload:
        actions = _clean_actions(kind, payload.get("actions"))
    else:
        actions = _clean_actions(kind, base.get("actions") or ["store"])
    interval_raw = payload.get("interval_seconds", base.get("interval_seconds", 300))
    try:
        interval = int(float(interval_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("interval_seconds must be a number") from exc
    if not (30 <= interval <= 86400):
        raise ValueError("interval_seconds must be between 30 and 86400")
    if "enabled" in payload:
        enabled = bool(payload.get("enabled"))
    else:
        enabled = bool(base.get("enabled", True))
    was_enabled = bool(base.get("enabled", False))
    interval_changed = existing is not None and int(base.get("interval_seconds") or 300) != interval
    if existing is None:
        next_run_at = now if enabled else None
    elif enabled and (not was_enabled or base.get("next_run_at") is None or int(base.get("next_run_at") or 0) <= now or interval_changed):
        next_run_at = now + (5000 if not was_enabled else interval * 1000)
    elif not enabled:
        next_run_at = None
    else:
        next_run_at = int(base.get("next_run_at") or now + interval * 1000)
    return {
        "name": name,
        "kind": kind,
        "asset_class": asset_class,
        "symbols": symbols,
        "timeframe": timeframe,
        "conditions": conditions,
        "actions": actions,
        "interval_seconds": interval,
        "enabled": enabled,
        "next_run_at": next_run_at,
    }


def _row_from_rule(rule: dict[str, Any], *, rule_id: str, now: int, created_at: int | None = None) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "name": rule["name"],
        "kind": rule["kind"],
        "asset_class": rule["asset_class"],
        "symbols_json": json_dumps(rule["symbols"]),
        "timeframe": rule["timeframe"],
        "conditions_json": json_dumps(rule["conditions"]),
        "actions_json": json_dumps(rule["actions"]),
        "interval_seconds": int(rule["interval_seconds"]),
        "enabled": bool(rule["enabled"]),
        "created_at": int(created_at if created_at is not None else now),
        "updated_at": now,
        "last_run_at": None,
        "next_run_at": rule.get("next_run_at"),
        "last_status": None,
        "last_summary": None,
    }


def default_rules(now_ms: int | None = None) -> list[dict[str, Any]]:
    now = int(now_ms if now_ms is not None else utc_now_ms())
    specs = [
        {
            "name": "Sniper scan - all markets",
            "kind": "sniper_scan",
            "asset_class": "all",
            "symbols": [],
            "timeframe": "auto",
            "conditions": {
                **DEFAULT_FILTERS,
                "notify_min_grade": "A",
            },
            "actions": ["store", "notify"],
            "interval_seconds": 300,
            "enabled": True,
            "next_run_at": now,
        },
        {
            "name": "Sniper paper execution",
            "kind": "sniper_scan",
            "asset_class": "all",
            "symbols": [],
            "timeframe": "auto",
            "conditions": {
                **DEFAULT_FILTERS,
                "allow_short": False,
                "notify_min_grade": "A",
                "paper_min_grade": "A",
                "paper_max_orders_per_run": 1,
                "paper_max_order_notional": 250.0,
                "paper_max_orders_per_day": 2,
            },
            "actions": ["store", "paper_ticket"],
            "interval_seconds": 900,
            "enabled": True,
            "next_run_at": now,
        },
        {
            "name": "Options opportunity review",
            "kind": "options_scan",
            "asset_class": "options",
            "symbols": list(DEFAULT_OPTION_SYMBOLS),
            "timeframe": "auto",
            "conditions": {"notify_min_atm_iv": 0.8},
            "actions": ["store"],
            "interval_seconds": 900,
            "enabled": False,
            "next_run_at": None,
        },
        {
            "name": "Paper strategy cycle",
            "kind": "paper_cycle",
            "asset_class": "crypto",
            "symbols": [],
            "timeframe": "auto",
            "conditions": {},
            "actions": ["store"],
            "interval_seconds": 300,
            "enabled": False,
            "next_run_at": None,
        },
        {
            "name": "Hourly report refresh",
            "kind": "daily_report",
            "asset_class": "all",
            "symbols": [],
            "timeframe": "auto",
            "conditions": {},
            "actions": ["store"],
            "interval_seconds": 3600,
            "enabled": False,
            "next_run_at": None,
        },
    ]
    out = []
    for spec in specs:
        cleaned = _validate_payload(spec, existing=None, now=now)
        out.append(_row_from_rule(cleaned, rule_id=new_id("rule"), now=now))
    return out


def ensure_default_rules(db: Database, *, now_ms: int | None = None) -> int:
    """Seed defaults on an empty table and upgrade the original 4-rule set with paper execution."""
    now = int(now_ms if now_ms is not None else utc_now_ms())
    count = int(db.scalar("SELECT COUNT(*) FROM automation_rules") or 0)
    if count == 0:
        rows = default_rules(now)
        with db.session():
            db.insert_rows("automation_rules", RULE_COLUMNS, rows)
        return len(rows)
    existing = list_rules(db)
    changed = 0
    # Upgrade the original five-symbol options review rule to the broader default underlyings.
    for rule in existing:
        if (
            rule.get("kind") == "options_scan"
            and rule.get("name") == "Options opportunity review"
            and list(rule.get("symbols") or []) == OLD_DEFAULT_OPTION_SYMBOLS
        ):
            db.execute(
                "UPDATE automation_rules SET symbols_json = ?, updated_at = ? WHERE rule_id = ?",
                [json_dumps(list(DEFAULT_OPTION_SYMBOLS)), now, rule["rule_id"]],
            )
            changed += 1
    names = {str(r.get("name") or "") for r in existing}
    has_ticket_action = any("paper_ticket" in (r.get("actions") or []) for r in existing)
    if has_ticket_action or "Sniper paper execution" in names or not OLD_DEFAULT_RULE_NAMES.issubset(names):
        return changed
    spec = next((row for row in default_rules(now) if row["name"] == "Sniper paper execution"), None)
    if spec is None:
        return changed
    with db.session():
        db.insert_rows("automation_rules", RULE_COLUMNS, [spec])
    return changed + 1


def list_rules(db: Database) -> list[dict[str, Any]]:
    frame = db.query("SELECT * FROM automation_rules ORDER BY created_at ASC, rule_id ASC")
    return [_rule_to_dict(r) for r in frame.to_dict(orient="records")] if not frame.empty else []


def get_rule(db: Database, rule_id: str) -> dict[str, Any]:
    frame = db.query("SELECT * FROM automation_rules WHERE rule_id = ?", [rule_id])
    if frame.empty:
        raise KeyError(f"automation rule not found: {rule_id}")
    return _rule_to_dict(frame.iloc[0].to_dict())


def create_rule(db: Database, payload: dict[str, Any]) -> dict[str, Any]:
    now = int(utc_now_ms())
    cleaned = _validate_payload(payload, existing=None, now=now)
    row = _row_from_rule(cleaned, rule_id=new_id("rule"), now=now)
    db.insert_rows("automation_rules", RULE_COLUMNS, [row])
    return get_rule(db, row["rule_id"])


def update_rule(db: Database, rule_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    existing = get_rule(db, rule_id)
    now = int(utc_now_ms())
    cleaned = _validate_payload(payload, existing=existing, now=now)
    db.execute(
        "UPDATE automation_rules SET name = ?, asset_class = ?, symbols_json = ?, timeframe = ?, "
        "conditions_json = ?, actions_json = ?, interval_seconds = ?, enabled = ?, updated_at = ?, "
        "next_run_at = ? WHERE rule_id = ?",
        [
            cleaned["name"], cleaned["asset_class"], json_dumps(cleaned["symbols"]), cleaned["timeframe"],
            json_dumps(cleaned["conditions"]), json_dumps(cleaned["actions"]), int(cleaned["interval_seconds"]),
            bool(cleaned["enabled"]), now, cleaned["next_run_at"], rule_id,
        ],
    )
    return get_rule(db, rule_id)


def delete_rule(db: Database, rule_id: str) -> bool:
    get_rule(db, rule_id)
    db.execute("DELETE FROM automation_rules WHERE rule_id = ?", [rule_id])
    return True


def recent_runs(db: Database, *, limit: int = 25) -> list[dict[str, Any]]:
    frame = db.query(
        "SELECT * FROM automation_runs ORDER BY started_at DESC, run_id DESC LIMIT ?", [int(limit)]
    )
    if frame.empty:
        return []
    out: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        item = dict(row)
        item["details"] = _loads(item.pop("details_json", None), {})
        out.append(item)
    return out


def _claim(rule_id: str) -> bool:
    with _RUNNING_LOCK:
        if rule_id in _RUNNING:
            return False
        _RUNNING.add(rule_id)
        return True


def _release(rule_id: str) -> None:
    with _RUNNING_LOCK:
        _RUNNING.discard(rule_id)


def is_running(rule_id: str) -> bool:
    with _RUNNING_LOCK:
        return rule_id in _RUNNING


def _condense(candidate: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "symbol", "asset_class", "name", "timeframe", "grade", "score", "bias", "setup",
        "price", "change_pct", "entry", "stop", "target", "reward_risk",
    )
    return {k: candidate.get(k) for k in keys}


def _notify(notifier: Any, *, event_type: str, message: str, meta: dict[str, Any]) -> dict[str, Any]:
    try:
        result = notifier.send(event_type=event_type, message=message, meta=meta)
        return result if isinstance(result, dict) else {"status": "sent"}
    except Exception as exc:  # noqa: BLE001 - alert failure must not lose the rule run
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:200]}


def _automation_orders_today(db: Database, now_ms: int, *, rule_id: str | None = None) -> dict[str, Any]:
    """Automation-origin ticket order count and all-in debit since the UTC day start."""
    day_start = int(now_ms) - (int(now_ms) % DAY_MS)
    return ticket_mod.automation_orders_since(db, day_start, rule_id=rule_id)


def _place_paper_ticket_order(
    settings: Any,
    db: Database,
    providers: Any,
    *,
    candidate: dict[str, Any],
    cap: float,
    rule: dict[str, Any],
) -> dict[str, Any]:
    """Submit one market buy on the sim ticket. The all-in debit (notional + fee) stays within cap."""
    symbol = str(candidate.get("symbol") or "")
    cls = str(candidate.get("asset_class") or "")
    max_age = float(AUTOMATION_QUOTE_MAX_AGE_SECONDS.get(cls, 120.0))
    payload: dict[str, Any] = {
        "asset_class": cls, "symbol": symbol, "side": "buy", "order_type": "market", "notional": float(cap),
    }
    preview = ticket_mod.preview_ticket(
        db, providers, settings, payload, require_spread=True, max_quote_age_seconds=max_age
    )
    if not preview.get("ok"):
        return {
            "status": "skipped", "symbol": symbol, "asset_class": cls,
            "reason": preview.get("reason") or "blocked by ticket checks",
        }
    total = float(preview.get("notional") or 0.0) + float(preview.get("fee") or 0.0)
    if total > float(cap) + 1e-9:
        quantity = float(preview.get("quantity") or 0.0) * (float(cap) / total)
        payload = {
            "asset_class": cls, "symbol": symbol, "side": "buy", "order_type": "market", "quantity": quantity,
        }
        preview = ticket_mod.preview_ticket(
            db, providers, settings, payload, max_all_in=float(cap),
            require_spread=True, max_quote_age_seconds=max_age,
        )
        if not preview.get("ok"):
            return {
                "status": "skipped", "symbol": symbol, "asset_class": cls,
                "reason": preview.get("reason") or "blocked by ticket checks after sizing to cap",
            }
        total = float(preview.get("notional") or 0.0) + float(preview.get("fee") or 0.0)
        if total > float(cap) + 1e-6:
            return {
                "status": "skipped", "symbol": symbol, "asset_class": cls,
                "reason": f"all-in cost {total:,.2f} would exceed the cap {float(cap):,.2f}",
            }
    result = ticket_mod.submit_ticket_order(
        settings, db, providers, payload,
        origin={"type": "automation", "rule_id": rule.get("rule_id"), "rule_name": rule.get("name")},
        max_all_in=float(cap), require_spread=True, max_quote_age_seconds=max_age,
    )
    order = result.get("order") or {}
    return {
        "status": result.get("status") or order.get("status"), "symbol": symbol, "asset_class": cls,
        "order_id": order.get("order_id"), "side": "buy", "order_type": "market",
        "quantity": order.get("quantity"), "notional": order.get("notional"), "fee": order.get("fee"),
        "fill_price": order.get("fill_price"), "mode": order.get("mode"), "broker": order.get("broker"),
    }


def _run_ticket_orders(
    settings: Any,
    db: Database,
    providers: Any,
    rule: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    """Open simulated long ticket orders for top Sniper candidates under the rule's explicit caps."""
    conditions = dict(rule.get("conditions") or {})
    caps = _clean_paper_caps(conditions)
    min_grade = caps["paper_min_grade"]
    max_orders = caps["paper_max_orders_per_run"]
    cap = caps["paper_max_order_notional"]
    max_daily = caps["paper_max_orders_per_day"]
    rule_id = str(rule.get("rule_id") or "")
    now = int(utc_now_ms())
    rule_before = _automation_orders_today(db, now, rule_id=rule_id)
    global_before = _automation_orders_today(db, now)
    placed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    pool: list[dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        sym = str(candidate.get("symbol") or "")
        cls = str(candidate.get("asset_class") or "")
        if cls not in ticket_mod.TICKET_ASSET_CLASSES:
            skipped.append({
                "symbol": sym, "asset_class": cls,
                "reason": "ticket handles spot crypto, stocks, and ETFs only (no option orders)",
            })
            continue
        if str(candidate.get("bias") or "").upper() != "LONG":
            skipped.append({
                "symbol": sym, "asset_class": cls,
                "reason": "ticket is long-only and cannot open a short idea",
            })
            continue
        if grade_rank(candidate.get("grade")) < grade_rank(min_grade):
            skipped.append({
                "symbol": sym, "asset_class": cls,
                "reason": f"grade {candidate.get('grade')} is below paper minimum {min_grade}",
            })
            continue
        if not sym or sym in seen:
            continue
        seen.add(sym)
        pool.append(candidate)
    pool.sort(key=lambda c: (-float(c.get("score") or 0.0), str(c.get("symbol") or "")))
    remaining_rule = max(0, max_daily - int(rule_before["count"]))
    remaining_global_orders = max(0, GLOBAL_PAPER_MAX_ORDERS_PER_DAY - int(global_before["count"]))
    remaining_global_debit = max(0.0, GLOBAL_PAPER_MAX_DEBIT_PER_DAY - float(global_before["debit"]))
    slots = min(max_orders, remaining_rule, remaining_global_orders)
    if remaining_rule <= 0:
        skipped.append({
            "symbol": "*",
            "reason": f"rule daily paper order cap reached ({rule_before['count']}/{max_daily})",
        })
    elif remaining_global_orders <= 0:
        skipped.append({
            "symbol": "*",
            "reason": f"server daily automation order cap reached ({global_before['count']}/{GLOBAL_PAPER_MAX_ORDERS_PER_DAY})",
        })
    elif remaining_global_debit < PAPER_MIN_ORDER_NOTIONAL:
        slots = 0
        skipped.append({
            "symbol": "*",
            "reason": f"server daily automation notional cap reached (${float(global_before['debit']):,.2f}/${GLOBAL_PAPER_MAX_DEBIT_PER_DAY:,.2f})",
        })
    for candidate in pool[:slots]:
        with _TICKET_LOCK:
            current_rule = _automation_orders_today(db, int(utc_now_ms()), rule_id=rule_id)
            current_global = _automation_orders_today(db, int(utc_now_ms()))
            remaining_debit = GLOBAL_PAPER_MAX_DEBIT_PER_DAY - float(current_global["debit"])
            limit_reason: str | None = None
            if int(current_rule["count"]) >= max_daily:
                limit_reason = f"rule daily paper order cap reached ({current_rule['count']}/{max_daily})"
            elif int(current_global["count"]) >= GLOBAL_PAPER_MAX_ORDERS_PER_DAY:
                limit_reason = (
                    f"server daily automation order cap reached "
                    f"({current_global['count']}/{GLOBAL_PAPER_MAX_ORDERS_PER_DAY})"
                )
            elif remaining_debit < PAPER_MIN_ORDER_NOTIONAL:
                limit_reason = (
                    f"server daily automation notional cap reached "
                    f"(${float(current_global['debit']):,.2f}/${GLOBAL_PAPER_MAX_DEBIT_PER_DAY:,.2f})"
                )
            if limit_reason:
                skipped.append({"symbol": candidate.get("symbol"), "reason": limit_reason})
                break
            effective_cap = min(float(cap), remaining_debit)
            try:
                outcome = _place_paper_ticket_order(
                    settings, db, providers, candidate=candidate, cap=effective_cap, rule=rule
                )
            except Exception as exc:  # noqa: BLE001 - one order failure must not lose the run record
                outcome = {
                    "status": "skipped", "symbol": candidate.get("symbol"),
                    "asset_class": candidate.get("asset_class"),
                    "reason": f"{type(exc).__name__}: {exc}"[:240],
                }
        if outcome.get("status") in {"filled", "open"}:
            placed.append(outcome)
        else:
            skipped.append(outcome)
    per_run_limited = (
        slots == max_orders and remaining_rule >= max_orders and remaining_global_orders >= max_orders
        and len(pool) > slots
    )
    if per_run_limited:
        for candidate in pool[slots:]:
            skipped.append({
                "symbol": candidate.get("symbol"), "asset_class": candidate.get("asset_class"),
                "reason": f"per-run paper order cap reached ({max_orders})",
            })
    rule_after = _automation_orders_today(db, int(utc_now_ms()), rule_id=rule_id)
    global_after = _automation_orders_today(db, int(utc_now_ms()))
    return {
        "orders": placed,
        "skipped": skipped[:25],
        "caps": {
            "min_grade": min_grade,
            "max_orders_per_run": max_orders,
            "max_order_notional": round(float(cap), 2),
            "max_orders_per_day": max_daily,
            "server_max_orders_per_day": GLOBAL_PAPER_MAX_ORDERS_PER_DAY,
            "server_max_debit_per_day": GLOBAL_PAPER_MAX_DEBIT_PER_DAY,
        },
        "daily_before": int(rule_before["count"]),
        "daily_after": int(rule_after["count"]),
        "global_daily_before": int(global_before["count"]),
        "global_daily_after": int(global_after["count"]),
        "global_debit_after": round(float(global_after["debit"]), 6),
        "quote_policy": {"require_valid_spread": True, "max_age_seconds": AUTOMATION_QUOTE_MAX_AGE_SECONDS},
        "paper_only": True,
    }


def _run_sniper(settings: Any, db: Database, providers: Any, rule: dict[str, Any], actions: list[str], notifier: Any) -> tuple[str, str, dict[str, Any]]:
    conditions = dict(rule.get("conditions") or {})
    filters = {k: conditions[k] for k in DEFAULT_FILTERS if k in conditions}
    result = run_sniper_scan(
        settings, db, providers,
        {
            "asset_class": rule.get("asset_class") or "all",
            "timeframe": rule.get("timeframe") or "auto",
            "symbols": rule.get("symbols") or None,
            "filters": filters,
        },
    )
    eligible = result.get("candidates") or []
    top = eligible[0] if eligible else None
    if top:
        summary = (
            f"Scanned {result['n_scanned']}: {result['n_candidates']} setup(s); top "
            f"{top['symbol']} {top['grade']} score {top['score']:.0f} ({top['bias']} {top['setup']})"
        )
    else:
        summary = f"Scanned {result['n_scanned']}: no setups passed filters"
    details: dict[str, Any] = {
        "scan_id": result["scan_id"],
        "status": result["status"],
        "n_scanned": result["n_scanned"],
        "n_candidates": result["n_candidates"],
        "grade_counts": result["grade_counts"],
        "errors": result["errors"][:5],
        "top": [_condense(c) for c in eligible[:5]],
    }
    notify_min = str(conditions.get("notify_min_grade") or "A").upper()
    if "notify" in actions and top and grade_rank(top["grade"]) >= grade_rank(notify_min):
        lines = [f"TraderPro Sniper: {len(eligible)} setup(s), top grade {top['grade']}"]
        for c in eligible[:3]:
            lines.append(
                f"{c['grade']} {c['symbol']} | {c['bias']} {c['setup']} | score {c['score']:.0f} | "
                f"entry {c['entry']} stop {c['stop']} target {c['target']} | R/R {c['reward_risk']}"
            )
        lines.append("Research output only. Paper trading is the default; check the terminal before acting.")
        details["notification"] = _notify(
            notifier, event_type="sniper_setup", message="\n".join(lines),
            meta={"rule_id": rule.get("rule_id"), "scan_id": result["scan_id"], "notify_min_grade": notify_min},
        )
    if "paper_ticket" in actions:
        ticket_details = _run_ticket_orders(settings, db, providers, rule, eligible)
        details["ticket"] = ticket_details
        caps = ticket_details["caps"]
        summary = (
            f"{summary}; paper ticket {len(ticket_details['orders'])} placed, {len(ticket_details['skipped'])} skipped "
            f"(caps: ${caps['max_order_notional']:,.0f}/order, {caps['max_orders_per_run']}/run, "
            f"{caps['max_orders_per_day']}/day)"
        )
    return "ok", summary, details


def _default_run_symbols(providers: Any) -> list[str]:
    """Broad default option universe: crypto, top US movers, then preset underlyings (cap 20)."""
    ordered = ["BTC-USD", "ETH-USD"]
    top_fn = getattr(providers, "top_stock_universe", None)
    if callable(top_fn):
        try:
            for inst in list(top_fn(limit=12) or []):
                if getattr(inst, "asset_class", "") in {"stock", "etf"} and inst.symbol not in ordered:
                    ordered.append(str(inst.symbol))
        except Exception:  # noqa: BLE001 - fall back to the static presets
            pass
    for sym in DEFAULT_OPTION_SYMBOLS:
        if sym not in ordered:
            ordered.append(sym)
    return ordered[:20]


def _run_options(settings: Any, db: Database, providers: Any, rule: dict[str, Any], actions: list[str], notifier: Any) -> tuple[str, str, dict[str, Any]]:
    configured = list(rule.get("symbols") or [])
    symbols = _default_run_symbols(providers) if not configured or configured == DEFAULT_OPTION_SYMBOLS else configured
    conditions = dict(rule.get("conditions") or {})
    threshold = _finite(conditions.get("notify_min_atm_iv"), 0.8) or 0.8
    items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for raw in symbols:
        sym = str(raw).upper()
        cls = "crypto_option" if sym.endswith("-USD") else "stock_option"
        try:
            summary = providers.option_summary(cls, sym)
        except Exception as exc:  # noqa: BLE001
            errors.append({"symbol": sym, "error": str(exc)[:200]})
            continue
        if summary.get("error"):
            errors.append({"symbol": sym, "error": str(summary["error"])[:200]})
            continue
        items.append(
            {
                "underlying": sym, "asset_class": cls, "spot": summary.get("spot"),
                "atm_iv": summary.get("atm_iv"), "dte": summary.get("dte"),
                "pcr_oi": summary.get("pcr_oi"), "pcr_volume": summary.get("pcr_volume"),
                "skew": summary.get("skew"), "max_pain": summary.get("max_pain"),
                "expected_move_pct": summary.get("expected_move_pct"), "idea": summary.get("idea"),
                "tags": summary.get("tags") or [], "source": summary.get("source"),
                "delayed": bool(summary.get("delayed")),
            }
        )
    high = [i for i in items if i.get("atm_iv") is not None and float(i["atm_iv"]) >= threshold]
    summary_text = f"Reviewed {len(items)} option chain(s); {len(high)} at or above ATM IV {threshold * 100:.0f}%"
    details: dict[str, Any] = {"items": items, "errors": errors, "notify_min_atm_iv": threshold, "high_iv": high}
    if "notify" in actions and high:
        focus = high
        lines = [f"TraderPro Options Review: {len(items)} chains, {len(high)} elevated IV"]
        for i in focus[:5]:
            iv = f"{i['atm_iv'] * 100:.1f}%" if i.get("atm_iv") is not None else "n/a"
            lines.append(f"{i['underlying']}: {i['idea']} | ATM IV {iv} | DTE {i.get('dte')} | {', '.join(i.get('tags') or [])}")
        lines.append("Descriptive analytics only; not a recommendation.")
        details["notification"] = _notify(
            notifier, event_type="options_review", message="\n".join(lines),
            meta={"rule_id": rule.get("rule_id"), "underlyings": [i["underlying"] for i in focus[:5]]},
        )
    return "ok", summary_text, details


def _run_paper(
    settings: Any, db: Database, rule: dict[str, Any], notifier: Any, providers: Any = None
) -> tuple[str, str, dict[str, Any]]:
    symbols = rule.get("symbols") or None
    conditions = dict(rule.get("conditions") or {})
    caps = _clean_paper_caps(conditions)
    source_strategy_id = str(conditions.get("source_strategy_id") or "").strip() or None
    trader = PaperTrader(settings, db, notifier=notifier)
    try:
        result = trader.step(
            symbols=symbols,
            max_orders_per_run=int(caps["paper_max_orders_per_run"]),
            max_order_notional=float(caps["paper_max_order_notional"]),
            strategy_id=source_strategy_id,
            max_orders_per_day=int(caps["paper_max_orders_per_day"]),
        )
    finally:
        trader.close()
    ticket_sync: dict[str, Any] | None = None
    if providers is not None:
        try:
            from . import ticket as ticket_mod

            sync = ticket_mod.process_open_ticket_orders(settings, db, providers)
            ticket_sync = {
                "checked": sync.get("checked", 0),
                "filled": len(sync.get("filled") or []),
                "still_open": sync.get("still_open", 0),
                "skipped": len(sync.get("skipped") or []),
            }
        except Exception as exc:  # noqa: BLE001 - ticket sync must not fail the paper rule
            ticket_sync = {"error": f"{type(exc).__name__}: {exc}"[:200]}
    status = "ok" if result.get("status") != "error" else "error"
    summary = (
        f"Paper cycle {result.get('status')}: fills {len(result.get('fills') or [])}, "
        f"equity {result.get('equity')}, halted {result.get('halted')}"
    )
    if ticket_sync is not None:
        summary += f"; ticket sync filled {ticket_sync.get('filled', 0)} of {ticket_sync.get('checked', 0)} resting order(s)"
    details = {
        "ts": result.get("ts"), "status": result.get("status"), "equity": result.get("equity"),
        "cash": result.get("cash"), "fills": len(result.get("fills") or []),
        "orders": len(result.get("orders") or []), "halted": result.get("halted"),
        "reasons": (result.get("reasons") or [])[:5],
        "source_strategy_id": source_strategy_id,
        "paper_max_orders_per_run": int(caps["paper_max_orders_per_run"]),
        "paper_max_order_notional": float(caps["paper_max_order_notional"]),
        "paper_max_orders_per_day": int(caps["paper_max_orders_per_day"]),
        "live_orders": False,
    }
    if ticket_sync is not None:
        details["ticket_sync"] = ticket_sync
    return status, summary, details


def _run_report(settings: Any, db: Database, rule: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    report = generate_daily_report(settings, db)
    summary = f"Report refreshed: {report['report_date']} ({report['n_sections']} sections)"
    details = {"report_id": report["report_id"], "report_date": report["report_date"], "path": report["path"], "n_sections": report["n_sections"]}
    return "ok", summary, details


def run_rule(
    settings: Any,
    db: Database,
    rule: dict[str, Any],
    *,
    trigger: str = "manual",
    providers: Any = None,
    notifier: Any = None,
) -> dict[str, Any]:
    """Execute one rule immediately and persist the run and rule status."""
    rule_id = str(rule.get("rule_id") or "")
    if not rule_id:
        raise ValueError("rule has no rule_id")
    if not _claim(rule_id):
        return {
            "run_id": None, "rule_id": rule_id, "status": "skipped",
            "summary": "rule is already running", "trigger": trigger, "details": {},
        }
    started_at = int(utc_now_ms())
    status, summary, details = "ok", "", {}
    try:
        if providers is None:
            from .providers import PublicProviders

            providers = PublicProviders()
        if notifier is None:
            notifier = TelegramNotifier(db)
        actions = list(rule.get("actions") or [])
        kind = str(rule.get("kind") or "")
        if kind == "sniper_scan":
            status, summary, details = _run_sniper(settings, db, providers, rule, actions, notifier)
        elif kind == "options_scan":
            status, summary, details = _run_options(settings, db, providers, rule, actions, notifier)
        elif kind == "paper_cycle":
            status, summary, details = _run_paper(settings, db, rule, notifier, providers=providers)
        elif kind == "daily_report":
            status, summary, details = _run_report(settings, db, rule)
        else:
            raise ValueError(f"unsupported rule kind: {kind}")
    except Exception as exc:  # noqa: BLE001 - failures are recorded in the run log
        status = "error"
        summary = f"{type(exc).__name__}: {exc}"[:300]
        details = {"error": summary}
    finally:
        finished_at = int(utc_now_ms())
        run_id = new_id("arun")
        try:
            db.insert_rows(
                "automation_runs", RUN_COLUMNS,
                [{
                    "run_id": run_id, "rule_id": rule_id, "started_at": started_at,
                    "finished_at": finished_at, "status": status, "summary": summary[:400],
                    "details_json": json_dumps(details), "trigger": trigger,
                }],
            )
            interval = int(rule.get("interval_seconds") or 300)
            next_run = finished_at + interval * 1000 if bool(rule.get("enabled")) else None
            db.execute(
                "UPDATE automation_rules SET last_run_at = ?, last_status = ?, last_summary = ?, next_run_at = ? WHERE rule_id = ?",
                [finished_at, status, summary[:400], next_run, rule_id],
            )
        finally:
            _release(rule_id)
    return {
        "run_id": run_id, "rule_id": rule_id, "status": status, "summary": summary,
        "started_at": started_at, "finished_at": finished_at, "details": details, "trigger": trigger,
    }


def run_rule_by_id(
    settings: Any,
    db: Database,
    rule_id: str,
    *,
    trigger: str = "manual",
    providers: Any = None,
    notifier: Any = None,
) -> dict[str, Any]:
    return run_rule(
        settings, db, get_rule(db, rule_id), trigger=trigger, providers=providers, notifier=notifier
    )


def run_due_rules(
    settings: Any,
    db: Database,
    *,
    providers: Any = None,
    notifier: Any = None,
    limit: int = 3,
    now_ms: int | None = None,
) -> list[dict[str, Any]]:
    """Run enabled rules whose next_run_at is due. Returns the run results."""
    ensure_default_rules(db)
    now = int(now_ms if now_ms is not None else utc_now_ms())
    frame = db.query(
        "SELECT * FROM automation_rules WHERE enabled = TRUE AND (next_run_at IS NULL OR next_run_at <= ?) "
        "ORDER BY COALESCE(next_run_at, 0) ASC, created_at ASC LIMIT ?",
        [now, int(limit)],
    )
    if frame.empty:
        return []
    if providers is None:
        from .providers import PublicProviders

        providers = PublicProviders()
    results: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        rule = _rule_to_dict(row)
        try:
            result = run_rule(
                settings, db, rule, trigger="schedule", providers=providers, notifier=notifier
            )
        except Exception as exc:  # noqa: BLE001 - keep the loop alive
            result = {
                "run_id": None, "rule_id": rule["rule_id"], "status": "error",
                "summary": f"{type(exc).__name__}: {exc}"[:300], "trigger": "schedule", "details": {},
            }
        if result.get("run_id") is not None or result.get("status") != "skipped":
            results.append(result)
    return results


def automation_loop(
    settings: Any,
    db: Database,
    providers: Any,
    *,
    stop_event: threading.Event | None = None,
    poll_seconds: float = 10.0,
    log: Callable[[str], None] | None = None,
) -> None:
    """Blocking background loop that runs due automation rules."""
    say = log or (lambda _message: None)
    try:
        ensure_default_rules(db)
    except Exception as exc:  # noqa: BLE001
        say(f"automation: could not seed default rules: {type(exc).__name__}: {exc}")
    say(f"automation loop started (poll={poll_seconds}s); rules are paper/scan only")
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        try:
            results = run_due_rules(settings, db, providers=providers, limit=2)
            for result in results:
                if result.get("run_id") is not None:
                    say(
                        f"automation {result.get('rule_id')} [{result.get('trigger')}] "
                        f"{result.get('status')}: {result.get('summary')}"
                    )
        except Exception as exc:  # noqa: BLE001 - keep the dashboard alive
            say(f"automation loop error: {type(exc).__name__}: {exc}")
        if stop_event is not None:
            if stop_event.wait(max(1.0, float(poll_seconds))):
                break
        else:
            time.sleep(max(1.0, float(poll_seconds)))


__all__ = [
    "RULE_COLUMNS",
    "RULE_KINDS",
    "RUN_COLUMNS",
    "automation_loop",
    "create_rule",
    "default_rules",
    "delete_rule",
    "ensure_default_rules",
    "get_rule",
    "is_running",
    "list_rules",
    "recent_runs",
    "run_due_rules",
    "run_rule",
    "run_rule_by_id",
    "update_rule",
]
