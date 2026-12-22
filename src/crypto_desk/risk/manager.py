"""Risk manager: volatility sizing, exposure limits, order caps, staleness, kill switch.

The manager is a pure calculator over an explicit account state. It never imports alpha,
backtest, or broker code. Callers persist decisions through the small store helpers below.
"""

from __future__ import annotations

import math
from typing import Any

from ..db import Database
from ..utils import date_utc, json_dumps, new_id, utc_now_ms
from .policy import RiskDecision, RiskPolicy, RiskRequest, RiskState

EPS = 1e-12

RISK_DECISION_COLUMNS = [
    "decision_id",
    "ts",
    "source",
    "account_id",
    "experiment_id",
    "approved",
    "halted",
    "new_entries_allowed",
    "reasons_json",
    "checks_json",
    "desired_weights_json",
    "approved_weights_json",
    "policy_json",
]
RISK_EVENT_COLUMNS = [
    "event_id",
    "ts",
    "account_id",
    "event_type",
    "severity",
    "message",
    "details_json",
]


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


class RiskManager:
    """Evaluate each request against an explicit RiskState."""

    def __init__(
        self,
        policy: RiskPolicy | None = None,
        *,
        state: RiskState | None = None,
        initial_equity: float = 1.0,
    ) -> None:
        self.policy = policy or RiskPolicy()
        self.state = state or RiskState(
            peak_equity=float(initial_equity),
            day_key="",
            day_start_equity=float(initial_equity),
            halted=False,
            halt_reason=None,
        )

    def evaluate(self, request: RiskRequest) -> RiskDecision:
        p = self.policy
        prev = self.state
        ts = int(request.ts_ms)
        equity = _finite(request.equity, -1.0)
        checks: list[dict[str, Any]] = []
        reasons: list[str] = []

        if not (math.isfinite(_finite(request.equity, float("nan"))) and equity > 0):
            checks.append({"name": "equity_valid", "passed": False, "detail": f"equity={request.equity!r}"})
            return self._decision(
                ts, False, prev.halted, False, ("invalid equity: no orders",), checks, request, {}, prev
            )
        checks.append({"name": "equity_valid", "passed": True, "detail": f"equity={equity:.6f}"})

        day_key = request.day_key or date_utc(ts)
        if prev.day_key != day_key:
            day_start = equity
        else:
            day_start = prev.day_start_equity if prev.day_start_equity > 0 else equity
        peak = max(prev.peak_equity, equity) if prev.peak_equity > 0 else equity
        drawdown = 1.0 - equity / peak if peak > 0 else 0.0
        daily_return = equity / day_start - 1.0 if day_start > 0 else 0.0

        # --- hard circuit breakers ---------------------------------------------------
        halted = prev.halted
        halt_reason = prev.halt_reason
        drawdown_ok = drawdown < p.max_drawdown - EPS
        if not drawdown_ok and not halted:
            halted = True
            halt_reason = f"max drawdown {drawdown:.2%} >= {p.max_drawdown:.2%}"
            reasons.append(f"{halt_reason}: kill switch latched; approve liquidation only")
        checks.append(
            {
                "name": "drawdown_limit",
                "passed": bool(drawdown_ok),
                "detail": f"drawdown={drawdown:.6f} limit={p.max_drawdown:.6f}",
            }
        )
        daily_ok = daily_return > -p.max_daily_loss + EPS
        if not daily_ok:
            reasons.append(
                f"daily loss {daily_return:.2%} breached {p.max_daily_loss:.2%}: flatten and block new entries today"
            )
        checks.append(
            {
                "name": "daily_loss_limit",
                "passed": bool(daily_ok),
                "detail": f"daily_return={daily_return:.6f} limit=-{p.max_daily_loss:.6f}",
            }
        )
        checks.append(
            {
                "name": "kill_switch",
                "passed": not halted,
                "detail": halt_reason or "not halted",
            }
        )

        # --- data freshness ----------------------------------------------------------
        q_age = _finite(request.quote_age_seconds, float("nan"))
        b_age = _finite(request.bar_age_seconds, float("nan"))
        quote_ok = math.isfinite(q_age) and 0.0 <= q_age <= p.max_quote_age_seconds
        bar_ok = math.isfinite(b_age) and 0.0 <= b_age <= p.max_bar_age_seconds
        fresh = quote_ok and bar_ok
        if not quote_ok:
            reasons.append(f"stale or invalid quote age {q_age:.1f}s (limit {p.max_quote_age_seconds:.0f}s): no orders")
        if not bar_ok:
            reasons.append(f"stale or invalid bar age {b_age:.1f}s (limit {p.max_bar_age_seconds:.0f}s): no orders")
        checks.append(
            {
                "name": "data_freshness",
                "passed": bool(fresh),
                "detail": f"quote_age={q_age:.1f}s bar_age={b_age:.1f}s",
            }
        )

        # --- sanitize weights --------------------------------------------------------
        keys = sorted(set(request.current_weights) | set(request.desired_weights))
        current = {k: max(0.0, _finite(request.current_weights.get(k, 0.0))) for k in keys}
        desired = {k: min(1.0, max(0.0, _finite(request.desired_weights.get(k, 0.0)))) for k in keys}
        flat_mode = halted or not daily_ok
        new_entries_allowed = fresh and not flat_mode
        approved: dict[str, float]

        if not fresh:
            # Without fresh data no order at all is approved; existing positions stay as marked.
            approved = dict(current)
            approved_ok = False
        else:
            approved_ok = True
            if flat_mode:
                approved = {k: 0.0 for k in keys}
            else:
                active = [k for k in keys if desired[k] > 0.0]
                target: dict[str, float] = {k: 0.0 for k in keys}
                if active:
                    per_asset_vol_budget = p.target_annual_vol / math.sqrt(len(active))
                    for k in active:
                        vol = _finite(request.volatilities.get(k, p.vol_fallback), p.vol_fallback)
                        if not math.isfinite(vol) or vol <= 0:
                            vol = p.vol_fallback
                        vol = max(vol, p.vol_floor)
                        target[k] = min(p.max_symbol_weight, desired[k] * per_asset_vol_budget / vol)
                    gross = sum(target.values())
                    gross_limit = p.effective_max_gross
                    if gross > gross_limit > 0:
                        scale = gross_limit / gross
                        target = {k: v * scale for k, v in target.items()}
                # Allow full reductions, but ramp increases at most max_order_notional_pct per step.
                approved = {}
                for k in keys:
                    delta = target[k] - current[k]
                    if delta > 0:
                        approved[k] = current[k] + min(delta, p.max_order_notional_pct)
                    else:
                        approved[k] = target[k]

        approved = {k: round(float(v), 12) for k, v in approved.items()}
        gross_after = sum(v for v in approved.values() if v > 0)
        max_weight_after = max(approved.values()) if approved else 0.0

        checks.append(
            {
                "name": "gross_exposure",
                "passed": bool((not approved_ok) or gross_after <= p.effective_max_gross + 1e-9),
                "detail": f"gross={gross_after:.6f} limit={p.effective_max_gross:.6f}",
            }
        )
        checks.append(
            {
                "name": "cash_buffer",
                "passed": bool((not approved_ok) or gross_after <= 1.0 - p.min_cash_weight + 1e-9),
                "detail": f"cash_weight={1.0 - gross_after:.6f} min={p.min_cash_weight:.6f}",
            }
        )
        checks.append(
            {
                "name": "symbol_weight_limit",
                "passed": bool((not approved_ok) or max_weight_after <= p.max_symbol_weight + 1e-9),
                "detail": f"max_symbol_weight={max_weight_after:.6f} limit={p.max_symbol_weight:.6f}",
            }
        )
        max_increase = 0.0
        for k in keys:
            inc = approved[k] - current[k]
            if inc > 0 and not flat_mode and fresh:
                max_increase = max(max_increase, inc)
        checks.append(
            {
                "name": "order_size_limit",
                "passed": bool((not fresh) or flat_mode or max_increase <= p.max_order_notional_pct + 1e-9),
                "detail": f"max_increase={max_increase:.6f} limit={p.max_order_notional_pct:.6f}",
            }
        )

        new_state = RiskState(
            peak_equity=peak,
            day_key=day_key,
            day_start_equity=day_start,
            halted=halted,
            halt_reason=halt_reason,
        )
        self.state = new_state
        if not reasons and approved_ok:
            reasons.append("within limits")
        return self._decision(
            ts,
            approved_ok,
            halted,
            new_entries_allowed,
            tuple(reasons),
            checks,
            request,
            approved,
            new_state,
        )

    def _decision(
        self,
        ts: int,
        approved: bool,
        halted: bool,
        new_entries_allowed: bool,
        reasons: tuple[str, ...],
        checks: list[dict[str, Any]],
        request: RiskRequest,
        approved_weights: dict[str, float],
        state: RiskState,
    ) -> RiskDecision:
        return RiskDecision(
            ts_ms=ts,
            approved=approved,
            halted=halted,
            new_entries_allowed=new_entries_allowed,
            reasons=reasons,
            checks=tuple(checks),
            desired_weights={k: float(v) for k, v in request.desired_weights.items()},
            approved_weights=dict(approved_weights),
            state=state,
            policy=self.policy,
        )


def persist_decision(
    db: Database,
    decision: RiskDecision,
    *,
    source: str,
    account_id: str | None = None,
    experiment_id: str | None = None,
) -> str:
    """Store one risk decision (append-only audit trail)."""
    decision_id = new_id("risk")
    db.insert_rows(
        "risk_decisions",
        RISK_DECISION_COLUMNS,
        [
            {
                "decision_id": decision_id,
                "ts": decision.ts_ms,
                "source": source,
                "account_id": account_id,
                "experiment_id": experiment_id,
                "approved": decision.approved,
                "halted": decision.halted,
                "new_entries_allowed": decision.new_entries_allowed,
                "reasons_json": json_dumps(list(decision.reasons)),
                "checks_json": json_dumps(list(decision.checks)),
                "desired_weights_json": json_dumps(decision.desired_weights),
                "approved_weights_json": json_dumps(decision.approved_weights),
                "policy_json": json_dumps(decision.policy.to_dict()),
            }
        ],
    )
    return decision_id


def persist_risk_event(
    db: Database,
    *,
    event_type: str,
    severity: str,
    message: str,
    account_id: str | None = None,
    details: Any = None,
    ts_ms: int | None = None,
) -> str:
    event_id = new_id("revent")
    db.insert_rows(
        "risk_events",
        RISK_EVENT_COLUMNS,
        [
            {
                "event_id": event_id,
                "ts": int(ts_ms if ts_ms is not None else utc_now_ms()),
                "account_id": account_id,
                "event_type": event_type,
                "severity": severity,
                "message": message,
                "details_json": json_dumps(details or {}),
            }
        ],
    )
    return event_id
