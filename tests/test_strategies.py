"""Causal feature and strategy-generation tests."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from crypto_desk.config import Settings
from crypto_desk.strategies.features import FEATURE_COLUMNS, build_features
from crypto_desk.strategies.generator import build_candidates, generate_and_register
from crypto_desk.strategies.registry import get_spec, load_specs, set_strategy_status
from crypto_desk.strategies.specs import StrategySpec
from crypto_desk.strategies.templates import (
    TEMPLATE_GRIDS,
    describe_template,
    generate_signals,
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


def test_feature_columns_complete_and_bounded():
    candles, funding, buckets = synthetic_inputs(900)
    df = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    for col in FEATURE_COLUMNS + ["ts", "open", "high", "low", "close", "volume"]:
        assert col in df.columns
    assert df["ts"].is_monotonic_increasing
    rsi = df["rsi_14"].dropna()
    assert ((rsi >= 0) & (rsi <= 100)).all()
    assert (df["atr_14"].dropna() > 0).all()
    assert (df["rv_720"].dropna() >= 0).all()
    # Funding and bucket features are merged once history exists.
    assert df["funding_rate"].notna().sum() > 700
    assert df["news_sentiment"].notna().sum() > 700


def test_features_have_no_lookahead_prefix_equals_full():
    candles, funding, buckets = synthetic_inputs(1000)
    full = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    k = 640
    prefix = build_features(
        candles.iloc[:k],
        timeframe="1h",
        funding=funding[funding["ts"] <= candles["ts"].iloc[k - 1] + H],
        sentiment_buckets=buckets[buckets["bucket_end_ts"] <= candles["ts"].iloc[k - 1] + H],
    )
    for col in FEATURE_COLUMNS:
        a = full[col].iloc[:k].to_numpy(dtype=float)
        b = prefix[col].to_numpy(dtype=float)
        assert np.allclose(a, b, equal_nan=True), f"feature changed when future rows were removed: {col}"

    # Mutating future prices cannot change past features.
    mutated = candles.copy()
    mutated.loc[mutated.index >= k, ["open", "high", "low", "close"]] *= 3.0
    mutated.loc[mutated.index >= k, "volume"] *= 50.0
    altered = build_features(mutated, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    for col in FEATURE_COLUMNS:
        a = altered[col].iloc[:k].to_numpy(dtype=float)
        b = full[col].iloc[:k].to_numpy(dtype=float)
        assert np.allclose(a, b, equal_nan=True), f"future mutation leaked into {col}"


def test_donchian_channel_excludes_current_bar():
    candles, _, _ = synthetic_inputs(60)
    df = build_features(candles, timeframe="1h")
    i = 40
    # Channel at bar i must equal max/min of prior 24 bars, not include bar i.
    assert df.loc[i, "donchian_high_24"] == pytest.approx(candles["high"].iloc[i - 24:i].max())
    assert df.loc[i, "donchian_low_24"] == pytest.approx(candles["low"].iloc[i - 24:i].min())
    assert df.loc[i, "donchian_high_24"] < df.loc[i, "high"] + 1e9


def test_news_bucket_is_visible_only_at_or_after_bucket_end():
    ts = [BASE + i * H for i in range(4)]
    candles = pd.DataFrame(
        {"ts": ts, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 10.0}
    )
    buckets = pd.DataFrame(
        [{"bucket_ts": BASE, "bucket_end_ts": BASE + 2 * H, "n_articles": 5, "mean_sentiment": 0.8}]
    )
    df = build_features(candles, timeframe="1h", sentiment_buckets=buckets)
    # Bar 0 closes at BASE+1h, before bucket end: must not see it.
    assert np.isnan(df.loc[0, "news_sentiment"]) and df.loc[0, "news_count"] == 0
    # Bar 1 closes at BASE+2h, exactly at bucket end: visible from here onward.
    assert df.loc[1, "news_sentiment"] == pytest.approx(0.8)
    assert df.loc[1, "news_count"] == 5
    assert df.loc[3, "news_sentiment"] == pytest.approx(0.8)


def test_features_work_without_optional_inputs():
    candles, _, _ = synthetic_inputs(30)
    df = build_features(candles.drop(columns=["quote_volume"]), timeframe="1h")
    assert df["funding_rate"].isna().all()
    assert (df["news_count"] == 0).all()
    assert df["volume_z_24"].notna().sum() > 0


def test_generator_is_deterministic_unique_and_bounded():
    a = build_candidates(seed=42)
    b = build_candidates(seed=42)
    assert [s.strategy_id for s in a] == [s.strategy_id for s in b]
    assert len(a) == len({s.strategy_id for s in a}) == 52
    assert all(s.name and s.spec_hash for s in a)
    counts = {t: sum(1 for s in a if s.template == t) for t in TEMPLATE_GRIDS}
    assert counts == {
        "ma_cross": 12,
        "donchian_breakout": 12,
        "rsi_mean_reversion": 8,
        "volume_breakout": 8,
        "funding_contrarian": 8,
        "sentiment_momentum": 4,
    }
    assert all(int(s.params["fast"]) < int(s.params["slow"]) for s in a if s.template == "ma_cross")
    assert len(build_candidates(max_candidates=5)) == 5
    assert {s.template for s in build_candidates(templates=["ma_cross"], max_candidates=3)} == {"ma_cross"}
    with pytest.raises(ValueError, match="Unknown templates"):
        build_candidates(templates=["does_not_exist"])
    # Same template + params always gives the same ID, even with different key order.
    s1 = StrategySpec("rsi_mean_reversion", {"rsi_period": 7, "entry_rsi": 25, "exit_rsi": 60, "trend_window": 100})
    s2 = StrategySpec("rsi_mean_reversion", {"trend_window": 100, "exit_rsi": 60, "entry_rsi": 25, "rsi_period": 7})
    assert s1.strategy_id == s2.strategy_id
    assert describe_template(s1).startswith("Buy when RSI(7)")


def test_all_templates_signal_causally_and_are_binary():
    candles, funding, buckets = synthetic_inputs(900)
    features = build_features(candles, timeframe="1h", funding=funding, sentiment_buckets=buckets)
    k = 500
    for template in TEMPLATE_GRIDS:
        spec = next(s for s in build_candidates(seed=1) if s.template == template)
        full_sig = generate_signals(features, spec)
        prefix_sig = generate_signals(features.iloc[:k].copy(), spec)
        assert len(full_sig) == len(features)
        assert set(full_sig.unique()).issubset({0.0, 1.0})
        assert np.array_equal(prefix_sig.to_numpy(), full_sig.iloc[:k].to_numpy()), template


def test_signal_state_machine_entry_exit_and_hold():
    rsi_frame = pd.DataFrame(
        {
            "close": [110.0, 112.0, 111.0, 113.0],
            "rsi_7": [20.0, 50.0, 65.0, 20.0],
            "sma_100": [100.0, 100.0, 100.0, 100.0],
        }
    )
    spec = StrategySpec("rsi_mean_reversion", {"rsi_period": 7, "entry_rsi": 25, "exit_rsi": 60, "trend_window": 100})
    sig = generate_signals(rsi_frame, spec)
    # Entry decided at bar 0 close (executed next open by engine); exit decided at bar 2 close;
    # a fresh oversold reading at bar 3 close can decide a new entry.
    assert sig.tolist() == [1.0, 1.0, 0.0, 1.0]

    vol_frame = pd.DataFrame(
        {
            "close": [110.0, 112.0, 111.0, 113.0, 114.0],
            "volume_z_24": [3.5, 0.0, 0.0, 0.0, 3.5],
            "mom_4": [0.05, 0.0, 0.0, 0.0, 0.05],
            "sma_200": [100.0] * 5,
        }
    )
    vspec = StrategySpec(
        "volume_breakout",
        {"volume_window": 24, "z_threshold": 2.0, "hold_bars": 2, "momentum_window": 4, "trend_window": 200},
    )
    vsig = generate_signals(vol_frame, vspec)
    assert vsig.tolist() == [1.0, 1.0, 0.0, 0.0, 1.0]


def test_generate_and_register_is_append_only_and_preserves_status(db):
    settings = Settings()
    first = generate_and_register(settings, db, seed=7)
    assert first["n_candidates"] == 52
    assert int(db.scalar("SELECT COUNT(*) FROM strategies")) == 52
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'generation'")) == 1
    chosen = first["strategy_ids"][0]
    set_strategy_status(db, chosen, "validated")
    second = generate_and_register(settings, db, seed=7)
    assert second["experiment_id"] != first["experiment_id"]
    assert int(db.scalar("SELECT COUNT(*) FROM strategies")) == 52
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'generation'")) == 2
    assert db.scalar("SELECT status FROM strategies WHERE strategy_id = ?", [chosen]) == "validated"
    spec = get_spec(db, chosen)
    assert spec.strategy_id == chosen
    assert len(load_specs(db)) == 52
    assert len(load_specs(db, status="validated")) == 1
