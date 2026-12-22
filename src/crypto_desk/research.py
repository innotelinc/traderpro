"""Research orchestration: generate candidates, select on train, validate on holdout."""

from __future__ import annotations

import math
from typing import Any, Callable

from .backtest.engine import run_backtest
from .backtest.store import record_backtest
from .config import CostConfig, Settings
from .datasets import frame_fingerprint, load_feature_frame
from .db import EXPERIMENT_COLUMNS, Database
from .risk.policy import RiskPolicy
from .strategies.generator import CODE_VERSION, generate_and_register
from .strategies.ml import train_signals
from .strategies.registry import get_spec
from .strategies.specs import StrategySpec, is_ml_template, strategy_family
from .strategies.templates import generate_signals
from .utils import json_dumps, new_id, utc_now_ms
from .validation.validator import choose_split, finite_number, validate_strategy


def rank_train_candidates(
    train_metrics: list[dict[str, Any]], min_trades: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Rank candidates using TRAINING metrics only.

    Sort key: Sharpe (desc), total return (desc), trades (desc), strategy_id (asc).
    Eligibility: closed trades >= min_trades and finite Sharpe/total return.
    """
    ranked = sorted(
        train_metrics,
        key=lambda r: (
            -finite_number(r.get("sharpe")),
            -finite_number(r.get("total_return")),
            -int(r.get("trades_closed") or 0),
            str(r.get("strategy_id")),
        ),
    )
    eligible = [
        r
        for r in ranked
        if int(r.get("trades_closed") or 0) >= int(min_trades)
        and math.isfinite(finite_number(r.get("sharpe"), float("nan")))
        and math.isfinite(finite_number(r.get("total_return"), float("nan")))
    ]
    return ranked, eligible


def run_research(
    settings: Settings,
    db: Database,
    *,
    symbols: tuple[str, ...] | list[str] | None = None,
    templates: list[str] | tuple[str, ...] | None = None,
    seed: int = 42,
    max_candidates: int | None = None,
    costs: CostConfig | None = None,
    policy: RiskPolicy | None = None,
    include_ml: bool = False,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run the full research cycle and record every training and validation experiment.

    Rule templates are always the baseline. With `include_ml=True`, ML candidates are
    screened on the training window and the best eligible rule and ML candidates are
    each validated on the same untouched holdout with the same gates.
    """
    symbols = tuple(symbols or settings.symbols)
    costs = costs or settings.costs
    policy = policy or RiskPolicy()
    log = progress or (lambda _msg: None)

    gen = generate_and_register(
        settings, db, templates=templates, seed=seed, max_candidates=max_candidates,
        include_ml=include_ml,
    )
    specs = [get_spec(db, sid) for sid in gen["strategy_ids"]]
    spec_by_id: dict[str, StrategySpec] = {s.strategy_id: s for s in specs}
    ml_enabled = any(is_ml_template(s.template) for s in specs)
    log(
        f"generated {len(specs)} candidates "
        f"(rules={sum(1 for s in specs if strategy_family(s.template) == 'rule')}, "
        f"ml={sum(1 for s in specs if strategy_family(s.template) == 'ml')}; experiment {gen['experiment_id']})"
    )

    outcome: dict[str, Any] = {
        "generation": gen,
        "symbols": {},
        "validations": [],
        "errors": [],
        "costs": costs.__dict__,
        "risk_policy": policy.to_dict(),
        "seed": int(seed),
        "include_ml": bool(ml_enabled),
    }

    for symbol in symbols:
        try:
            frame = load_feature_frame(db, settings, symbol=symbol)
            if frame.empty:
                raise ValueError(f"No stored closed candles for {symbol}")
            split_idx = choose_split(len(frame), settings.validation)
        except Exception as exc:  # noqa: BLE001 - keep going with other symbols
            err = f"{type(exc).__name__}: {exc}"
            outcome["symbols"][symbol] = {"status": "skipped", "error": err, "n_candidates": len(specs)}
            outcome["errors"].append({"symbol": symbol, "error": err})
            log(f"{symbol}: skipped ({err})")
            continue

        train = frame.iloc[:split_idx].reset_index(drop=True)
        train_hash = frame_fingerprint(train)
        log(f"{symbol}: training screen on {len(train)} bars with {len(specs)} candidates")
        train_metrics: list[dict[str, Any]] = []
        for spec in specs:
            family = strategy_family(spec.template)
            signal = train_signals(train, spec)
            res = run_backtest(
                train,
                signal,
                symbol=symbol,
                exchange=settings.exchange,
                timeframe=settings.timeframe,
                costs=costs,
                policy=policy,
                strategy_id=spec.strategy_id,
                dataset_hash=train_hash,
            )
            exp_id = record_backtest(
                db,
                res,
                experiment_kind="train_selection",
                strategy_id=spec.strategy_id,
                config={
                    "phase": "train_selection",
                    "family": family,
                    "signal_mode": "walk_forward_train_only" if family == "ml" else "rule_causal",
                    "split_index": split_idx,
                    "generation_experiment_id": gen["experiment_id"],
                    "seed": int(seed),
                    "candidate_universe": len(specs),
                },
                dataset_hash=train_hash,
                notes=(
                    f"Training-only {'walk-forward ML ' if family == 'ml' else ''}candidate screen for {symbol}; "
                    "never used for holdout scoring"
                ),
            )
            train_metrics.append(
                {
                    "strategy_id": spec.strategy_id,
                    "template": spec.template,
                    "family": family,
                    "experiment_id": exp_id,
                    "sharpe": res.metrics["sharpe"],
                    "total_return": res.metrics["total_return"],
                    "max_drawdown": res.metrics["max_drawdown"],
                    "trades_closed": res.metrics["trades_closed"],
                    "exposure": res.metrics["exposure"],
                    "benchmark_return": res.metrics["benchmark_return"],
                }
            )

        ranked, eligible = rank_train_candidates(train_metrics, settings.validation.min_train_trades)
        if not ml_enabled:
            if not eligible:
                outcome["symbols"][symbol] = {
                    "status": "no_eligible_candidate",
                    "n_candidates": len(specs),
                    "n_eligible": 0,
                    "split_index": split_idx,
                    "train_top": ranked[:5],
                }
                log(f"{symbol}: no candidate met min_train_trades={settings.validation.min_train_trades}")
                continue

            best = eligible[0]
            spec = spec_by_id[best["strategy_id"]]
            selection = {
                "mode": "train_select",
                "criterion": (
                    "highest annualized Sharpe on the training window after the min_train_trades gate; "
                    "ties broken by total return, closed trades, then strategy_id"
                ),
                "n_candidates": len(specs),
                "n_eligible": len(eligible),
                "selected_strategy_id": spec.strategy_id,
                "split_index": split_idx,
                "train_start_ts": int(train["ts"].iloc[0]),
                "train_end_ts": int(train["ts"].iloc[-1]),
                "top_candidates": ranked[:5],
            }
            validation = validate_strategy(
                db,
                frame=frame,
                spec=spec,
                symbol=symbol,
                exchange=settings.exchange,
                timeframe=settings.timeframe,
                costs=costs,
                policy=policy,
                vconfig=settings.validation,
                n_candidates=len(specs),
                selection=selection,
                notes=f"Holdout validation of train-selected candidate {spec.strategy_id} on {symbol}",
            )
            outcome["validations"].append(validation)
            outcome["symbols"][symbol] = {
                "status": "validated" if validation["passed"] else "not_validated",
                "n_candidates": len(specs),
                "n_eligible": len(eligible),
                "split_index": split_idx,
                "selected_strategy_id": spec.strategy_id,
                "train_top": ranked[:5],
                "selection": selection,
                "validation": validation,
            }
            failed_gates = [g["name"] for g in validation["gates"] if not g["passed"]]
            log(
                f"{symbol}: selected {spec.strategy_id}; holdout "
                f"{'PASSED' if validation['passed'] else 'FAILED (' + ', '.join(failed_gates) + ')'}"
            )
            continue

        # Two-family comparison: validate the best eligible rule candidate and the best
        # eligible ML candidate separately on the same untouched holdout.
        family_outcomes: dict[str, dict[str, Any]] = {}
        selected_any: dict[str, Any] | None = None
        for family in ("rule", "ml"):
            family_metrics = [m for m in train_metrics if m["family"] == family]
            if not family_metrics:
                continue
            ranked_f, eligible_f = rank_train_candidates(family_metrics, settings.validation.min_train_trades)
            fam_info: dict[str, Any] = {
                "n_candidates": len(family_metrics),
                "n_eligible": len(eligible_f),
                "train_top": ranked_f[:5],
                "status": "no_eligible_candidate",
                "selected_strategy_id": None,
                "validation_id": None,
                "passed": None,
            }
            if not eligible_f:
                log(
                    f"{symbol}: [{family}] no candidate met "
                    f"min_train_trades={settings.validation.min_train_trades}"
                )
                family_outcomes[family] = fam_info
                continue
            best = eligible_f[0]
            spec = spec_by_id[best["strategy_id"]]
            selection = {
                "mode": "train_select_family",
                "family": family,
                "criterion": (
                    "highest annualized Sharpe on the training window among the same strategy family "
                    "after the min_train_trades gate; ties broken by total return, closed trades, then strategy_id"
                ),
                "n_candidates": len(family_metrics),
                "n_eligible": len(eligible_f),
                "selected_strategy_id": spec.strategy_id,
                "split_index": split_idx,
                "train_start_ts": int(train["ts"].iloc[0]),
                "train_end_ts": int(train["ts"].iloc[-1]),
                "top_candidates": ranked_f[:5],
            }
            validation = validate_strategy(
                db,
                frame=frame,
                spec=spec,
                symbol=symbol,
                exchange=settings.exchange,
                timeframe=settings.timeframe,
                costs=costs,
                policy=policy,
                vconfig=settings.validation,
                n_candidates=len(family_metrics),
                selection=selection,
                notes=(
                    f"Holdout validation of train-selected {family} candidate {spec.strategy_id} on {symbol}; "
                    "ML candidates train causally on the training window only"
                ),
            )
            outcome["validations"].append(validation)
            fam_info.update(
                {
                    "status": "validated" if validation["passed"] else "not_validated",
                    "selected_strategy_id": spec.strategy_id,
                    "validation_id": validation["validation_id"],
                    "passed": bool(validation["passed"]),
                }
            )
            family_outcomes[family] = fam_info
            if selected_any is None:
                selected_any = {
                    "family": family,
                    "validation": validation,
                    "selection": selection,
                    **fam_info,
                }
            failed_gates = [g["name"] for g in validation["gates"] if not g["passed"]]
            log(
                f"{symbol}: [{family}] selected {spec.strategy_id}; holdout "
                f"{'PASSED' if validation['passed'] else 'FAILED (' + ', '.join(failed_gates) + ')'}"
            )
        if selected_any is None:
            outcome["symbols"][symbol] = {
                "status": "no_eligible_candidate",
                "n_candidates": len(specs),
                "n_eligible": 0,
                "split_index": split_idx,
                "train_top": ranked[:5],
                "families": family_outcomes,
            }
            continue
        outcome["symbols"][symbol] = {
            "status": (
                "validated" if any(f.get("passed") for f in family_outcomes.values()) else "not_validated"
            ),
            "n_candidates": len(specs),
            "n_eligible": sum(int(f.get("n_eligible") or 0) for f in family_outcomes.values()),
            "split_index": split_idx,
            "selected_strategy_id": selected_any["selected_strategy_id"],
            "train_top": ranked[:5],
            "selection": selected_any["selection"],
            "validation": selected_any["validation"],
            "families": family_outcomes,
        }
    compact = {
        "generation_experiment_id": gen["experiment_id"],
        "n_candidates": len(specs),
        "seed": int(seed),
        "symbols": {
            sym: {
                "status": info.get("status"),
                "selected_strategy_id": info.get("selected_strategy_id"),
                "n_eligible": info.get("n_eligible"),
                "validation_id": (info.get("validation") or {}).get("validation_id"),
                "passed": (info.get("validation") or {}).get("passed"),
                "families": {
                    fam: {
                        "status": fi.get("status"),
                        "selected_strategy_id": fi.get("selected_strategy_id"),
                        "n_eligible": fi.get("n_eligible"),
                        "validation_id": fi.get("validation_id"),
                        "passed": fi.get("passed"),
                    }
                    for fam, fi in (info.get("families") or {}).items()
                } or None,
                "error": info.get("error"),
            }
            for sym, info in outcome["symbols"].items()
        },
        "errors": outcome["errors"],
        "costs": costs.__dict__,
        "risk_policy": policy.to_dict(),
    }
    research_exp = new_id("exp")
    passed_n = sum(1 for v in outcome["validations"] if v["passed"])
    db.insert_rows(
        "experiments",
        EXPERIMENT_COLUMNS,
        [
            {
                "experiment_id": research_exp,
                "kind": "research_run",
                "strategy_id": None,
                "symbol": None,
                "created_at": utc_now_ms(),
                "data_start": None,
                "data_end": None,
                "dataset_hash": None,
                "config_json": json_dumps(compact),
                "code_version": CODE_VERSION,
                "status": "completed",
                "notes": f"Research run: {len(specs)} candidates, {len(outcome['validations'])} validations, {passed_n} passed",
            }
        ],
    )
    outcome["research_experiment_id"] = research_exp
    outcome["summary"] = {
        "n_candidates": len(specs),
        "n_validations": len(outcome["validations"]),
        "n_passed": passed_n,
        "symbols_tested": len(outcome["symbols"]),
        "symbols_skipped": len(outcome["errors"]),
        "include_ml": bool(ml_enabled),
    }
    return outcome
