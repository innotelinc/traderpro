"""Declarative strategy specification with deterministic IDs."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping

from ..utils import json_dumps, stable_hash

ML_TEMPLATE = "ml_logistic"


def is_ml_template(template: str) -> bool:
    return str(template) == ML_TEMPLATE


def strategy_family(template: str) -> str:
    """Return 'ml' for machine-learning templates, 'research' for lab promotions, else 'rule'."""
    if str(template) == "research_lab":
        return "research"
    return "ml" if is_ml_template(template) else "rule"


@dataclass(frozen=True)
class StrategySpec:
    template: str
    params: dict[str, Any]

    def __post_init__(self) -> None:
        # Canonical key order makes IDs stable regardless of dictionary construction order.
        ordered = {str(k): self.params[k] for k in sorted(self.params)}
        object.__setattr__(self, "params", ordered)

    @property
    def canonical(self) -> dict[str, Any]:
        return {"template": self.template, "params": self.params}

    @property
    def strategy_id(self) -> str:
        return f"{self.template}_{stable_hash(self.canonical, 10)}"

    @property
    def spec_hash(self) -> str:
        return stable_hash(self.canonical, 16)

    @property
    def name(self) -> str:
        parts = ", ".join(f"{k}={v}" for k, v in self.params.items())
        return f"{self.template}({parts})"

    def to_json(self) -> str:
        return json_dumps(self.params)


def spec_from_row(row: Mapping[str, Any] | Any) -> StrategySpec:
    if hasattr(row, "to_dict"):
        row = row.to_dict()
    params_raw = row["params_json"] if "params_json" in row else row.get("params")
    params = json.loads(params_raw) if isinstance(params_raw, str) else dict(params_raw or {})
    return StrategySpec(template=str(row["template"]), params=params)


def spec_from_dict(data: Mapping[str, Any]) -> StrategySpec:
    return StrategySpec(template=str(data["template"]), params=dict(data.get("params") or {}))
