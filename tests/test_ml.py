"""Optional ML signal tests: causality, holdout-only training, gates, paper eligibility."""

from __future__ import annotations

import json
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from crypto_desk.config import Settings
from crypto_desk.db import CANDLE_COLUMNS
from crypto_desk.datasets import frame_fingerprint, load_feature_frame
from crypto_desk.paper.trader import PaperTrader, latest_passed_validation
from crypto_desk.research import run_research
from crypto_desk.reports.daily import generate_daily_report
from crypto_desk.strategies.features import build_features
from crypto_desk.strategies.generator import build_candidates, generate_and_register
from crypto_desk.strategies.ml import (
    CODE_VERSION,
    ML_FEATURES,
    ML_TEMPLATE_FIXED,
    fit_ml_model,
    holdout_signals,
    load_ml_model,
    ml_feature_frame,
    predict_ml_signals,
    probabilities_to_target,
    save_ml_model,
    train_signals,
)
from crypto_desk.strategies.registry import get_spec
from crypto_desk.strategies.specs import ML_TEMPLATE, StrategySpec, strategy_family
from crypto_desk.utils import json_dumps, new_id, utc_now_ms
from crypto_desk.validation.validator import (
    VALIDATION_COLUMNS,
    _refresh_strategy_status,
    validate_strategy,
)

H = 3_600_000
BASE = 1_790_000_000_000


def synthetic_inputs(n=1000, seed=21):
    rng = np.random.default_rng(seed)
    ts = [BASE + i * H for i in range(n)]
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0002, 0.006, n)))
    high = close * (1 + rng.uniform(0.001, 0.01, n))
    low = close * (1 - rng.uniform(0.001, 0.01, n))
    volume = rng.lognormal(mean=3.0, sigma=0.5, size=n)
    candles = pd.DataFrame(
        {
            "ts": ts,
            "open": np.r_[close[0], close[:-1]],
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "quote_volume": volume * close,
        }
    )
    ft = [BASE - 3 * 8 * H + i * 8 * H for i in range(n // 4)]
    funding = pd.DataFrame({"ts": ft, "rate": rng.normal(0.00005, 0.0001, len(ft))})
    bt = [BASE + i * H for i in range(n)]
    buckets = pd.DataFrame(
        {
            "bucket_ts": bt,
            "bucket_end_ts": [t + H for t in bt],
            "n_articles": 3,
            "mean_sentiment": rng.uniform(-0.6, 0.6, n),
        }
    )
    return candles, funding, buckets


def _ml_spec(*, horizon=12, threshold=0.50) -> StrategySpec:
    fixed = dict(ML_TEMPLATE_FIXED[ML_TEMPLATE])
    fixed.update({"horizon": horizon, "prob_threshold": threshold})
    return StrategySpec(ML_TEMPLATE, fixed)


def test_ml_candidates_are_optional_and_rules_remain_baseline():
    rules = build_candidates(seed=42)
    with_ml = build_candidates(seed=42, include_ml=True)
    assert len(rules) == 52 and all(strategy_family(s.template) == "rule" for s in rules)
    assert len(with_ml) == 53
    ml = [s for s in with_ml if s.template == ML_TEMPLATE]
    assert len(ml) == 1
    assert all(strategy_family(s.template) == "ml" for s in ml)
    assert {s.params["horizon"] for s in ml} == {12}
    assert {s.params["prob_threshold"] for s in ml} == {0.50}
    assert all(float(s.params["l2"]) == 10.0 for s in ml)
    assert all(float(s.params["cost_hurdle_bps"]) == 50.0 for s in ml)
    assert all(int(s.params["min_train_bars"]) == 300 for s in ml)
    rule_ids = {s.strategy_id for s in rules}
    assert len(rule_ids | {s.strategy_id for s in ml}) == 53
    explicit = build_candidates(templates=[ML_TEMPLATE], seed=42)
    assert len(explicit) == 1
    mixed = build_candidates(templates=["ma_cross"], include_ml=True, seed=42)
    assert len(mixed) == 13


def test_ml_feature_frame_is_causal_on_prefix():
    candles, funding, buckets = synthetic_inputs(900)
    features = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    k = 620
    full = ml_feature_frame(features)
    prefix = ml_feature_frame(features.iloc[:k].reset_index(drop=True))
    assert list(full.columns) == list(ML_FEATURES)
    for col in ML_FEATURES:
        assert np.allclose(
            full[col].iloc[:k].to_numpy(dtype=float), prefix[col].to_numpy(dtype=float), equal_nan=True
        ), col


def test_ml_train_signals_prefix_invariant_and_future_mutation_safe():
    candles, funding, buckets = synthetic_inputs(900)
    features = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    spec = _ml_spec()
    full_sig = train_signals(features, spec)
    assert len(full_sig) == len(features)
    assert set(full_sig.unique()).issubset({0.0, 1.0})
    k = 620
    prefix_sig = train_signals(features.iloc[:k].reset_index(drop=True), spec)
    assert np.array_equal(prefix_sig.to_numpy(), full_sig.iloc[:k].to_numpy())

    mutated = features.copy()
    mutated.loc[mutated.index >= k, ["open", "high", "low", "close"]] *= 4.0
    mutated.loc[mutated.index >= k, ["ret_1", "mom_4", "mom_12", "rsi_14", "rv_168"]] = 0.123
    mutated.loc[mutated.index >= k, "news_sentiment"] = 0.99
    altered_sig = train_signals(mutated, spec)
    assert np.array_equal(altered_sig.iloc[:k].to_numpy(), full_sig.iloc[:k].to_numpy())


def test_probabilities_to_target_holds_for_horizon_without_churn():
    proba = np.array([0.1, 0.9, 0.95, 0.2, 0.2, 0.9, 0.1, 0.1, 0.1, 0.1, 0.1])
    target = probabilities_to_target(proba, 0.5, 3)
    assert target.tolist() == [0.0, 1.0, 1.0, 1.0, 0.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0]


def test_ml_holdout_fits_only_on_train_and_is_frozen_before_holdout():
    candles, funding, buckets = synthetic_inputs(900)
    features = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    spec = _ml_spec()
    train = features.iloc[:630].reset_index(drop=True)
    holdout = features.iloc[630:].reset_index(drop=True)
    model = fit_ml_model(train, spec)
    holdout_first_ts = int(holdout["ts"].iloc[0])
    assert model.trained_end_ts < model.label_end_ts <= holdout_first_ts
    assert model.label_end_ts == holdout_first_ts
    assert model.trained_end_ts <= int(train["ts"].iloc[-1])
    assert model.n_train_bars == len(train)
    # Labels must end before the fit boundary: last training row has no label.
    assert model.hyperparams["horizon"] == 12
    assert model.hyperparams["hold_bars"] == 12
    assert model.hyperparams["cost_hurdle_bps"] == 50.0

    sig_a, model_a = holdout_signals(train, holdout, spec)
    sig_b, model_b = holdout_signals(train, holdout, spec)
    assert model_a == model_b == model
    assert sig_a.equals(sig_b)
    assert len(sig_a) == len(holdout)
    expected = predict_ml_signals(holdout, model, 0.50)
    assert sig_a.equals(expected)

    # Changing the holdout rows cannot change the fitted model (it never sees them).
    mutated_holdout = holdout.copy()
    mutated_holdout.loc[:, ["open", "high", "low", "close"]] *= 7.0
    mutated_holdout.loc[:, "ret_1"] = -0.5
    _, model_c = holdout_signals(train, mutated_holdout, spec)
    assert model_c == model


def test_ml_validator_stores_artifact_and_uses_same_gates_as_rules(db):
    settings = Settings()
    candles, funding, buckets = synthetic_inputs(900)
    features = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    gen_ml = generate_and_register(settings, db, templates=[ML_TEMPLATE], seed=1)
    ml_spec = build_candidates(templates=[ML_TEMPLATE], seed=1)[0]
    assert ml_spec.strategy_id in gen_ml["strategy_ids"]
    ml_result = validate_strategy(
        db, frame=features, spec=ml_spec, symbol="BTC/USDT", exchange="okx", timeframe="1h",
        vconfig=settings.validation, n_candidates=1,
        selection={"mode": "train_select_family", "family": "ml", "selected_strategy_id": ml_spec.strategy_id},
    )
    rule_spec = next(s for s in build_candidates(templates=["ma_cross"], seed=1))
    rule_result = validate_strategy(
        db, frame=features, spec=rule_spec, symbol="ETH/USDT", exchange="okx", timeframe="1h",
        vconfig=settings.validation, n_candidates=52,
        selection={"mode": "train_select_family", "family": "rule", "selected_strategy_id": rule_spec.strategy_id},
    )
    assert [g["name"] for g in ml_result["gates"]] == [g["name"] for g in rule_result["gates"]]
    assert ml_result["passed"] == all(g["passed"] for g in ml_result["gates"])
    assert ml_result["family"] == "ml" and rule_result["family"] == "rule"
    assert ml_result["split_ts"] == rule_result["split_ts"]

    model_id = ml_result["ml_model_id"]
    assert model_id is not None and ml_result["ml_error"] is None
    row = db.query("SELECT * FROM ml_models WHERE model_id = ?", [model_id]).iloc[0]
    assert int(row["trained_end_ts"]) < int(row["label_end_ts"]) <= int(row["split_ts"])
    assert int(row["split_ts"]) == ml_result["split_ts"]
    assert row["strategy_id"] == ml_spec.strategy_id
    assert row["code_version"] == CODE_VERSION
    train_slice = features[features["ts"] < ml_result["split_ts"]].reset_index(drop=True)
    assert row["dataset_hash"] == frame_fingerprint(train_slice)
    artifact = load_ml_model(db, model_id)
    assert artifact["model"].weights == load_ml_model(db, model_id)["model"].weights
    exp_row = db.query("SELECT * FROM experiments WHERE experiment_id = ?", [ml_result["experiment_id"]]).iloc[0]
    assert json.loads(exp_row["config_json"])["ml_model_id"] == model_id

    val_row = db.query("SELECT * FROM validations WHERE validation_id = ?", [ml_result["validation_id"]]).iloc[0]
    metrics = json.loads(val_row["metrics_json"])
    assert metrics["ml_model_id"] == model_id
    assert metrics["ml"]["trained_end_ts"] == int(row["trained_end_ts"])
    assert "coefficients" in metrics["ml"]
    assert metrics["ml"]["hyperparams"]["cost_hurdle_bps"] == 50.0
    assert metrics["ml"]["hyperparams"]["hold_bars"] == 12
    assert metrics["ml_error"] is None

    status = db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [ml_spec.strategy_id])
    assert status == ("validated" if ml_result["passed"] else "not_validated")
    # Rule candidates remain at their own registry state; ML validation cannot validate rules.
    rule_status = db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [rule_spec.strategy_id])
    assert rule_status in {None, "candidate"}


def test_ml_research_keeps_rule_baseline_and_validates_both_families(tmp_path, db):
    settings = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports", symbols=("BTC/USDT",)
    )
    settings.ensure_dirs()
    candles, _, _ = synthetic_inputs(1000, seed=21)
    raw = candles.copy()
    raw["exchange"] = "okx"
    raw["symbol"] = "BTC/USDT"
    raw["timeframe"] = "1h"
    raw["trades"] = None
    raw["fetched_at"] = BASE
    db.upsert_df("candles", raw[CANDLE_COLUMNS], CANDLE_COLUMNS)

    result = run_research(
        settings, db, symbols=("BTC/USDT",), templates=["ma_cross", ML_TEMPLATE], seed=7, include_ml=True
    )
    assert result["include_ml"] is True
    assert result["summary"]["n_candidates"] == 13
    assert result["generation"]["templates"] == {"ma_cross": 12, ML_TEMPLATE: 1}
    families = [v["family"] for v in result["validations"]]
    assert len(families) == 2 and set(families) == {"rule", "ml"}
    assert set(result["symbols"]["BTC/USDT"]["families"]) == {"rule", "ml"}
    assert result["validations"][0]["split_ts"] == result["validations"][1]["split_ts"]
    assert result["validations"][0]["experiment_id"] != result["validations"][1]["experiment_id"]
    gate_sets = [[g["name"] for g in v["gates"]] for v in result["validations"]]
    assert gate_sets[0] == gate_sets[1]
    for v in result["validations"]:
        assert v["passed"] == all(g["passed"] for g in v["gates"])
        if v["family"] == "ml":
            assert v["ml_model_id"] is not None
    # Every train simulation is recorded, and ML training config declares walk-forward mode.
    train_exps = db.query("SELECT * FROM experiments WHERE kind = 'train_selection'").to_dict(orient="records")
    assert len(train_exps) == 13
    ml_cfgs = [json.loads(e["config_json"]) for e in train_exps if json.loads(e["config_json"]).get("family") == "ml"]
    assert len(ml_cfgs) == 1
    assert all(c["signal_mode"] == "walk_forward_train_only" for c in ml_cfgs)

    report = generate_daily_report(settings, db)
    md = report["markdown"]
    assert "Family" in md
    assert "Rule templates are the baseline" in md
    assert "Rule" in md
    assert "ml_" in md or ML_TEMPLATE in md or "ML" in md


class FakeMarket:
    def __init__(self, prices, *, ts_override=None):
        self.prices = prices
        self.ts_override = ts_override

    def snapshot_ticker(self, symbol, now_ms=None):
        bid, ask, last = self.prices[symbol]
        return {
            "exchange": "okx", "symbol": symbol, "ts": int(self.ts_override or now_ms),
            "bid": float(bid), "ask": float(ask), "last": float(last),
            "base_volume": 1000.0, "quote_volume": 100_000.0, "fetched_at": int(now_ms),
        }

    def close(self):
        pass


def _ml_paper_setup(tmp_path, db):
    settings = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-ml",
    )
    settings.ensure_dirs()
    candles, _, _ = synthetic_inputs(900)
    raw = candles.copy()
    raw["exchange"] = "okx"
    raw["symbol"] = "BTC/USDT"
    raw["timeframe"] = "1h"
    raw["trades"] = None
    raw["fetched_at"] = BASE
    db.upsert_df("candles", raw[CANDLE_COLUMNS], CANDLE_COLUMNS)
    frame = load_feature_frame(db, settings, symbol="BTC/USDT")
    gen = generate_and_register(settings, db, templates=[ML_TEMPLATE], seed=3)
    spec = _ml_spec()
    assert spec.strategy_id in gen["strategy_ids"]
    split_idx = 630
    split_ts = int(frame["ts"].iloc[split_idx])
    model = fit_ml_model(frame.iloc[:split_idx].reset_index(drop=True), spec)
    model_id = save_ml_model(
        db, model=model, spec=spec, symbol="BTC/USDT", exchange="okx", timeframe="1h",
        split_ts=split_ts, dataset_hash="test",
    )
    validation_id = new_id("val")
    db.insert_rows(
        "validations", VALIDATION_COLUMNS,
        [{
            "validation_id": validation_id, "experiment_id": new_id("exp"),
            "strategy_id": spec.strategy_id, "symbol": "BTC/USDT", "exchange": "okx",
            "timeframe": "1h", "split_ts": split_ts, "train_start_ts": int(frame["ts"].iloc[0]),
            "train_end_ts": int(frame["ts"].iloc[split_idx - 1]), "holdout_start_ts": split_ts,
            "holdout_end_ts": int(frame["ts"].iloc[-1]), "n_candidates": 1, "passed": True,
            "gates_json": json_dumps([{"name": "min_oos_trades", "passed": True}]),
            "metrics_json": json_dumps({"holdout": {"sharpe": 1.5}, "ml_model_id": model_id}),
            "selection_json": "{}", "created_at": utc_now_ms(),
        }],
    )
    db.execute("UPDATE strategies SET status = 'validated' WHERE strategy_id = ?", [spec.strategy_id])
    last = frame.iloc[-1]
    last_ts = int(last["ts"])
    now0 = last_ts + H + 5 * 60_000
    close = float(last["close"])
    prices = {"BTC/USDT": (close * 0.9995, close * 1.0005, close)}
    return settings, spec, frame, model, model_id, validation_id, now0, prices


def test_ml_paper_uses_frozen_artifact_and_matches_model_signal(tmp_path, db):
    settings, spec, frame, model, model_id, validation_id, now0, prices = _ml_paper_setup(tmp_path, db)
    validation = latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h")
    assert validation is not None and validation["validation_id"] == validation_id
    expected = float(predict_ml_signals(frame, model, float(spec.params["prob_threshold"])).iloc[-1])

    summary = PaperTrader(settings, db, market_client=FakeMarket(prices)).step(now_ms=now0)
    assert summary["status"] == "ok"
    detail = summary["signals"]["BTC/USDT"]
    assert detail["strategy_id"] == spec.strategy_id
    assert detail["validation_id"] == validation_id
    assert detail["ml_model_id"] == model_id
    assert detail["signal"] == expected
    assert detail.get("error") is None
    if expected >= 0.5:
        assert len(summary["fills"]) == 1 and summary["fills"][0]["side"] == "buy"
        assert summary["desired_weights"]["BTC/USDT"] == 1.0
    else:
        assert summary["fills"] == [] and summary["desired_weights"]["BTC/USDT"] == 0.0
    # Stored model artifact is unchanged by paper evaluation (no retraining on live rows).
    artifact = load_ml_model(db, model_id)
    assert artifact["model"] == model
    assert artifact["model"].trained_end_ts < int(frame["ts"].iloc[-1])


def test_ml_paper_blocks_when_artifact_missing_mismatched_or_not_before_latest_bar(tmp_path, db):
    settings, spec, frame, model, model_id, validation_id, now0, prices = _ml_paper_setup(tmp_path, db)
    client = FakeMarket(prices)

    # Artifact scope mismatch: model is for another symbol, so it must not be used.
    db.execute("UPDATE ml_models SET symbol = 'ETH/USDT' WHERE model_id = ?", [model_id])
    blocked = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = blocked["signals"]["BTC/USDT"]
    assert detail["strategy_id"] == spec.strategy_id
    assert detail["signal"] == 0.0
    assert "missing or mismatched ML model artifact" in detail["error"]
    assert blocked["fills"] == [] and blocked["orders"] == []
    assert blocked["new_entries_allowed"] is False
    assert any("bar age" in r for r in blocked["reasons"])

    # Training window reaching the latest bar must be rejected (no recent-bar in-sample use).
    db.execute("UPDATE ml_models SET symbol = 'BTC/USDT' WHERE model_id = ?", [model_id])
    last_ts = int(frame["ts"].iloc[-1])
    db.execute("UPDATE ml_models SET trained_end_ts = ?, label_end_ts = ? WHERE model_id = ?", [last_ts, last_ts, model_id])
    stale = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = stale["signals"]["BTC/USDT"]
    assert detail["signal"] == 0.0
    assert "not strictly before the latest bar" in detail["error"]
    assert stale["fills"] == [] and stale["orders"] == []

    # Missing artifact is blocked too rather than silently running an unfitted strategy.
    db.execute("DELETE FROM ml_models WHERE model_id = ?", [model_id])
    missing = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = missing["signals"]["BTC/USDT"]
    assert detail["signal"] == 0.0
    assert "missing or mismatched ML model artifact" in detail["error"]
    assert missing["fills"] == [] and missing["orders"] == []


def test_ml_paper_blocks_tampered_or_unbound_ml_artifact(tmp_path, db):
    settings, spec, frame, model, model_id, validation_id, now0, prices = _ml_paper_setup(tmp_path, db)
    client = FakeMarket(prices)
    original = db.query("SELECT * FROM ml_models WHERE model_id = ?", [model_id]).iloc[0]

    # A different feature/code version must not be applied silently.
    db.execute("UPDATE ml_models SET code_version = 'old' WHERE model_id = ?", [model_id])
    blocked = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = blocked["signals"]["BTC/USDT"]
    assert detail["signal"] == 0.0
    assert "missing or mismatched ML model artifact" in detail["error"]
    assert blocked["fills"] == [] and blocked["orders"] == []

    # Malformed persisted weights are rejected before prediction.
    db.execute(
        "UPDATE ml_models SET code_version = ?, weights_json = ? WHERE model_id = ?",
        [original["code_version"], json.dumps([0.0]), model_id],
    )
    malformed = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = malformed["signals"]["BTC/USDT"]
    assert detail["signal"] == 0.0
    assert "missing or mismatched ML model artifact" in detail["error"]
    assert malformed["fills"] == [] and malformed["orders"] == []

    # Hyperparameters that do not match the selected strategy are rejected.
    db.execute(
        "UPDATE ml_models SET weights_json = ? WHERE model_id = ?",
        [original["weights_json"], model_id],
    )
    for key, bad_value in (
        ("cost_hurdle_bps", 500.0),
        ("hold_bars", 1),
        ("l2", 1.0),
        ("label_rule", "close[i+horizon] > open[i+1]"),
    ):
        hyper = json.loads(original["hyperparams_json"])
        hyper[key] = bad_value
        db.execute(
            "UPDATE ml_models SET hyperparams_json = ? WHERE model_id = ?",
            [json.dumps(hyper), model_id],
        )
        hyper_blocked = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
        detail = hyper_blocked["signals"]["BTC/USDT"]
        assert detail["signal"] == 0.0, key
        assert "missing or mismatched ML model artifact" in detail["error"], key
        assert hyper_blocked["fills"] == [] and hyper_blocked["orders"] == [], key
    db.execute(
        "UPDATE ml_models SET hyperparams_json = ? WHERE model_id = ?",
        [original["hyperparams_json"], model_id],
    )

    # A validation without a model id must not fall back to an older stored artifact.
    val_row = db.query("SELECT * FROM validations WHERE validation_id = ?", [validation_id]).iloc[0]
    metrics = json.loads(val_row["metrics_json"])
    metrics["ml_model_id"] = None
    db.execute(
        "UPDATE validations SET metrics_json = ? WHERE validation_id = ?",
        [json.dumps(metrics), validation_id],
    )
    unbound = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    detail = unbound["signals"]["BTC/USDT"]
    assert detail["signal"] == 0.0
    assert "missing or mismatched ML model artifact" in detail["error"]
    assert unbound["fills"] == [] and unbound["orders"] == []


def test_shared_strategy_keeps_passing_symbol_eligible_when_other_symbol_fails(db):
    gen = generate_and_register(Settings(), db, templates=[ML_TEMPLATE], seed=3)
    spec = _ml_spec()
    assert spec.strategy_id in gen["strategy_ids"]
    base = {
        "exchange": "okx", "timeframe": "1h", "split_ts": 2, "train_start_ts": 0,
        "train_end_ts": 1, "holdout_start_ts": 2, "holdout_end_ts": 3, "n_candidates": 1,
        "gates_json": "[]", "metrics_json": json_dumps({"holdout": {"sharpe": 1.5}}),
        "selection_json": "{}", "strategy_id": spec.strategy_id,
    }
    rows = [
        {
            **base, "validation_id": new_id("val"), "experiment_id": new_id("exp"),
            "symbol": "BTC/USDT", "passed": True, "created_at": 10,
        },
        {
            **base, "validation_id": new_id("val"), "experiment_id": new_id("exp"),
            "symbol": "SOL/USDT", "passed": False, "created_at": 20,
        },
    ]
    db.insert_rows("validations", VALIDATION_COLUMNS, rows)
    assert _refresh_strategy_status(db, spec.strategy_id) == "validated"
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is not None
    assert latest_passed_validation(db, "SOL/USDT", exchange="okx", timeframe="1h") is None
    # A newer failed validation in the BTC scope revokes the last passing scope.
    failed_btc = {
        **rows[0], "validation_id": new_id("val"), "experiment_id": new_id("exp"),
        "passed": False, "created_at": 30,
    }
    db.insert_rows("validations", VALIDATION_COLUMNS, [failed_btc])
    assert _refresh_strategy_status(db, spec.strategy_id) == "not_validated"
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is None


def test_ml_paper_revoked_when_latest_validation_fails(tmp_path, db):
    settings, spec, frame, model, model_id, validation_id, now0, prices = _ml_paper_setup(tmp_path, db)
    old = db.query("SELECT * FROM validations WHERE validation_id = ?", [validation_id]).iloc[0]
    failed = {col: old[col] for col in VALIDATION_COLUMNS}
    failed.update({
        "validation_id": new_id("val"), "experiment_id": new_id("exp"), "passed": False,
        "created_at": int(old["created_at"]) + 1000,
    })
    db.insert_rows("validations", VALIDATION_COLUMNS, [failed])
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is None
    summary = PaperTrader(settings, db, market_client=FakeMarket(prices)).step(now_ms=now0)
    assert summary["signals"]["BTC/USDT"]["strategy_id"] is None
    assert summary["fills"] == [] and summary["orders"] == []
