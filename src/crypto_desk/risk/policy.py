"""Risk policy and immutable request/decision/state records."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class RiskPolicy:
    """Separate risk limits. All weights are fractions of current equity."""

    max_symbol_weight: float = 0.25
    max_gross_exposure: float = 0.75
    min_cash_weight: float = 0.20
    target_annual_vol: float = 0.20
    max_drawdown: float = 0.15
    max_daily_loss: float = 0.03
    max_order_notional_pct: float = 0.25
    max_quote_age_seconds: float = 120.0
    max_bar_age_seconds: float = 5400.0
    vol_floor: float = 0.05
    vol_fallback: float = 0.80

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def effective_max_gross(self) -> float:
        return max(0.0, min(self.max_gross_exposure, 1.0 - self.min_cash_weight))


@dataclass(frozen=True)
class RiskState:
    peak_equity: float
    day_key: str = ""
    day_start_equity: float = 0.0
    halted: bool = False
    halt_reason: str | None = None


@dataclass(frozen=True)
class RiskRequest:
    ts_ms: int
    equity: float
    current_weights: dict[str, float] = field(default_factory=dict)
    desired_weights: dict[str, float] = field(default_factory=dict)
    volatilities: dict[str, float] = field(default_factory=dict)
    quote_age_seconds: float = 0.0
    bar_age_seconds: float = 0.0
    day_key: str | None = None


@dataclass(frozen=True)
class RiskDecision:
    ts_ms: int
    approved: bool
    halted: bool
    new_entries_allowed: bool
    reasons: tuple[str, ...]
    checks: tuple[dict[str, Any], ...]
    desired_weights: dict[str, float]
    approved_weights: dict[str, float]
    state: RiskState
    policy: RiskPolicy

    def checks_json(self) -> str:
        from ..utils import json_dumps

        return json_dumps(list(self.checks))

    def reasons_json(self) -> str:
        from ..utils import json_dumps

        return json_dumps(list(self.reasons))
