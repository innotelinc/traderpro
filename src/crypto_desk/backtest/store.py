"""Append-only experiment storage for backtests, equity curves, and trades."""

from __future__ import annotations

from typing import Any

import pandas as pd

from ..db import EXPERIMENT_COLUMNS, Database
from ..utils import json_dumps, new_id, utc_now_ms
from .engine import BacktestResult

RESULT_COLUMNS = [
    "experiment_id",
    "strategy_id",
    "symbol",
    "exchange",
    "timeframe",
    "start_ts",
    "end_ts",
    "bars",
    "initial_equity",
    "final_equity",
    "total_return",
    "cagr",
    "sharpe",
    "sortino",
    "max_drawdown",
    "calmar",
    "volatility",
    "hit_rate",
    "profit_factor",
    "trades_closed",
    "turnover",
    "exposure",
    "fees_paid",
    "slippage_paid",
    "benchmark_return",
    "extra_json",
]
CURVE_COLUMNS = [
    "experiment_id",
    "ts",
    "equity",
    "cash",
    "position_qty",
    "close",
    "exposure",
    "target_weight",
    "benchmark",
]
TRADE_COLUMNS = [
    "experiment_id",
    "trade_seq",
    "symbol",
    "entry_ts",
    "exit_ts",
    "entry_price",
    "exit_price",
    "quantity",
    "fees",
    "pnl",
    "return_pct",
    "bars_held",
    "exit_reason",
    "status",
]


def record_backtest(
    db: Database,
    result: BacktestResult,
    *,
    experiment_kind: str,
    strategy_id: str | None = None,
    config: dict[str, Any] | None = None,
    dataset_hash: str | None = None,
    notes: str | None = None,
    created_at: int | None = None,
) -> str:
    """Store one complete experiment: metadata, summary metrics, curve, and trades."""
    created = int(created_at if created_at is not None else utc_now_ms())
    experiment_id = new_id("exp")
    curve = result.equity_curve
    start_ts = int(curve["ts"].iloc[0]) if not curve.empty else None
    end_ts = int(curve["ts"].iloc[-1]) if not curve.empty else None
    full_config = dict(config or {})
    full_config.setdefault("engine", result.config)
    strategy_id = strategy_id or result.strategy_id
    m = result.metrics
    extra = dict(m.get("extra") or {})
    extra["timeframe"] = result.timeframe
    extra["exchange"] = result.exchange
    trade_rows = []
    for seq, trade in enumerate(result.trades, start=1):
        trade_rows.append(
            {
                "experiment_id": experiment_id,
                "trade_seq": seq,
                "symbol": result.symbol,
                "entry_ts": trade.get("entry_ts"),
                "exit_ts": trade.get("exit_ts"),
                "entry_price": trade.get("entry_price"),
                "exit_price": trade.get("exit_price"),
                "quantity": trade.get("quantity"),
                "fees": trade.get("fees"),
                "pnl": trade.get("pnl"),
                "return_pct": trade.get("return_pct"),
                "bars_held": trade.get("bars_held"),
                "exit_reason": trade.get("exit_reason"),
                "status": trade.get("status"),
            }
        )
    curve_rows: list[dict[str, Any]] = []
    if not curve.empty:
        frame = curve.copy()
        frame.insert(0, "experiment_id", experiment_id)
        curve_rows = frame[CURVE_COLUMNS].to_dict(orient="records")
    # One transaction: experiment metadata, metrics, equity curve, and trade ledger.
    with db.session():
        db.insert_rows(
            "experiments",
            EXPERIMENT_COLUMNS,
            [
                {
                    "experiment_id": experiment_id,
                    "kind": experiment_kind,
                    "strategy_id": strategy_id,
                    "symbol": result.symbol,
                    "created_at": created,
                    "data_start": start_ts,
                    "data_end": end_ts,
                    "dataset_hash": dataset_hash or result.dataset_hash,
                    "config_json": json_dumps(full_config),
                    "code_version": "0.1.0",
                    "status": "completed",
                    "notes": notes,
                }
            ],
        )
        db.insert_rows(
            "backtest_results",
            RESULT_COLUMNS,
            [
                {
                    "experiment_id": experiment_id,
                    "strategy_id": strategy_id,
                    "symbol": result.symbol,
                    "exchange": result.exchange,
                    "timeframe": result.timeframe,
                    "start_ts": start_ts,
                    "end_ts": end_ts,
                    "bars": int(m["bars"]),
                    "initial_equity": float(m["initial_equity"]),
                    "final_equity": float(m["final_equity"]),
                    "total_return": float(m["total_return"]),
                    "cagr": float(m["cagr"]),
                    "sharpe": float(m["sharpe"]),
                    "sortino": float(m["sortino"]),
                    "max_drawdown": float(m["max_drawdown"]),
                    "calmar": float(m["calmar"]),
                    "volatility": float(m["volatility"]),
                    "hit_rate": float(m["hit_rate"]),
                    "profit_factor": m["profit_factor"],
                    "trades_closed": int(m["trades_closed"]),
                    "turnover": float(m["turnover"]),
                    "exposure": float(m["exposure"]),
                    "fees_paid": float(m["fees_paid"]),
                    "slippage_paid": float(m["slippage_paid"]),
                    "benchmark_return": float(m["benchmark_return"]),
                    "extra_json": json_dumps(extra),
                }
            ],
        )
        if curve_rows:
            db.insert_rows("equity_curves", CURVE_COLUMNS, curve_rows)
        if trade_rows:
            db.insert_rows("trades", TRADE_COLUMNS, trade_rows)
    return experiment_id


def latest_backtest_for_experiment(db: Database, experiment_id: str) -> dict[str, Any]:
    frame = db.query(
        """
        SELECT e.*, b.* EXCLUDE (experiment_id, strategy_id, symbol, exchange, timeframe)
        FROM experiments e JOIN backtest_results b USING (experiment_id)
        WHERE e.experiment_id = ?
        """,
        [experiment_id],
    )
    if frame.empty:
        raise KeyError(f"No backtest result for experiment {experiment_id}")
    return frame.iloc[0].to_dict()


def load_equity_curve(db: Database, experiment_id: str) -> pd.DataFrame:
    return db.query("SELECT * FROM equity_curves WHERE experiment_id = ? ORDER BY ts", [experiment_id])


def load_trades(db: Database, experiment_id: str) -> pd.DataFrame:
    return db.query("SELECT * FROM trades WHERE experiment_id = ? ORDER BY trade_seq", [experiment_id])
