"""DuckDB storage layer. All tables are created here; experiments are append-only."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator

import duckdb
import numpy as np
import pandas as pd

from .utils import json_dumps, new_id, utc_now_ms

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id VARCHAR PRIMARY KEY,
    component VARCHAR NOT NULL,
    source VARCHAR,
    symbol VARCHAR,
    timeframe VARCHAR,
    started_at BIGINT,
    finished_at BIGINT,
    status VARCHAR,
    rows INTEGER,
    details_json VARCHAR,
    error VARCHAR
);

CREATE TABLE IF NOT EXISTS data_quality (
    check_id VARCHAR PRIMARY KEY,
    run_id VARCHAR,
    dataset VARCHAR,
    exchange VARCHAR,
    symbol VARCHAR,
    timeframe VARCHAR,
    ts BIGINT,
    check_name VARCHAR,
    status VARCHAR,
    value DOUBLE,
    details_json VARCHAR
);

CREATE TABLE IF NOT EXISTS candles (
    exchange VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    timeframe VARCHAR NOT NULL,
    ts BIGINT NOT NULL,
    open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    volume DOUBLE, quote_volume DOUBLE, trades BIGINT,
    fetched_at BIGINT,
    PRIMARY KEY (exchange, symbol, timeframe, ts)
);

CREATE TABLE IF NOT EXISTS tickers (
    exchange VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    ts BIGINT NOT NULL,
    bid DOUBLE, ask DOUBLE, last DOUBLE,
    base_volume DOUBLE, quote_volume DOUBLE,
    fetched_at BIGINT,
    PRIMARY KEY (exchange, symbol, ts)
);

CREATE TABLE IF NOT EXISTS funding_rates (
    exchange VARCHAR NOT NULL,
    symbol VARCHAR NOT NULL,
    ts BIGINT NOT NULL,
    rate DOUBLE,
    mark_price DOUBLE,
    fetched_at BIGINT,
    PRIMARY KEY (exchange, symbol, ts)
);

CREATE TABLE IF NOT EXISTS anomalies (
    anomaly_id VARCHAR PRIMARY KEY,
    detected_at BIGINT,
    available_at BIGINT,
    metric_ts BIGINT,
    exchange VARCHAR,
    symbol VARCHAR,
    kind VARCHAR,
    direction VARCHAR,
    value DOUBLE,
    score DOUBLE,
    baseline DOUBLE,
    threshold DOUBLE,
    method VARCHAR,
    params_json VARCHAR
);

CREATE TABLE IF NOT EXISTS news_articles (
    article_id VARCHAR PRIMARY KEY,
    source VARCHAR,
    title VARCHAR,
    url VARCHAR,
    summary VARCHAR,
    published_at BIGINT,
    fetched_at BIGINT,
    sentiment DOUBLE,
    sentiment_label VARCHAR,
    pos_terms INTEGER,
    neg_terms INTEGER
);

CREATE TABLE IF NOT EXISTS sentiment_buckets (
    bucket_ts BIGINT PRIMARY KEY,
    bucket_end_ts BIGINT,
    n_articles INTEGER,
    mean_sentiment DOUBLE,
    positive INTEGER,
    negative INTEGER,
    neutral INTEGER,
    updated_at BIGINT
);

CREATE TABLE IF NOT EXISTS strategies (
    strategy_id VARCHAR PRIMARY KEY,
    name VARCHAR,
    template VARCHAR,
    params_json VARCHAR,
    spec_hash VARCHAR,
    source VARCHAR,
    status VARCHAR,
    generation_run_id VARCHAR,
    created_at BIGINT,
    description VARCHAR
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id VARCHAR PRIMARY KEY,
    kind VARCHAR NOT NULL,
    strategy_id VARCHAR,
    symbol VARCHAR,
    created_at BIGINT NOT NULL,
    data_start BIGINT,
    data_end BIGINT,
    dataset_hash VARCHAR,
    config_json VARCHAR,
    code_version VARCHAR,
    status VARCHAR,
    notes VARCHAR
);

CREATE TABLE IF NOT EXISTS backtest_results (
    experiment_id VARCHAR PRIMARY KEY,
    strategy_id VARCHAR,
    symbol VARCHAR,
    exchange VARCHAR,
    timeframe VARCHAR,
    start_ts BIGINT,
    end_ts BIGINT,
    bars INTEGER,
    initial_equity DOUBLE,
    final_equity DOUBLE,
    total_return DOUBLE,
    cagr DOUBLE,
    sharpe DOUBLE,
    sortino DOUBLE,
    max_drawdown DOUBLE,
    calmar DOUBLE,
    volatility DOUBLE,
    hit_rate DOUBLE,
    profit_factor DOUBLE,
    trades_closed INTEGER,
    turnover DOUBLE,
    exposure DOUBLE,
    fees_paid DOUBLE,
    slippage_paid DOUBLE,
    benchmark_return DOUBLE,
    extra_json VARCHAR
);

CREATE TABLE IF NOT EXISTS equity_curves (
    experiment_id VARCHAR,
    ts BIGINT,
    equity DOUBLE,
    cash DOUBLE,
    position_qty DOUBLE,
    close DOUBLE,
    exposure DOUBLE,
    target_weight DOUBLE,
    benchmark DOUBLE,
    PRIMARY KEY (experiment_id, ts)
);

CREATE TABLE IF NOT EXISTS trades (
    experiment_id VARCHAR,
    trade_seq INTEGER,
    symbol VARCHAR,
    entry_ts BIGINT,
    exit_ts BIGINT,
    entry_price DOUBLE,
    exit_price DOUBLE,
    quantity DOUBLE,
    fees DOUBLE,
    pnl DOUBLE,
    return_pct DOUBLE,
    bars_held INTEGER,
    exit_reason VARCHAR,
    status VARCHAR,
    PRIMARY KEY (experiment_id, trade_seq)
);

CREATE TABLE IF NOT EXISTS validations (
    validation_id VARCHAR PRIMARY KEY,
    experiment_id VARCHAR,
    strategy_id VARCHAR,
    symbol VARCHAR,
    exchange VARCHAR,
    timeframe VARCHAR,
    split_ts BIGINT,
    train_start_ts BIGINT,
    train_end_ts BIGINT,
    holdout_start_ts BIGINT,
    holdout_end_ts BIGINT,
    n_candidates INTEGER,
    passed BOOLEAN,
    gates_json VARCHAR,
    metrics_json VARCHAR,
    selection_json VARCHAR,
    created_at BIGINT
);

CREATE TABLE IF NOT EXISTS risk_decisions (
    decision_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    source VARCHAR,
    account_id VARCHAR,
    experiment_id VARCHAR,
    approved BOOLEAN,
    halted BOOLEAN,
    new_entries_allowed BOOLEAN,
    reasons_json VARCHAR,
    checks_json VARCHAR,
    desired_weights_json VARCHAR,
    approved_weights_json VARCHAR,
    policy_json VARCHAR
);

CREATE TABLE IF NOT EXISTS risk_events (
    event_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    account_id VARCHAR,
    event_type VARCHAR,
    severity VARCHAR,
    message VARCHAR,
    details_json VARCHAR
);

CREATE TABLE IF NOT EXISTS paper_accounts (
    account_id VARCHAR PRIMARY KEY,
    created_at BIGINT,
    updated_at BIGINT,
    starting_cash DOUBLE,
    cash DOUBLE,
    high_water_mark DOUBLE,
    halted BOOLEAN,
    halt_reason VARCHAR,
    last_equity DOUBLE,
    day_key VARCHAR,
    day_start_equity DOUBLE
);

CREATE TABLE IF NOT EXISTS paper_positions (
    account_id VARCHAR,
    symbol VARCHAR,
    quantity DOUBLE,
    avg_entry_price DOUBLE,
    entry_fees DOUBLE,
    strategy_id VARCHAR,
    entry_ts BIGINT,
    updated_at BIGINT,
    PRIMARY KEY (account_id, symbol)
);

CREATE TABLE IF NOT EXISTS paper_orders (
    order_id VARCHAR PRIMARY KEY,
    account_id VARCHAR,
    ts BIGINT,
    symbol VARCHAR,
    side VARCHAR,
    quantity DOUBLE,
    requested_quantity DOUBLE,
    status VARCHAR,
    fill_price DOUBLE,
    fee DOUBLE,
    slippage_cost DOUBLE,
    notional DOUBLE,
    reason VARCHAR,
    decision_id VARCHAR,
    strategy_id VARCHAR,
    signal_ts BIGINT
);

CREATE TABLE IF NOT EXISTS paper_fills (
    fill_id VARCHAR PRIMARY KEY,
    order_id VARCHAR,
    account_id VARCHAR,
    ts BIGINT,
    symbol VARCHAR,
    side VARCHAR,
    quantity DOUBLE,
    price DOUBLE,
    fee DOUBLE,
    cash_after DOUBLE
);

CREATE TABLE IF NOT EXISTS paper_trades (
    trade_id VARCHAR PRIMARY KEY,
    account_id VARCHAR,
    symbol VARCHAR,
    strategy_id VARCHAR,
    entry_ts BIGINT,
    exit_ts BIGINT,
    quantity DOUBLE,
    entry_price DOUBLE,
    exit_price DOUBLE,
    fees DOUBLE,
    pnl DOUBLE,
    return_pct DOUBLE,
    exit_reason VARCHAR
);

CREATE TABLE IF NOT EXISTS paper_equity (
    snapshot_id VARCHAR PRIMARY KEY,
    account_id VARCHAR,
    ts BIGINT,
    cash DOUBLE,
    positions_value DOUBLE,
    equity DOUBLE,
    high_water_mark DOUBLE,
    drawdown DOUBLE,
    exposure DOUBLE
);

CREATE TABLE IF NOT EXISTS notifications (
    notification_id VARCHAR PRIMARY KEY,
    created_at BIGINT,
    channel VARCHAR,
    event_type VARCHAR,
    message VARCHAR,
    status VARCHAR,
    error VARCHAR,
    meta_json VARCHAR
);

CREATE TABLE IF NOT EXISTS report_runs (
    report_id VARCHAR PRIMARY KEY,
    created_at BIGINT,
    report_date VARCHAR,
    path VARCHAR,
    n_sections INTEGER,
    meta_json VARCHAR
);

CREATE TABLE IF NOT EXISTS ml_models (
    model_id VARCHAR PRIMARY KEY,
    strategy_id VARCHAR,
    symbol VARCHAR,
    exchange VARCHAR,
    timeframe VARCHAR,
    model_type VARCHAR,
    trained_start_ts BIGINT,
    trained_end_ts BIGINT,
    label_end_ts BIGINT,
    split_ts BIGINT,
    n_train_bars INTEGER,
    n_samples INTEGER,
    n_features INTEGER,
    positive_rate DOUBLE,
    constant_probability DOUBLE,
    feature_names_json VARCHAR,
    weights_json VARCHAR,
    scaler_json VARCHAR,
    hyperparams_json VARCHAR,
    dataset_hash VARCHAR,
    code_version VARCHAR,
    created_at BIGINT
);

CREATE TABLE IF NOT EXISTS terminal_scans (
    scan_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    asset_class VARCHAR,
    timeframe VARCHAR,
    universe_json VARCHAR,
    filters_json VARCHAR,
    status VARCHAR,
    n_scanned INTEGER,
    n_candidates INTEGER,
    error VARCHAR,
    errors_json VARCHAR,
    duration_ms INTEGER
);

CREATE TABLE IF NOT EXISTS sniper_candidates (
    scan_id VARCHAR,
    ts BIGINT,
    symbol VARCHAR,
    asset_class VARCHAR,
    name VARCHAR,
    timeframe VARCHAR,
    price DOUBLE,
    change_pct DOUBLE,
    score DOUBLE,
    grade VARCHAR,
    bias VARCHAR,
    setup VARCHAR,
    entry DOUBLE,
    stop DOUBLE,
    target DOUBLE,
    reward_risk DOUBLE,
    atr DOUBLE,
    atr_pct DOUBLE,
    rsi DOUBLE,
    volume_ratio DOUBLE,
    quote_volume DOUBLE,
    spread_bps DOUBLE,
    trend VARCHAR,
    sma20 DOUBLE,
    sma50 DOUBLE,
    position_size DOUBLE,
    position_notional DOUBLE,
    risk_amount DOUBLE,
    reasons_json VARCHAR,
    reject_reasons_json VARCHAR,
    eligible BOOLEAN,
    extra_json VARCHAR,
    PRIMARY KEY (scan_id, symbol, asset_class, timeframe)
);

CREATE TABLE IF NOT EXISTS automation_rules (
    rule_id VARCHAR PRIMARY KEY,
    name VARCHAR,
    kind VARCHAR,
    asset_class VARCHAR,
    symbols_json VARCHAR,
    timeframe VARCHAR,
    conditions_json VARCHAR,
    actions_json VARCHAR,
    interval_seconds INTEGER,
    enabled BOOLEAN,
    created_at BIGINT,
    updated_at BIGINT,
    last_run_at BIGINT,
    next_run_at BIGINT,
    last_status VARCHAR,
    last_summary VARCHAR
);

CREATE TABLE IF NOT EXISTS automation_runs (
    run_id VARCHAR PRIMARY KEY,
    rule_id VARCHAR,
    started_at BIGINT,
    finished_at BIGINT,
    status VARCHAR,
    summary VARCHAR,
    details_json VARCHAR,
    trigger VARCHAR
);

CREATE TABLE IF NOT EXISTS watchlist (
    symbol VARCHAR,
    asset_class VARCHAR,
    name VARCHAR,
    added_at BIGINT,
    PRIMARY KEY (symbol, asset_class)
);

CREATE TABLE IF NOT EXISTS ticket_accounts (
    account_id VARCHAR PRIMARY KEY,
    created_at BIGINT,
    updated_at BIGINT,
    starting_cash DOUBLE,
    cash DOUBLE
);

CREATE TABLE IF NOT EXISTS ticket_positions (
    account_id VARCHAR,
    symbol VARCHAR,
    asset_class VARCHAR,
    quantity DOUBLE,
    avg_entry_price DOUBLE,
    updated_at BIGINT,
    PRIMARY KEY (account_id, symbol)
);

CREATE TABLE IF NOT EXISTS ticket_orders (
    order_id VARCHAR PRIMARY KEY,
    account_id VARCHAR,
    ts BIGINT,
    symbol VARCHAR,
    asset_class VARCHAR,
    side VARCHAR,
    order_type VARCHAR,
    quantity DOUBLE,
    limit_price DOUBLE,
    status VARCHAR,
    fill_price DOUBLE,
    fee DOUBLE,
    slippage_cost DOUBLE,
    notional DOUBLE,
    realized_pnl DOUBLE,
    mode VARCHAR,
    broker VARCHAR,
    broker_order_id VARCHAR,
    error VARCHAR,
    meta_json VARCHAR
);

CREATE TABLE IF NOT EXISTS ticket_events (
    event_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    account_id VARCHAR,
    order_id VARCHAR,
    symbol VARCHAR,
    event_type VARCHAR,
    detail_json VARCHAR
);

CREATE TABLE IF NOT EXISTS execution_audit (
    audit_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    mode VARCHAR,
    broker VARCHAR,
    symbol VARCHAR,
    asset_class VARCHAR,
    side VARCHAR,
    order_type VARCHAR,
    quantity DOUBLE,
    limit_price DOUBLE,
    status VARCHAR,
    broker_order_id VARCHAR,
    request_json VARCHAR,
    response_json VARCHAR,
    error VARCHAR
);

CREATE TABLE IF NOT EXISTS live_checks (
    check_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    broker VARCHAR,
    ok BOOLEAN,
    environment VARCHAR,
    real_money BOOLEAN,
    summary_json VARCHAR,
    error VARCHAR
);

CREATE TABLE IF NOT EXISTS live_sync_snapshots (
    snapshot_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    broker VARCHAR,
    ok BOOLEAN,
    credential_ok BOOLEAN,
    cash DOUBLE,
    buying_power DOUBLE,
    equity DOUBLE,
    positions_value DOUBLE,
    open_orders_count INTEGER,
    fills_count INTEGER,
    positions_json VARCHAR,
    open_orders_json VARCHAR,
    fills_json VARCHAR,
    drift_json VARCHAR,
    summary_json VARCHAR,
    error VARCHAR
);

CREATE TABLE IF NOT EXISTS live_order_events (
    event_key VARCHAR PRIMARY KEY,
    ts BIGINT,
    broker VARCHAR,
    broker_order_id VARCHAR,
    symbol VARCHAR,
    asset_class VARCHAR,
    side VARCHAR,
    quantity DOUBLE,
    fill_price DOUBLE,
    status VARCHAR,
    source VARCHAR,
    detail_json VARCHAR
);

CREATE TABLE IF NOT EXISTS research_promotions (
    promotion_id VARCHAR PRIMARY KEY,
    ts BIGINT,
    strategy_id VARCHAR,
    model VARCHAR,
    symbol VARCHAR,
    asset_class VARCHAR,
    timeframe VARCHAR,
    fee_bps DOUBLE,
    slippage_bps DOUBLE,
    gates_json VARCHAR,
    rule_id VARCHAR,
    paper_only BOOLEAN
);
"""

CANDLE_COLUMNS = [
    "exchange",
    "symbol",
    "timeframe",
    "ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trades",
    "fetched_at",
]
FUNDING_COLUMNS = ["exchange", "symbol", "ts", "rate", "mark_price", "fetched_at"]
TICKER_COLUMNS = [
    "exchange",
    "symbol",
    "ts",
    "bid",
    "ask",
    "last",
    "base_volume",
    "quote_volume",
    "fetched_at",
]
STRATEGY_COLUMNS = [
    "strategy_id",
    "name",
    "template",
    "params_json",
    "spec_hash",
    "source",
    "status",
    "generation_run_id",
    "created_at",
    "description",
]
EXPERIMENT_COLUMNS = [
    "experiment_id",
    "kind",
    "strategy_id",
    "symbol",
    "created_at",
    "data_start",
    "data_end",
    "dataset_hash",
    "config_json",
    "code_version",
    "status",
    "notes",
]


def _py(value: Any) -> Any:
    """Convert pandas/numpy scalars to plain Python values; NaN becomes NULL."""
    if value is None:
        return None
    if isinstance(value, (float, np.floating)):
        value = float(value)
        return None if not np.isfinite(value) else value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, np.ndarray):
        return value.tolist()
    return value


class Database:
    """DuckDB wrapper with one persistent connection, idempotent schema, and bulk writes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._in_tx = False
        self._con = duckdb.connect(str(self.path))
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            con = getattr(self, "_con", None)
            if con is not None:
                try:
                    con.close()
                except Exception:  # noqa: BLE001
                    pass
                self._con = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def connect(self) -> duckdb.DuckDBPyConnection:
        """Return the shared connection. Do not close it; use Database.close() at shutdown."""
        return self._con

    @contextmanager
    def session(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """Run statements in one transaction. Nested sessions share the outer transaction."""
        with self._lock:
            outer = not self._in_tx
            con = self._con
            if outer:
                con.execute("BEGIN TRANSACTION")
                self._in_tx = True
            try:
                yield con
                if outer:
                    con.execute("COMMIT")
            except Exception:
                if outer:
                    try:
                        con.execute("ROLLBACK")
                    except Exception:  # noqa: BLE001
                        pass
                raise
            finally:
                if outer:
                    self._in_tx = False

    def _init_schema(self) -> None:
        with self._lock:
            self._con.execute(SCHEMA_SQL)

    def execute(self, sql: str, params: Iterable[Any] | None = None) -> None:
        with self._lock:
            self._con.execute(sql, list(params) if params is not None else [])

    def query(self, sql: str, params: Iterable[Any] | None = None) -> pd.DataFrame:
        with self._lock:
            return self._con.execute(sql, list(params) if params is not None else []).df()

    def scalar(self, sql: str, params: Iterable[Any] | None = None) -> Any:
        with self._lock:
            row = self._con.execute(sql, list(params) if params is not None else []).fetchone()
            return None if row is None else row[0]

    def _bulk_insert(
        self, table: str, columns: list[str], rows: list[dict[str, Any]], verb: str = "INSERT"
    ) -> int:
        """Bulk insert via a registered pandas frame. This is ~100x faster than executemany."""
        if not rows:
            return 0
        col_sql = ", ".join(columns)
        frame = pd.DataFrame({c: [_py(row.get(c)) for row in rows] for c in columns}, columns=columns)
        with self.session() as con:
            con.register("_batch_df", frame)
            try:
                con.execute(f"{verb} INTO {table} ({col_sql}) SELECT {col_sql} FROM _batch_df")
            finally:
                try:
                    con.unregister("_batch_df")
                except Exception:  # noqa: BLE001 - an aborted transaction must not hide the SQL error
                    pass
        return len(frame)

    def upsert_rows(self, table: str, columns: list[str], rows: list[dict[str, Any]]) -> int:
        return self._bulk_insert(table, columns, rows, verb="INSERT OR REPLACE")

    def insert_rows(
        self,
        table: str,
        columns: list[str],
        rows: list[dict[str, Any]],
        *,
        replace_on_conflict: tuple[str, ...] | None = None,
    ) -> int:
        """Insert rows. If replace_on_conflict names key columns, matching rows are
        overwritten instead of raising a primary-key conflict (INSERT OR REPLACE)."""
        if replace_on_conflict:
            return self._bulk_insert(table, columns, rows, verb="INSERT OR REPLACE")
        return self._bulk_insert(table, columns, rows, verb="INSERT")

    def insert_ignore_rows(
        self,
        table: str,
        columns: list[str],
        rows: list[dict[str, Any]],
        *,
        replace_on_conflict: tuple[str, ...] | None = None,
    ) -> int:
        """Insert rows. By default existing primary-key rows are kept unchanged.

        When replace_on_conflict names one or more key columns, rows that match an
        existing primary key are overwritten with the new values (INSERT OR REPLACE).
        """
        if replace_on_conflict:
            return self._bulk_insert(table, columns, rows, verb="INSERT OR REPLACE")
        return self._bulk_insert(table, columns, rows, verb="INSERT OR IGNORE")

    def upsert_df(self, table: str, df: pd.DataFrame, columns: list[str]) -> int:
        if df is None or df.empty:
            return 0
        rows = df.loc[:, columns].to_dict(orient="records")
        return self.upsert_rows(table, columns, rows)

    def log_ingestion(
        self,
        *,
        component: str,
        source: str,
        status: str,
        started_at: int,
        rows: int = 0,
        symbol: str | None = None,
        timeframe: str | None = None,
        details: Any = None,
        error: str | None = None,
        run_id: str | None = None,
    ) -> str:
        run_id = run_id or new_id("run")
        self.upsert_rows(
            "ingestion_runs",
            [
                "run_id",
                "component",
                "source",
                "symbol",
                "timeframe",
                "started_at",
                "finished_at",
                "status",
                "rows",
                "details_json",
                "error",
            ],
            [
                {
                    "run_id": run_id,
                    "component": component,
                    "source": source,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "started_at": started_at,
                    "finished_at": utc_now_ms(),
                    "status": status,
                    "rows": rows,
                    "details_json": json_dumps(details or {}),
                    "error": error,
                }
            ],
        )
        return run_id
