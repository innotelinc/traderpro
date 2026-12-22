"""Daily report tests: empty safety, populated sections, traceability, cutoff, no fake numbers."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pandas as pd

from crypto_desk.anomalies.volume import ANOMALY_COLUMNS
from crypto_desk.backtest.store import RESULT_COLUMNS
from crypto_desk.config import Settings
from crypto_desk.data.quality import run_quality_checks  # noqa: F401 - import check
from crypto_desk.db import CANDLE_COLUMNS, EXPERIMENT_COLUMNS, FUNDING_COLUMNS, TICKER_COLUMNS
from crypto_desk.news.service import NEWS_COLUMNS, rebuild_sentiment_buckets
from crypto_desk.paper.trader import (
    PAPER_EQUITY_COLUMNS,
    PAPER_ORDER_COLUMNS,
    PAPER_POSITION_COLUMNS,
    PAPER_TRADE_COLUMNS,
    ensure_account,
)
from crypto_desk.reports.daily import generate_daily_report
from crypto_desk.risk.manager import RISK_DECISION_COLUMNS, RISK_EVENT_COLUMNS
from crypto_desk.strategies.generator import generate_and_register
from crypto_desk.utils import date_utc, iso_utc, json_dumps, new_id, utc_now_ms
from crypto_desk.validation.validator import VALIDATION_COLUMNS

H = 3_600_000
AS_OF = 1_797_900_000_000  # fixed UTC timestamp for deterministic tests
SETTINGS = Settings(symbols=("BTC/USDT", "ETH/USDT", "SOL/USDT"), paper_account_id="paper-test")


def _settings(tmp_path: Path) -> Settings:
    return replace(SETTINGS, data_dir=tmp_path / "data", report_dir=tmp_path / "reports")


def test_empty_report_is_honest_and_written_to_disk(tmp_path, db):
    settings = _settings(tmp_path)
    result = generate_daily_report(settings, db, as_of_ms=AS_OF)
    md = result["markdown"]
    assert md.startswith(f"# Daily Crypto Research Report: {date_utc(AS_OF)}")
    assert "No closed candle data is stored" in md
    assert "No anomalies are recorded" in md
    assert "No news articles are stored" in md
    assert "Holdout validations recorded: **0**" in md
    assert "No paper account exists yet" in md
    assert "No risk decisions recorded yet" in md
    assert "No real orders" in md
    assert "Research and paper trading only" in md
    assert "Never" not in md  # avoids stray Python reprs
    assert not re.search(r"\bnan\b|nan%|\$nan|\bNone\b(?!\.)", md, flags=re.IGNORECASE)
    assert result["n_sections"] == 8
    path = Path(result["path"])
    assert path.exists() and path.read_text(encoding="utf-8") == md
    assert path.name == f"daily_{date_utc(AS_OF)}.md"
    run = db.query("SELECT * FROM report_runs").iloc[0]
    assert run["report_id"] == result["report_id"]
    assert int(run["n_sections"]) == 8
    assert json.loads(run["meta_json"])["total_validations"] == 0


def _seed_populated(db, settings, as_of):
    start = as_of - 62 * H
    n = 60
    rows = []
    for i in range(n):
        close = 100.0 + float(i)
        rows.append(
            {
                "exchange": "okx", "symbol": "BTC/USDT", "timeframe": "1h", "ts": start + i * H,
                "open": close - 0.5, "high": close + 1.0, "low": close - 1.0, "close": close,
                "volume": 1000.0, "quote_volume": 1000.0 * close, "trades": None, "fetched_at": as_of - H,
            }
        )
    db.upsert_df("candles", pd.DataFrame(rows), CANDLE_COLUMNS)

    last_ts = start + (n - 1) * H
    db.upsert_rows(
        "funding_rates",
        FUNDING_COLUMNS,
        [{"exchange": "okx", "symbol": "BTC/USDT:USDT", "ts": as_of - 8 * H, "rate": 0.0002, "mark_price": 159.0, "fetched_at": as_of - H}],
    )
    db.upsert_rows(
        "tickers",
        TICKER_COLUMNS,
        [{"exchange": "okx", "symbol": "BTC/USDT", "ts": as_of - 10_000, "bid": 159.9, "ask": 160.1, "last": 160.0, "base_volume": 10.0, "quote_volume": 1600.0, "fetched_at": as_of - 10_000}],
    )
    db.upsert_rows(
        "anomalies",
        ANOMALY_COLUMNS,
        [
            {
                "anomaly_id": "anom_test_vol", "detected_at": as_of - H, "available_at": as_of - 2 * H,
                "metric_ts": last_ts, "exchange": "okx", "symbol": "BTC/USDT", "kind": "volume",
                "direction": "spike", "value": 500000.0, "score": 4.5, "baseline": 100000.0, "threshold": 3.5,
                "method": "prior_median_mad_log_quote_volume_v1", "params_json": "{}",
            },
            {
                "anomaly_id": "anom_test_fund", "detected_at": as_of - H, "available_at": as_of - 8 * H,
                "metric_ts": as_of - 8 * H, "exchange": "okx", "symbol": "BTC/USDT:USDT", "kind": "funding",
                "direction": "high", "value": 0.0002, "score": 3.2, "baseline": 0.00005, "threshold": 3.0,
                "method": "prior_median_mad_funding_v1", "params_json": "{}",
            },
        ],
    )
    db.insert_ignore_rows(
        "news_articles",
        NEWS_COLUMNS,
        [
            {
                "article_id": "news_test_1", "source": "unitfeed", "title": "Bitcoin surges on ETF approval",
                "url": "https://example.test/1", "summary": "Strong inflows continue.", "published_at": as_of - 3 * H,
                "fetched_at": as_of - 2 * H, "sentiment": 0.78, "sentiment_label": "positive", "pos_terms": 3, "neg_terms": 0,
            }
        ],
    )
    rebuild_sentiment_buckets(db, now_ms=as_of - H)

    gen = generate_and_register(settings, db, templates=["ma_cross"], seed=1, max_candidates=2)
    strategy_id = gen["strategy_ids"][0]
    db.execute("UPDATE strategies SET status = 'validated' WHERE strategy_id = ?", [strategy_id])
    train_exp = new_id("exp")
    db.insert_rows(
        "experiments",
        EXPERIMENT_COLUMNS,
        [{
            "experiment_id": train_exp, "kind": "train_selection", "strategy_id": strategy_id, "symbol": "BTC/USDT",
            "created_at": as_of - 5 * H, "data_start": start, "data_end": last_ts, "dataset_hash": "abc",
            "config_json": "{}", "code_version": "0.1.0", "status": "completed", "notes": "test fixture",
        }],
    )
    db.insert_rows(
        "backtest_results",
        RESULT_COLUMNS,
        [{
            "experiment_id": train_exp, "strategy_id": strategy_id, "symbol": "BTC/USDT", "exchange": "okx",
            "timeframe": "1h", "start_ts": start, "end_ts": last_ts, "bars": 60, "initial_equity": 1.0,
            "final_equity": 1.10, "total_return": 0.10, "cagr": 0.20, "sharpe": 1.50, "sortino": 2.0,
            "max_drawdown": 0.05, "calmar": 4.0, "volatility": 0.20, "hit_rate": 0.60, "profit_factor": 1.8,
            "trades_closed": 5, "turnover": 0.4, "exposure": 0.5, "fees_paid": 0.01, "slippage_paid": 0.005,
            "benchmark_return": 0.04, "extra_json": "{}",
        }],
    )
    hold_exp = new_id("exp")
    db.insert_rows(
        "experiments",
        EXPERIMENT_COLUMNS,
        [{
            "experiment_id": hold_exp, "kind": "validation_holdout", "strategy_id": strategy_id, "symbol": "BTC/USDT",
            "created_at": as_of - 4 * H, "data_start": last_ts, "data_end": last_ts, "dataset_hash": "def",
            "config_json": "{}", "code_version": "0.1.0", "status": "completed", "notes": "test fixture",
        }],
    )
    db.insert_rows(
        "validations",
        VALIDATION_COLUMNS,
        [{
            "validation_id": new_id("val"), "experiment_id": hold_exp, "strategy_id": strategy_id,
            "symbol": "BTC/USDT", "exchange": "okx", "timeframe": "1h", "split_ts": last_ts,
            "train_start_ts": start, "train_end_ts": last_ts - H, "holdout_start_ts": last_ts,
            "holdout_end_ts": last_ts, "n_candidates": 2, "passed": True,
            "gates_json": json_dumps([{"name": "min_oos_trades", "passed": True}, {"name": "beats_benchmark", "passed": True}]),
            "metrics_json": json_dumps({
                "holdout": {"total_return": 0.12, "sharpe": 1.30, "max_drawdown": 0.06, "benchmark_return": 0.05, "trades_closed": 4},
                "engine_comparison": {"matched": True},
            }),
            "selection_json": "{}", "created_at": as_of - 4 * H,
        }],
    )

    ensure_account(db, "paper-test", 10_000.0, now_ms=as_of - 10 * H)
    db.upsert_rows(
        "paper_orders",
        PAPER_ORDER_COLUMNS,
        [{
            "order_id": "porder_test", "account_id": "paper-test", "ts": as_of - 3 * H, "symbol": "BTC/USDT",
            "side": "buy", "quantity": 25.0, "requested_quantity": 25.0, "status": "filled",
            "fill_price": 100.1, "fee": 3.75, "slippage_cost": 1.25, "notional": 2502.5,
            "reason": "risk_approved_entry", "decision_id": "risk_test", "strategy_id": strategy_id,
            "signal_ts": last_ts,
        }],
    )
    db.upsert_rows(
        "paper_positions",
        PAPER_POSITION_COLUMNS,
        [{"account_id": "paper-test", "symbol": "BTC/USDT", "quantity": 25.0, "avg_entry_price": 100.1, "entry_fees": 3.75, "strategy_id": strategy_id, "entry_ts": as_of - 3 * H, "updated_at": as_of - 2 * H}],
    )
    db.upsert_rows(
        "paper_trades",
        PAPER_TRADE_COLUMNS,
        [{"trade_id": "ptrade_test", "account_id": "paper-test", "symbol": "BTC/USDT", "strategy_id": strategy_id, "entry_ts": as_of - 9 * H, "exit_ts": as_of - 6 * H, "quantity": 10.0, "entry_price": 100.0, "exit_price": 125.0, "fees": 2.0, "pnl": 248.0, "return_pct": 0.248, "exit_reason": "signal_exit"}],
    )
    hwm = 10_300.0
    equity = 10_250.0
    db.insert_rows(
        "paper_equity",
        PAPER_EQUITY_COLUMNS,
        [{"snapshot_id": new_id("peq"), "account_id": "paper-test", "ts": as_of - H, "cash": 8_000.0, "positions_value": 2_250.0, "equity": equity, "high_water_mark": hwm, "drawdown": 1 - equity / hwm, "exposure": 2_250.0 / equity}],
    )
    db.execute(
        "UPDATE paper_accounts SET cash = 8000.0, high_water_mark = ?, last_equity = ?, updated_at = ? WHERE account_id = 'paper-test'",
        [hwm, equity, as_of - H],
    )
    db.insert_rows(
        "risk_decisions",
        RISK_DECISION_COLUMNS,
        [{
            "decision_id": "risk_test", "ts": as_of - 2 * H, "source": "paper", "account_id": "paper-test",
            "experiment_id": new_id("exp"), "approved": True, "halted": False, "new_entries_allowed": True,
            "reasons_json": json_dumps(["within limits"]), "checks_json": "[]", "desired_weights_json": "{}",
            "approved_weights_json": "{}", "policy_json": "{}",
        }],
    )
    db.insert_rows(
        "risk_events",
        RISK_EVENT_COLUMNS,
        [{"event_id": new_id("revent"), "ts": as_of - 2 * H, "account_id": "paper-test", "event_type": "paper_cycle", "severity": "info", "message": "risk review complete", "details_json": "{}"}],
    )
    return strategy_id


def test_populated_report_contains_traceable_sections(tmp_path, db):
    settings = _settings(tmp_path)
    strategy_id = _seed_populated(db, settings, AS_OF)
    result = generate_daily_report(settings, db, as_of_ms=AS_OF)
    md = result["markdown"]
    assert result["report_date"] == date_utc(AS_OF)
    assert "Symbols with closed candles: **1 of 3**" in md
    assert "BTC/USDT" in md and "159.0000" in md  # last close from stored candles
    assert "24h return" in md and "+17.78%" in md
    assert "2.000 bps" in md and "21.9% annualized" in md
    assert "1 volume**, **1 funding" in md
    assert "spike" in md and "high" in md
    assert "Bitcoin surges on ETF approval" in md and "positive" in md
    assert "Causal sentiment buckets stored: **1**" in md
    assert strategy_id in md and "PASS" in md
    assert "In-sample training screen: top 5 by training Sharpe" in md
    assert "In-sample training results are used only to select" in md
    assert "independent simulator match = **True**" in md
    assert "Equity: **$10,250.00**" in md and "return since inception: **+2.50%**" in md
    assert "Open paper positions" in md and "risk_approved_entry" in md
    assert "Realized paper lots: **1**" in md and "$248.00" in md
    assert "Max drawdown (kill switch)" in md and "15.00%" in md
    assert "within limits" in md and "risk review complete" in md
    assert "No real orders" in md
    assert not re.search(r"nan%|\$nan|: nan\b|\bnan\b", md, flags=re.IGNORECASE)
    assert "_None._" not in md  # all sections have data in this fixture
    run = db.query("SELECT * FROM report_runs").iloc[0]
    meta = json.loads(run["meta_json"])
    assert meta["paper_equity"] == 10_250.0 and meta["passed_validations"] == 1
    assert run["path"] == result["path"]


def test_report_cutoff_hides_later_records(tmp_path, db):
    settings = _settings(tmp_path)
    strategy_id = _seed_populated(db, settings, AS_OF)
    earlier = AS_OF - 40 * 86_400_000  # well before seeded rows
    result = generate_daily_report(settings, db, as_of_ms=earlier)
    md = result["markdown"]
    assert "No closed candle data is stored" in md
    assert "Bitcoin surges on ETF approval" not in md
    assert "Strategies registered: **0**" in md
    assert "Holdout validations recorded: **0**" in md
    assert strategy_id not in md  # strategy, validation, and position created later must not leak
    assert "No paper account exists yet" in md  # account was created after this cutoff
    assert "Open paper positions" not in md
    assert "In-sample training screen: top 5" in md  # heading present, table empty
    assert "_None._" in md
    latest_meta = db.query("SELECT meta_json FROM report_runs ORDER BY created_at DESC LIMIT 1").iloc[0]["meta_json"]
    assert json.loads(latest_meta)["total_validations"] == 0
