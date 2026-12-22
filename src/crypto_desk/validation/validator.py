"""Holdout validation: split once, select on train, evaluate on untouched holdout."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from ..backtest.engine import run_backtest
from ..backtest.store import record_backtest
from ..config import CostConfig, ValidationConfig
from ..datasets import frame_fingerprint, load_feature_frame
from ..db import Database
from ..risk.policy import RiskPolicy
from ..strategies.ml import holdout_signals, model_summary, save_ml_model
from ..strategies.registry import get_spec, set_strategy_status
from ..strategies.specs import StrategySpec, is_ml_template, strategy_family
from ..strategies.templates import generate_signals
from ..utils import json_dumps, new_id, utc_now_ms
from .gates import evaluate_gates, gates_passed
from .independent_engine import simulate_independent

VALIDATION_COLUMNS = [
    "validation_id",
    "experiment_id",
    "strategy_id",
    "symbol",
    "exchange",
    "timeframe",
    "split_ts",
    "train_start_ts",
    "train_end_ts",
    "holdout_start_ts",
    "holdout_end_ts",
    "n_candidates",
    "passed",
    "gates_json",
    "metrics_json",
    "selection_json",
    "created_at",
]


def choose_split(n_bars: int, config: ValidationConfig | None = None) -> int:
    """Return the first holdout index. Train is [0, idx), holdout is [idx, n)."""
    cfg = config or ValidationConfig()
    if not (0.0 < cfg.holdout_fraction < 1.0):
        raise ValueError("holdout_fraction must be between 0 and 1")
    if n_bars < cfg.min_train_bars + cfg.min_holdout_bars:
        raise ValueError(
            f"Need at least {cfg.min_train_bars + cfg.min_holdout_bars} bars for train+holdout, got {n_bars}"
        )
    holdout_bars = max(int(round(n_bars * cfg.holdout_fraction)), cfg.min_holdout_bars)
    holdout_bars = min(holdout_bars, n_bars - cfg.min_train_bars)
    if holdout_bars < cfg.min_holdout_bars:
        raise ValueError("Not enough bars for the configured holdout")
    return int(n_bars - holdout_bars)


def _relative_diff(a: float, b: float) -> float:
    return abs(float(a) - float(b)) / max(1.0, abs(float(b)))


def _refresh_strategy_status(db: Database, strategy_id: str) -> str:
    """Set registry status from the latest validation in every symbol/exchange/timeframe scope.

    A strategy is 'validated' when at least one scope's latest validation passed. Paper
    eligibility still requires the latest validation in that specific scope to have passed,
    so a failure on one symbol does not revoke a pass on another symbol.
    """
    latest = db.query(
        """
        SELECT passed FROM (
            SELECT passed, ROW_NUMBER() OVER (
                PARTITION BY strategy_id, symbol, exchange, timeframe
                ORDER BY created_at DESC, validation_id DESC
            ) AS rn
            FROM validations WHERE strategy_id = ?
        ) WHERE rn = 1
        """,
        [strategy_id],
    )
    any_passed = bool(latest["passed"].astype(bool).any()) if not latest.empty else False
    status = "validated" if any_passed else "not_validated"
    set_strategy_status(db, strategy_id, status)
    return status


def validate_strategy(
    db: Database,
    *,
    frame,
    spec: StrategySpec,
    symbol: str,
    exchange: str,
    timeframe: str,
    costs: CostConfig | None = None,
    policy: RiskPolicy | None = None,
    vconfig: ValidationConfig | None = None,
    n_candidates: int = 1,
    selection: dict[str, Any] | None = None,
    notes: str | None = None,
    rebalance_tolerance: float = 0.01,
) -> dict[str, Any]:
    """Validate one fixed strategy spec on a chronological holdout.

    `frame` must contain causal features for the whole period. Holdout features may use
    training history (the past) but never future rows. Both simulators start flat at the
    first holdout bar and trade from the second holdout bar onward.
    """
    costs = costs or CostConfig()
    policy = policy or RiskPolicy()
    vcfg = vconfig or ValidationConfig()
    n_bars = len(frame)
    split_idx = choose_split(n_bars, vcfg)
    train = frame.iloc[:split_idx].reset_index(drop=True)
    holdout = frame.iloc[split_idx:].reset_index(drop=True)
    if holdout.empty or train.empty:
        raise ValueError("Train and holdout must both be non-empty")
    train_hash = frame_fingerprint(train)

    ml_model = None
    ml_model_id: str | None = None
    ml_error: str | None = None
    if is_ml_template(spec.template):
        # Fit once on the training window only, then freeze the model for the holdout.
        try:
            holdout_signal, ml_model = holdout_signals(train, holdout, spec)
        except ValueError as exc:
            ml_error = str(exc)
            holdout_signal = pd.Series(0.0, index=holdout.index, name="target", dtype=float)
    else:
        holdout_signal = generate_signals(holdout, spec)
    holdout_bars_positions = len(holdout)
    # Use only the holdout rows for a fresh flat-start simulation. No positions carry over.
    vec = run_backtest(
        holdout,
        holdout_signal,
        symbol=symbol,
        exchange=exchange,
        timeframe=timeframe,
        costs=costs,
        policy=policy,
        rebalance_tolerance=rebalance_tolerance,
        strategy_id=spec.strategy_id,
        dataset_hash=frame_fingerprint(holdout),
    )
    ind = simulate_independent(
        holdout,
        holdout_signal,
        symbol=symbol,
        timeframe=timeframe,
        costs=costs,
        policy=policy,
        initial_equity=1.0,
        rebalance_tolerance=rebalance_tolerance,
    )

    tol = float(vcfg.engine_rel_tol)
    comparisons = {
        "final_equity_rel_diff": _relative_diff(ind.final_equity, vec.metrics["final_equity"]),
        "total_return_abs_diff": abs(ind.total_return - vec.metrics["total_return"]),
        "max_drawdown_abs_diff": abs(ind.max_drawdown - vec.metrics["max_drawdown"]),
        "trades_closed_equal": int(ind.trades_closed) == int(vec.metrics["trades_closed"]),
        "fees_paid_rel_diff": _relative_diff(ind.fees_paid, vec.metrics["fees_paid"]),
    }
    independent_match = bool(
        comparisons["final_equity_rel_diff"] <= tol
        and comparisons["total_return_abs_diff"] <= tol
        and comparisons["max_drawdown_abs_diff"] <= tol
        and comparisons["trades_closed_equal"]
        and comparisons["fees_paid_rel_diff"] <= tol
    )
    comparisons["tolerance"] = tol
    comparisons["matched"] = independent_match

    gates = evaluate_gates(
        metrics=vec.metrics,
        benchmark_return=vec.metrics["benchmark_return"],
        independent_match=independent_match,
        bars=holdout_bars_positions,
        config=vcfg,
    )
    passed = gates_passed(gates)

    family = strategy_family(spec.template)
    selection_payload = dict(selection or {"mode": "direct", "selected_strategy_id": spec.strategy_id})
    selection_payload.setdefault("selected_strategy_id", spec.strategy_id)
    selection_payload.setdefault("n_candidates", int(n_candidates))
    selection_payload.setdefault("strategy_description", spec.name)
    selection_payload.setdefault("family", family)
    selection_payload.setdefault("template", spec.template)

    if ml_model is not None:
        ml_model_id = save_ml_model(
            db,
            model=ml_model,
            spec=spec,
            symbol=symbol,
            exchange=exchange,
            timeframe=timeframe,
            split_ts=int(holdout["ts"].iloc[0]),
            dataset_hash=train_hash,
        )
    experiment_id = record_backtest(
        db,
        vec,
        experiment_kind="validation_holdout",
        strategy_id=spec.strategy_id,
        config={
            "phase": "holdout_validation",
            "family": family,
            "template": spec.template,
            "signal_mode": "train_fitted_frozen" if ml_model is not None else ("ml_unavailable" if is_ml_template(spec.template) else "rule_causal"),
            "ml_model_id": ml_model_id,
            "ml_error": ml_error,
            "split_index": split_idx,
            "train_bars": len(train),
            "holdout_bars": holdout_bars_positions,
            "n_candidates": int(n_candidates),
            "validation_config": vcfg.__dict__,
            "selection": selection_payload,
            "independent_engine": "validation.independent_engine.v1",
        },
        dataset_hash=frame_fingerprint(holdout),
        notes=notes or f"Holdout validation for {spec.strategy_id} on {symbol}",
    )

    validation_id = new_id("val")
    metrics_payload = {
        "holdout": vec.metrics,
        "independent_engine": {
            "final_equity": ind.final_equity,
            "total_return": ind.total_return,
            "trades_closed": ind.trades_closed,
            "fees_paid": ind.fees_paid,
            "max_drawdown": ind.max_drawdown,
            "exposure": ind.exposure,
            "bars": ind.bars,
        },
        "engine_comparison": comparisons,
        "validation_config": vcfg.__dict__,
        "costs": costs.__dict__,
        "risk_policy": policy.to_dict(),
        "ml_model_id": ml_model_id,
        "ml": model_summary(ml_model) if ml_model is not None else None,
        "ml_error": ml_error,
        "tested_at": utc_now_ms(),
    }
    db.insert_rows(
        "validations",
        VALIDATION_COLUMNS,
        [
            {
                "validation_id": validation_id,
                "experiment_id": experiment_id,
                "strategy_id": spec.strategy_id,
                "symbol": symbol,
                "exchange": exchange,
                "timeframe": timeframe,
                "split_ts": int(holdout["ts"].iloc[0]),
                "train_start_ts": int(train["ts"].iloc[0]),
                "train_end_ts": int(train["ts"].iloc[-1]),
                "holdout_start_ts": int(holdout["ts"].iloc[0]),
                "holdout_end_ts": int(holdout["ts"].iloc[-1]),
                "n_candidates": int(n_candidates),
                "passed": bool(passed),
                "gates_json": json_dumps(gates),
                "metrics_json": json_dumps(metrics_payload),
                "selection_json": json_dumps(selection_payload),
                "created_at": utc_now_ms(),
            }
        ],
    )
    # A failed revalidation revokes that scope's earlier pass. The registry stays
    # 'validated' while another symbol scope still has a passing latest validation.
    _refresh_strategy_status(db, spec.strategy_id)
    return {
        "validation_id": validation_id,
        "experiment_id": experiment_id,
        "strategy_id": spec.strategy_id,
        "template": spec.template,
        "family": family,
        "ml_model_id": ml_model_id,
        "ml_error": ml_error,
        "symbol": symbol,
        "passed": bool(passed),
        "gates": gates,
        "metrics": vec.metrics,
        "independent_engine": metrics_payload["independent_engine"],
        "engine_comparison": comparisons,
        "selection": selection_payload,
        "split_ts": int(holdout["ts"].iloc[0]),
        "train_start_ts": int(train["ts"].iloc[0]),
        "holdout_start_ts": int(holdout["ts"].iloc[0]),
        "holdout_end_ts": int(holdout["ts"].iloc[-1]),
        "n_candidates": int(n_candidates),
    }


def validate_from_db(
    settings,
    db: Database,
    *,
    strategy_id: str,
    symbol: str,
    costs: CostConfig | None = None,
    policy: RiskPolicy | None = None,
) -> dict[str, Any]:
    """Run holdout validation for one registered strategy and symbol using stored data."""
    spec = get_spec(db, strategy_id)
    frame = load_feature_frame(db, settings, symbol=symbol)
    if frame.empty:
        raise ValueError(f"No stored candles for {symbol}; run `desk data fetch` first")
    return validate_strategy(
        db,
        frame=frame,
        spec=spec,
        symbol=symbol,
        exchange=settings.exchange,
        timeframe=settings.timeframe,
        costs=costs or settings.costs,
        policy=policy or RiskPolicy(),
        vconfig=settings.validation,
        n_candidates=1,
        selection={"mode": "direct", "selected_strategy_id": strategy_id},
        notes=f"Direct holdout validation for {strategy_id} on {symbol}",
    )


def finite_number(value: Any, default: float = -1e18) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default
