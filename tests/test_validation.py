"""Validation tests: engine cross-check, gates, holdout mechanics, training-only selection."""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_desk.backtest.engine import run_backtest
from crypto_desk.config import Settings, ValidationConfig
from crypto_desk.datasets import frame_fingerprint
from crypto_desk.db import CANDLE_COLUMNS
from crypto_desk.research import rank_train_candidates, run_research
from crypto_desk.risk.policy import RiskPolicy
from crypto_desk.strategies.features import build_features
from crypto_desk.strategies.generator import build_candidates, generate_and_register
from crypto_desk.strategies.registry import set_strategy_status
from crypto_desk.strategies.specs import StrategySpec
from crypto_desk.validation.gates import evaluate_gates, gates_passed
from crypto_desk.validation.independent_engine import simulate_independent
from crypto_desk.validation.validator import choose_split, validate_strategy

H = 3_600_000
BASE = 1_790_000_000_000
VALIDATION_DIR = Path(__file__).resolve().parents[1] / "src" / "crypto_desk" / "validation"


def _bars(n=400, seed=9, oscillating=False):
    rng = np.random.default_rng(seed)
    idx = np.arange(n)
    if oscillating:
        close = 100.0 + 0.04 * idx + 10.0 * np.sin(idx / 18.0) + 2.0 * np.sin(idx / 4.0)
    else:
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.012, n)))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) * (1.0 + rng.uniform(0.001, 0.008, n))
    low = np.minimum(open_, close) * (1.0 - rng.uniform(0.001, 0.008, n))
    volume = rng.lognormal(11.0, 0.4, n)
    df = pd.DataFrame(
        {
            "ts": [BASE + i * H for i in range(n)],
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume / close,
            "quote_volume": volume,
        }
    )
    df["rv_720"] = rng.uniform(0.35, 0.75, n)
    return df


@pytest.mark.parametrize("seed", [1, 5, 12])
def test_independent_engine_matches_vectorized_backtest(seed):
    df = _bars(400, seed=seed)
    i = np.arange(len(df))
    signal = pd.Series(((i // 25) % 2 == 0).astype(float))
    policy = RiskPolicy(
        max_symbol_weight=0.40,
        max_gross_exposure=0.80,
        min_cash_weight=0.10,
        target_annual_vol=0.40,
        max_drawdown=0.25,
        max_daily_loss=0.10,
        max_order_notional_pct=0.40,
        vol_fallback=0.6,
    )
    vec = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", policy=policy)
    ind = simulate_independent(df, signal, symbol="BTC/USDT", timeframe="1h", policy=policy)
    assert ind.bars == vec.metrics["bars"]
    assert ind.final_equity == pytest.approx(vec.metrics["final_equity"], rel=1e-10, abs=1e-12)
    assert ind.total_return == pytest.approx(vec.metrics["total_return"], abs=1e-10)
    assert ind.max_drawdown == pytest.approx(vec.metrics["max_drawdown"], abs=1e-10)
    assert ind.fees_paid == pytest.approx(vec.metrics["fees_paid"], rel=1e-9, abs=1e-12)
    assert ind.trades_closed == vec.metrics["trades_closed"]
    assert ind.exposure == pytest.approx(vec.metrics["exposure"], abs=1e-10)


def test_independent_engine_is_import_independent():
    tree = ast.parse((VALIDATION_DIR / "independent_engine.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module]
        for name in names:
            assert "backtest" not in name, f"independent engine imports {name}"
    # A simple sanity check that parity is not trivially zero-trade.
    df = _bars(120, seed=2)
    signal = pd.Series([1.0] * 60 + [0.0] * 60)
    result = simulate_independent(df, signal, symbol="BTC/USDT", timeframe="1h")
    assert result.trades_closed >= 1


def test_validation_gates_require_every_condition():
    cfg = ValidationConfig(
        min_train_bars=100, min_holdout_bars=200, min_train_trades=2, min_oos_trades=3,
        min_oos_sharpe=0.5, max_oos_drawdown=0.20, engine_rel_tol=1e-9,
    )
    good = {"total_return": 0.05, "sharpe": 1.2, "max_drawdown": 0.08, "trades_closed": 5}
    gates = evaluate_gates(metrics=good, benchmark_return=0.02, independent_match=True, bars=240, config=cfg)
    names = [g["name"] for g in gates]
    assert names == [
        "sufficient_holdout", "independent_engine_match", "min_oos_trades", "positive_oos_return",
        "sharpe_above_threshold", "drawdown_within_limit", "beats_benchmark",
    ]
    assert gates_passed(gates) is True

    cases = [
        ("independent_engine_match", dict(metrics=good, benchmark_return=0.02, independent_match=False)),
        ("min_oos_trades", dict(metrics={**good, "trades_closed": 2}, benchmark_return=0.02, independent_match=True)),
        ("positive_oos_return", dict(metrics={**good, "total_return": -0.01}, benchmark_return=-0.02, independent_match=True)),
        ("sharpe_above_threshold", dict(metrics={**good, "sharpe": 0.49}, benchmark_return=0.02, independent_match=True)),
        ("drawdown_within_limit", dict(metrics={**good, "max_drawdown": 0.21}, benchmark_return=0.02, independent_match=True)),
        ("beats_benchmark", dict(metrics=good, benchmark_return=0.05, independent_match=True)),
    ]
    for expected_fail, kwargs in cases:
        g = evaluate_gates(bars=240, config=cfg, **kwargs)
        status = {x["name"]: x["passed"] for x in g}
        assert status[expected_fail] is False, expected_fail
        assert gates_passed(g) is False
    too_short = evaluate_gates(metrics=good, benchmark_return=0.02, independent_match=True, bars=199, config=cfg)
    assert {x["name"]: x["passed"] for x in too_short}["sufficient_holdout"] is False


def test_choose_split_enforces_minimums():
    cfg = ValidationConfig(min_train_bars=300, min_holdout_bars=200, holdout_fraction=0.30)
    assert choose_split(1000, cfg) == 700
    assert choose_split(500, cfg) == 300
    with pytest.raises(ValueError, match="Need at least 500 bars"):
        choose_split(499, cfg)
    with pytest.raises(ValueError):
        choose_split(1000, ValidationConfig(holdout_fraction=1.5))


def test_validate_strategy_records_holdout_and_matches_independent_engine(db):
    cfg = ValidationConfig(
        holdout_fraction=0.30,
        min_train_bars=300,
        min_holdout_bars=150,
        min_train_trades=1,
        min_oos_trades=1,
        min_oos_sharpe=-10.0,
        max_oos_drawdown=1.0,
    )
    settings = Settings(validation=cfg)
    gen = generate_and_register(settings, db, templates=["ma_cross"], seed=4)
    spec = next(s for s in build_candidates(templates=["ma_cross"], seed=4, max_candidates=gen["n_candidates"]) if s.params["fast"] == 10 and s.params["slow"] == 50 and s.params["vol_cap"] is None)
    candles = _bars(760, seed=8, oscillating=True).drop(columns=["rv_720"])
    frame = build_features(candles, timeframe="1h")
    result = validate_strategy(
        db,
        frame=frame,
        spec=spec,
        symbol="BTC/USDT",
        exchange="okx",
        timeframe="1h",
        vconfig=cfg,
        n_candidates=gen["n_candidates"],
        selection={"mode": "unit-test", "selected_strategy_id": spec.strategy_id},
    )
    split_idx = choose_split(len(frame), cfg)
    assert result["split_ts"] == int(frame["ts"].iloc[split_idx])
    assert result["train_start_ts"] == int(frame["ts"].iloc[0])
    assert result["engine_comparison"]["matched"] is True
    assert result["metrics"]["bars"] == len(frame) - split_idx
    assert len(result["gates"]) == 7
    assert result["passed"] == all(g["passed"] for g in result["gates"])

    rows = db.query("SELECT * FROM validations")
    assert len(rows) == 1
    row = rows.iloc[0]
    assert row["validation_id"] == result["validation_id"]
    assert bool(row["passed"]) == result["passed"]
    assert int(row["holdout_start_ts"]) == result["split_ts"]
    assert int(row["train_end_ts"]) < int(row["holdout_start_ts"])
    exp = db.query("SELECT * FROM experiments WHERE experiment_id = ?", [result["experiment_id"]]).iloc[0]
    assert exp["kind"] == "validation_holdout"
    assert int(exp["data_start"]) == result["split_ts"]
    status = db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [spec.strategy_id])
    assert status == ("validated" if result["passed"] else "not_validated")
    # Holdout curve covers only the holdout window.
    curve = db.query("SELECT MIN(ts) AS a, MAX(ts) AS b, COUNT(*) AS n FROM equity_curves WHERE experiment_id = ?", [result["experiment_id"]]).iloc[0]
    assert int(curve["a"]) == result["split_ts"] and int(curve["b"]) == result["holdout_end_ts"]
    assert int(curve["n"]) == len(frame) - split_idx


def test_train_ranking_uses_only_supplied_train_metrics():
    train = [
        {"strategy_id": "a", "sharpe": 1.0, "total_return": 0.2, "trades_closed": 4},
        {"strategy_id": "b", "sharpe": 1.2, "total_return": 0.1, "trades_closed": 3},
        {"strategy_id": "c", "sharpe": 2.0, "total_return": 0.5, "trades_closed": 2},  # below min trades
        {"strategy_id": "d", "sharpe": 1.2, "total_return": 0.1, "trades_closed": 3},
    ]
    ranked, eligible = rank_train_candidates(train, min_trades=3)
    assert [r["strategy_id"] for r in ranked] == ["c", "b", "d", "a"]
    assert [r["strategy_id"] for r in eligible] == ["b", "d", "a"]


def test_run_research_splits_train_and_holdout_in_records(db):
    cfg = ValidationConfig(
        holdout_fraction=0.30,
        min_train_bars=300,
        min_holdout_bars=150,
        min_train_trades=1,
        min_oos_trades=1,
        min_oos_sharpe=-10.0,
        max_oos_drawdown=1.0,
    )
    settings = Settings(symbols=("BTC/USDT",), history_days=60, validation=cfg)
    candles = _bars(900, seed=15, oscillating=True).drop(columns=["rv_720"])
    candles["exchange"] = "okx"
    candles["symbol"] = "BTC/USDT"
    candles["timeframe"] = "1h"
    candles["trades"] = None
    candles["fetched_at"] = 1
    db.upsert_df("candles", candles, CANDLE_COLUMNS)

    result = run_research(settings, db, templates=["ma_cross"], seed=3, max_candidates=None)
    assert result["generation"]["n_candidates"] == 12
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'generation'")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'train_selection'")) == 12
    info = result["symbols"]["BTC/USDT"]
    assert info["status"] in {"validated", "not_validated"}, info
    selection = info["selection"]
    validation = info["validation"]
    split_idx = selection["split_index"]
    assert choose_split(len(candles), cfg) == split_idx
    # Every training experiment ends before the holdout starts; the holdout experiment starts at split.
    train_rows = db.query("SELECT data_start, data_end FROM experiments WHERE kind = 'train_selection'")
    assert (train_rows["data_end"] < validation["split_ts"]).all()
    assert int(train_rows["data_start"].min()) == int(candles["ts"].iloc[0])
    assert int(train_rows["data_end"].max()) == int(candles["ts"].iloc[split_idx - 1])
    holdout_exp = db.query("SELECT data_start FROM experiments WHERE experiment_id = ?", [validation["experiment_id"]]).iloc[0]
    assert int(holdout_exp["data_start"]) == validation["split_ts"] == int(candles["ts"].iloc[split_idx])
    assert validation["selection"]["selected_strategy_id"] == info["selected_strategy_id"]
    assert validation["selection"]["n_candidates"] == 12
    assert validation["engine_comparison"]["matched"] is True
    assert int(db.scalar("SELECT COUNT(*) FROM validations")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'research_run'")) == 1
    assert result["research_experiment_id"] == db.scalar("SELECT experiment_id FROM experiments WHERE kind = 'research_run'")
    # Engine-level no-future-data check against the validator's own hashed slice.
    full_features = build_features(candles, timeframe="1h")
    assert frame_fingerprint(full_features.iloc[split_idx:]) == db.scalar(
        "SELECT dataset_hash FROM experiments WHERE experiment_id = ?", [validation["experiment_id"]]
    )

    # Fingerprints cover merged funding and sentiment inputs, not only prices/volumes.
    changed = full_features.copy()
    changed["funding_rate"] = changed["funding_rate"].fillna(0.0) + 0.0001
    assert frame_fingerprint(changed) != frame_fingerprint(full_features)
    changed_news = full_features.copy()
    changed_news["news_sentiment"] = changed_news["news_sentiment"].fillna(0.0) + 0.25
    assert frame_fingerprint(changed_news) != frame_fingerprint(full_features)


def test_failed_revalidation_revokes_a_previous_validated_status(db):
    gen = generate_and_register(Settings(), db, templates=["ma_cross"], seed=4)
    spec = next(
        s for s in build_candidates(templates=["ma_cross"], seed=4, max_candidates=gen["n_candidates"])
        if s.params["fast"] == 10 and s.params["slow"] == 50 and s.params["vol_cap"] is None
    )
    candles = _bars(760, seed=8, oscillating=True).drop(columns=["rv_720"])
    frame = build_features(candles, timeframe="1h")
    set_strategy_status(db, spec.strategy_id, "validated")
    strict_cfg = ValidationConfig(
        min_train_bars=300, min_holdout_bars=150, min_train_trades=1,
        min_oos_trades=1000,  # impossible bar count -> guaranteed gate failure
        min_oos_sharpe=0.5, max_oos_drawdown=0.20,
    )
    result = validate_strategy(
        db, frame=frame, spec=spec, symbol="BTC/USDT", exchange="okx", timeframe="1h",
        vconfig=strict_cfg, n_candidates=gen["n_candidates"],
        selection={"mode": "unit-test", "selected_strategy_id": spec.strategy_id},
    )
    assert result["passed"] is False
    status = db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [spec.strategy_id])
    assert status == "not_validated"
    assert int(db.scalar("SELECT COUNT(*) FROM validations WHERE strategy_id = ? AND passed = FALSE", [spec.strategy_id])) == 1
