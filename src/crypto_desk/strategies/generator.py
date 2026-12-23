"""Automated, deterministic strategy candidate generation."""

from __future__ import annotations

import itertools
import random
from typing import Any

from ..config import Settings
from ..db import EXPERIMENT_COLUMNS, STRATEGY_COLUMNS, Database
from ..utils import json_dumps, new_id, utc_now_ms
from .ml import ML_TEMPLATE_FIXED, ML_TEMPLATE_GRIDS
from .specs import ML_TEMPLATE, StrategySpec, is_ml_template
from .templates import TEMPLATE_FIXED, TEMPLATE_GRIDS, describe_template

CODE_VERSION = "0.2.0"


def all_template_grids() -> dict[str, Any]:
    return {**TEMPLATE_GRIDS, **ML_TEMPLATE_GRIDS}


def build_candidates(
    *,
    templates: list[str] | tuple[str, ...] | None = None,
    seed: int = 42,
    max_candidates: int | None = None,
    include_ml: bool = False,
) -> list[StrategySpec]:
    """Build a bounded grid of strategy specs, shuffle with a seed, optionally truncate.

    Rule templates are the default baseline. ML candidates are opt-in via `include_ml=True`
    or by naming the ML template explicitly in `templates`.
    """
    grids = all_template_grids()
    fixed = {**TEMPLATE_FIXED, **ML_TEMPLATE_FIXED}
    if templates:
        names = list(templates)
        if include_ml and ML_TEMPLATE not in names:
            names.append(ML_TEMPLATE)
    else:
        names = list(TEMPLATE_GRIDS) + ([ML_TEMPLATE] if include_ml else [])
    unknown = [name for name in names if name not in grids]
    if unknown:
        raise ValueError(f"Unknown templates: {unknown}")
    specs: list[StrategySpec] = []
    seen: set[str] = set()
    for name in names:
        grid = grids[name]
        keys = list(grid)
        for combo in itertools.product(*(grid[k] for k in keys)):
            params: dict[str, Any] = dict(fixed[name])
            params.update(dict(zip(keys, combo)))
            if name == "ma_cross" and int(params["fast"]) >= int(params["slow"]):
                continue
            spec = StrategySpec(template=name, params=params)
            if spec.strategy_id in seen:
                continue
            seen.add(spec.strategy_id)
            specs.append(spec)
    rng = random.Random(int(seed))
    rng.shuffle(specs)
    if max_candidates is not None:
        if int(max_candidates) < 0:
            raise ValueError("max_candidates must be >= 0")
        specs = specs[: int(max_candidates)]
    return specs


def strategy_row(spec: StrategySpec, *, generation_run_id: str, created_at: int) -> dict[str, Any]:
    return {
        "strategy_id": spec.strategy_id,
        "name": spec.name,
        "template": spec.template,
        "params_json": spec.to_json(),
        "spec_hash": spec.spec_hash,
        "source": "ml" if is_ml_template(spec.template) else "generated",
        "status": "candidate",
        "generation_run_id": generation_run_id,
        "created_at": created_at,
        "description": describe_template(spec),
    }


def generate_and_register(
    settings: Settings,
    db: Database,
    *,
    templates: list[str] | tuple[str, ...] | None = None,
    seed: int = 42,
    max_candidates: int | None = None,
    include_ml: bool = False,
) -> dict[str, Any]:
    """Generate candidates and record the generation experiment plus registry rows.

    Existing registry rows keep their status, so a re-run never erases validation results.
    """
    specs = build_candidates(
        templates=templates, seed=seed, max_candidates=max_candidates, include_ml=include_ml
    )
    created = utc_now_ms()
    experiment_id = new_id("exp")
    selected_names = (
        (list(templates) + ([ML_TEMPLATE] if include_ml and ML_TEMPLATE not in templates else []))
        if templates else (list(TEMPLATE_GRIDS) + ([ML_TEMPLATE] if include_ml else []))
    )
    config = {
        "templates": selected_names,
        "include_ml": bool(include_ml or (templates is not None and ML_TEMPLATE in templates)),
        "seed": int(seed),
        "max_candidates": max_candidates,
        "generated": len(specs),
        "costs": settings.costs.__dict__,
        "validation": settings.validation.__dict__,
    }
    db.insert_rows(
        "experiments",
        EXPERIMENT_COLUMNS,
        [
            {
                "experiment_id": experiment_id,
                "kind": "generation",
                "strategy_id": None,
                "symbol": None,
                "created_at": created,
                "data_start": None,
                "data_end": None,
                "dataset_hash": None,
                "config_json": json_dumps(config),
                "code_version": CODE_VERSION,
                "status": "completed",
                "notes": f"Generated {len(specs)} strategy candidates",
            }
        ],
    )
    existing_ids = set()
    if "SELECT 1 FROM strategies LIMIT 0" in "dummy":
        pass
    rows = [strategy_row(spec, generation_run_id=experiment_id, created_at=created) for spec in specs]
    for row in rows:
        existing_ids.add(row["strategy_id"])
        prior = db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [row["strategy_id"]])
        if prior is not None:
            row["status"] = prior
    db.insert_rows(
        "strategies", STRATEGY_COLUMNS, rows, replace_on_conflict=("strategy_id",)
    )
    return {
        "experiment_id": experiment_id,
        "n_candidates": len(specs),
        "strategy_ids": [spec.strategy_id for spec in specs],
        "templates": {name: sum(1 for s in specs if s.template == name) for name in selected_names},
    }
