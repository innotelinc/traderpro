"""Read and update strategy registry rows."""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..db import Database
from .specs import StrategySpec, spec_from_row


def get_strategy(db: Database, strategy_id: str) -> dict[str, Any]:
    frame = db.query("SELECT * FROM strategies WHERE strategy_id = ?", [strategy_id])
    if frame.empty:
        raise KeyError(f"Unknown strategy_id: {strategy_id}")
    return frame.iloc[0].to_dict()


def get_spec(db: Database, strategy_id: str) -> StrategySpec:
    return spec_from_row(get_strategy(db, strategy_id))


def list_strategies(db: Database, *, status: str | None = None) -> pd.DataFrame:
    if status:
        return db.query("SELECT * FROM strategies WHERE status = ? ORDER BY created_at, strategy_id", [status])
    return db.query("SELECT * FROM strategies ORDER BY created_at, strategy_id")


def load_specs(db: Database, *, status: str | None = None) -> list[StrategySpec]:
    frame = list_strategies(db, status=status)
    return [spec_from_row(row) for _, row in frame.iterrows()]


def set_strategy_status(db: Database, strategy_id: str, status: str) -> None:
    db.execute("UPDATE strategies SET status = ? WHERE strategy_id = ?", [status, strategy_id])
