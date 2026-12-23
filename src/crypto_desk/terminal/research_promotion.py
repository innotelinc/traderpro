"""Promote a passing Research Lab model to a paper strategy and capped paper rule.

The promotion is paper-only. It re-runs the lab on the server, refuses any model that does
not pass every holdout and walk-forward gate, registers a deterministic strategy spec
(`template="research_lab"`) with a passing validation for the paper trader, and creates a
capped `paper_cycle` automation rule. No live broker endpoint is touched.
"""

from __future__ import annotations

import math
from typing import Any

from ..db import Database
from ..strategies.specs import StrategySpec
from ..utils import json_dumps, new_id, utc_now_ms
from . import automation
from .research_lab import GATES_VERSION, RL_NAME, run_research_lab

STRATEGY_COLUMNS = [
    "strategy_id", "name", "template", "params_json", "spec_hash", "source", "status",
    "generation_run_id", "created_at", "description",
]
VALIDATION_COLUMNS = [
    "validation_id", "experiment_id", "strategy_id", "symbol", "exchange", "timeframe",
    "split_ts", "train_start_ts", "train_end_ts", "holdout_start_ts", "holdout_end_ts",
    "n_candidates", "passed", "gates_json", "metrics_json", "selection_json", "created_at",
]
EXPERIMENT_COLUMNS = [
    "experiment_id", "kind", "strategy_id", "symbol", "created_at", "data_start", "data_end",
    "dataset_hash", "config_json", "code_version", "status", "notes",
]


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _find_model(result: dict[str, Any], model_name: str) -> dict[str, Any] | None:
    name = str(model_name or "").strip().lower()
    for row in result.get("models") or []:
        if str(row.get("name")) == name:
            return row
    rl = result.get("rl") or {}
    if name == str(rl.get("name") or RL_NAME).lower():
        return rl
    return None


def promote_research_model(
    settings: Any,
    db: Database,
    providers: Any,
    body: dict[str, Any],
) -> dict[str, Any]:
    payload = body if isinstance(body, dict) else {}
    symbol = str(payload.get("symbol") or "").strip()
    asset_class = str(payload.get("asset_class") or "crypto").strip().lower()
    timeframe = str(payload.get("timeframe") or "1d").strip().lower()
    model_name = str(payload.get("model") or "").strip().lower()
    if not model_name:
        raise ValueError("model is required for promotion")
    fee_raw = payload.get("fee_bps")
    slip_raw = payload.get("slippage_bps")
    kwargs: dict[str, Any] = {}
    if fee_raw not in (None, ""):
        kwargs["fee_bps"] = fee_raw
    if slip_raw not in (None, ""):
        kwargs["slippage_bps"] = slip_raw
    result = run_research_lab(providers, symbol, asset_class, timeframe, **kwargs)
    row = _find_model(result, model_name)
    if row is None:
        raise ValueError(
            f"model {model_name!r} is not available in the research lab; choose one of: "
            + ", ".join([*(m["name"] for m in result.get("models") or []), RL_NAME])
        )
    gates = list(row.get("gates") or [])
    if not row.get("eligible_for_promotion") or not gates or not all(g.get("passed") for g in gates):
        failed = [str(g.get("label") or g.get("key")) for g in gates if not g.get("passed")]
        raise ValueError("model did not pass the holdout and walk-forward gates: " + "; ".join(failed or ["unknown gate"]))

    now = int(utc_now_ms())
    wf = row.get("walk_forward") or {}
    holdout_summary = {
        "strategy_return": _finite(row.get("strategy_return")),
        "max_drawdown": _finite(row.get("max_drawdown")),
        "trades": int(row.get("trades") or 0),
        "sharpe": _finite(row.get("sharpe")),
        "buy_hold_return": _finite(row.get("buy_hold_return")),
        "accuracy": _finite(row.get("accuracy"), 0.0) if row.get("accuracy") is not None else None,
        "fees_paid_pct": _finite(row.get("fees_paid_pct")),
        "slippage_paid_pct": _finite(row.get("slippage_paid_pct")),
    }
    params: dict[str, Any] = {
        "model": model_name,
        "symbol": result["symbol"],
        "asset_class": result["asset_class"],
        "timeframe": result["timeframe"],
        "threshold": _finite(result.get("probability_threshold"), 0.55),
        "fee_bps": _finite(result.get("fee_bps")),
        "slippage_bps": _finite(result.get("slippage_bps")),
        "features": list(result.get("features") or []),
        "holdout": holdout_summary,
        "walk_forward": {
            "n_folds": int(wf.get("n_folds") or 0),
            "strategy_return": _finite(wf.get("strategy_return")),
            "max_drawdown": _finite(wf.get("max_drawdown")),
            "trades": int(wf.get("trades") or 0),
            "sharpe": _finite(wf.get("sharpe")),
            "buy_hold_return": _finite(wf.get("buy_hold_return")),
        },
        "gates": gates,
        "gates_version": GATES_VERSION,
    }
    if model_name == RL_NAME:
        params["q_table"] = list(result["rl"].get("q_table") or [])
    else:
        params["artifact"] = row.get("artifact") or {}

    try:
        spec = StrategySpec("research_lab", params)
        params_json = json_dumps(params)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"could not encode the promoted model: {exc}") from exc
    strategy_id = spec.strategy_id
    existing = db.query("SELECT created_at, status FROM strategies WHERE strategy_id = ?", [strategy_id])
    prior_created = int(existing.iloc[0]["created_at"]) if not existing.empty and existing.iloc[0].get("created_at") else now
    was_existing = not existing.empty
    passed_count = sum(1 for g in gates if g.get("passed"))
    description = (
        f"Promoted from Research Lab ({model_name}) on {result['symbol']} {result['timeframe']}. "
        f"Fees {result['fee_bps']:g} bps, slippage {result['slippage_bps']:g} bps. "
        f"{passed_count}/{len(gates)} holdout gates passed. Holdout return {holdout_summary['strategy_return']:.2%}, "
        f"walk-forward return {params['walk_forward']['strategy_return']:.2%}. Paper only; no live orders."
    )
    strategy_row = {
        "strategy_id": strategy_id,
        "name": f"Research lab {model_name} · {result['symbol']} {result['timeframe']}",
        "template": "research_lab",
        "params_json": params_json,
        "spec_hash": spec.spec_hash,
        "source": "research_lab",
        "status": "validated",
        "generation_run_id": None,
        "created_at": prior_created,
        "description": description[:600],
    }
    db.insert_rows("strategies", STRATEGY_COLUMNS, [strategy_row], replace_on_conflict=("strategy_id",))

    exchange = settings.exchange if result["asset_class"] == "crypto" else "research_lab"
    tf = str(result["timeframe"])
    split_ts = result.get("holdout_start_ts") or now
    metrics_payload = {
        "holdout": {
            **holdout_summary,
            "trades_closed": holdout_summary["trades"],
            "total_return": holdout_summary["strategy_return"],
            "benchmark_return": holdout_summary["buy_hold_return"],
            "fees_paid": holdout_summary["fees_paid_pct"],
            "slippage_paid": holdout_summary["slippage_paid_pct"],
        },
        "walk_forward": params["walk_forward"],
        "gates": gates,
        "costs": {"fee_bps": result["fee_bps"], "slippage_bps": result["slippage_bps"]},
        "source": "research_lab",
        "gates_version": GATES_VERSION,
        "tested_at": now,
    }
    selection_payload = {
        "mode": "research_lab_promotion",
        "selected_strategy_id": strategy_id,
        "strategy_description": spec.name[:200],
        "family": "research",
        "template": "research_lab",
        "model": model_name,
        "symbol": result["symbol"],
        "asset_class": result["asset_class"],
        "timeframe": tf,
        "n_candidates": len(result.get("models") or []) + 1,
        "gates_passed": passed_count,
        "gates_total": len(gates),
        "paper_only": True,
    }
    existing_val = db.query(
        "SELECT validation_id FROM validations WHERE strategy_id = ? AND symbol = ? AND exchange = ? "
        "AND timeframe = ? AND passed = TRUE ORDER BY created_at DESC LIMIT 1",
        [strategy_id, result["symbol"], exchange, tf],
    )
    if existing_val.empty:
        experiment_id = new_id("exp_research")
        db.insert_rows(
            "experiments", EXPERIMENT_COLUMNS,
            [{
                "experiment_id": experiment_id, "kind": "research_lab_promotion",
                "strategy_id": strategy_id, "symbol": result["symbol"], "created_at": now,
                "data_start": result.get("data_start_ts"), "data_end": result.get("data_end_ts"),
                "dataset_hash": None, "config_json": json_dumps({"selection": selection_payload, "costs": metrics_payload["costs"]}),
                "code_version": "0.1.0", "status": "completed",
                "notes": f"Paper promotion of Research Lab model {model_name} on {result['symbol']} {tf}",
            }],
        )
        validation_id = new_id("val")
        db.insert_rows(
            "validations", VALIDATION_COLUMNS,
            [{
                "validation_id": validation_id, "experiment_id": experiment_id,
                "strategy_id": strategy_id, "symbol": result["symbol"], "exchange": exchange,
                "timeframe": tf, "split_ts": int(split_ts),
                "train_start_ts": result.get("data_start_ts"), "train_end_ts": split_ts,
                "holdout_start_ts": split_ts, "holdout_end_ts": result.get("data_end_ts"),
                "n_candidates": selection_payload["n_candidates"], "passed": True,
                "gates_json": json_dumps(gates), "metrics_json": json_dumps(metrics_payload),
                "selection_json": json_dumps(selection_payload), "created_at": now,
            }],
        )
    else:
        validation_id = str(existing_val.iloc[0]["validation_id"])

    symbol_scope = [result["symbol"]]
    rule_enabled = bool(payload.get("enable_rule", True))
    paper_ready = (
        result["asset_class"] == "crypto"
        and result["symbol"] in tuple(getattr(settings, "symbols", ()) or ())
        and tf == str(getattr(settings, "timeframe", ""))
    )
    paper_ready_reason: str | None = None
    if paper_ready:
        paper_ready_reason = None
    elif result["asset_class"] != "crypto":
        paper_ready_reason = (
            "The paper cycle currently trades OKX crypto symbols only; this stock/ETF model is stored as "
            "a paper strategy and its automation rule stays paused."
        )
    elif result["symbol"] not in tuple(getattr(settings, "symbols", ()) or ()):
        paper_ready_reason = f"{result['symbol']} is not in DESK_SYMBOLS, so the automation rule stays paused."
    else:
        paper_ready_reason = (
            f"Paper cycle timeframe is {getattr(settings, 'timeframe', '')}, not {tf}; the automation rule stays paused."
        )
    if not paper_ready:
        rule_enabled = False
    rule: dict[str, Any] | None = None
    for candidate in automation.list_rules(db):
        cond = candidate.get("conditions") or {}
        if candidate.get("kind") == "paper_cycle" and cond.get("source_strategy_id") == strategy_id:
            rule = candidate
            break
    if rule is None:
        rule = automation.create_rule(db, {
            "name": f"Research paper: {model_name} {result['symbol']} {tf}",
            "kind": "paper_cycle",
            "asset_class": "crypto" if result["asset_class"] == "crypto" else "stocks",
            "symbols": symbol_scope,
            "timeframe": tf,
            "interval_seconds": 3600,
            "enabled": rule_enabled,
            "actions": ["store"],
            "conditions": {
                "paper_max_orders_per_run": 1,
                "paper_max_order_notional": 250.0,
                "paper_max_orders_per_day": 2,
                "promoted_from": "research_lab",
                "source_strategy_id": strategy_id,
            },
        })
    else:
        # Keep existing operator pause state; never enable automatically on repeat promotion.
        rule_enabled = bool(rule.get("enabled"))

    return {
        "status": "promoted",
        "paper_only": True,
        "live_orders": False,
        "already_promoted": was_existing,
        "strategy": {
            "strategy_id": strategy_id,
            "name": strategy_row["name"],
            "template": "research_lab",
            "status": "validated",
            "created_at": prior_created,
            "description": description,
        },
        "validation_id": validation_id,
        "exchange": exchange,
        "timeframe": tf,
        "symbol": result["symbol"],
        "asset_class": result["asset_class"],
        "model": model_name,
        "fee_bps": _finite(result.get("fee_bps")),
        "slippage_bps": _finite(result.get("slippage_bps")),
        "gates": gates,
        "gates_version": GATES_VERSION,
        "holdout": holdout_summary,
        "walk_forward": params["walk_forward"],
        "rule": rule,
        "rule_enabled": bool(rule.get("enabled")) if rule else rule_enabled,
        "paper_ready": paper_ready,
        "paper_ready_reason": paper_ready_reason,
        "dormant": not paper_ready,
        "note": (
            "Paper strategy registered with its passing validation and a capped paper_cycle automation rule. "
            "No live broker endpoint is called. The paper trader still applies its independent risk checks."
        ),
        "promoted_at": now,
    }


__all__ = ["promote_research_model"]
