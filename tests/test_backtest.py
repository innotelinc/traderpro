"""Backtest mechanics: timing, no look-ahead, costs, risk overlay, metrics, storage."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from crypto_desk.backtest.costs import execution_price, round_trip_cost_fraction, slippage_bps_for
from crypto_desk.backtest.engine import run_backtest
from crypto_desk.backtest.metrics import compute_metrics
from crypto_desk.backtest.store import (
    latest_backtest_for_experiment,
    load_equity_curve,
    load_trades,
    record_backtest,
)
from crypto_desk.config import CostConfig
from crypto_desk.risk.policy import RiskPolicy

H = 3_600_000
BASE = 1_790_000_000_000
ZERO_COST = CostConfig(fee_bps=0.0, slippage_bps=0.0, impact_coeff_bps=0.0, max_impact_bps=0.0)
FULL_INVEST = RiskPolicy(
    max_symbol_weight=1.0,
    max_gross_exposure=1.0,
    min_cash_weight=0.0,
    target_annual_vol=0.8,
    vol_fallback=0.8,
    max_order_notional_pct=1.0,
    max_drawdown=0.9,
    max_daily_loss=0.9,
)


def bars(opens, closes=None, volumes=None, highs=None, lows=None):
    n = len(opens)
    closes = closes or opens
    highs = highs or [max(o, c) * 1.001 for o, c in zip(opens, closes)]
    lows = lows or [min(o, c) * 0.999 for o, c in zip(opens, closes)]
    volumes = volumes or [1_000_000.0] * n
    return pd.DataFrame(
        {
            "ts": [BASE + i * H for i in range(n)],
            "open": [float(x) for x in opens],
            "high": [float(x) for x in highs],
            "low": [float(x) for x in lows],
            "close": [float(x) for x in closes],
            "volume": [float(x) for x in volumes],
            "quote_volume": [float(c) * float(v) for c, v in zip(closes, volumes)],
        }
    )


def test_signal_executes_next_open_not_same_close():
    df = bars([100, 110, 120, 130, 140], closes=[100, 115, 125, 135, 145])
    signal = pd.Series([1.0, 0.0, 0.0, 0.0, 0.0])
    costs = CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=0.0, max_impact_bps=0.0)
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs, policy=FULL_INVEST)
    curve = res.equity_curve
    # Bar 0 close only plans the trade: no position and unchanged equity.
    assert curve.loc[0, "position_qty"] == 0.0
    assert curve.loc[0, "equity"] == pytest.approx(1.0)
    assert curve.loc[0, "target_weight"] == pytest.approx(1.0)  # decided for the next bar
    # Bar 1 open buys; bar 2 open sells because signal at bar 1 close was 0.
    assert curve.loc[1, "position_qty"] > 0.0
    assert curve.loc[2, "position_qty"] == 0.0
    trade = res.trades[0]
    assert trade["status"] == "closed"
    assert trade["entry_ts"] == int(df.loc[1, "ts"])
    assert trade["exit_ts"] == int(df.loc[2, "ts"])
    assert trade["entry_price"] == pytest.approx(110.0 * (1 + 5 / 10_000))
    assert trade["exit_price"] == pytest.approx(120.0 * (1 - 5 / 10_000))
    assert trade["exit_reason"] == "signal_exit"
    assert res.metrics["trades_closed"] == 1
    assert res.metrics["fees_paid"] > 0 and res.metrics["slippage_paid"] > 0


def test_equity_curve_prefix_is_unchanged_by_future_bars_or_future_signals():
    rng = np.random.default_rng(4)
    closes = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 30)))
    opens = np.r_[closes[0], closes[:-1]]
    df = bars(opens.tolist(), closes.tolist())
    signal = pd.Series((np.arange(30) % 4 < 3).astype(float))
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h")
    k = 15
    mutated_df = df.copy()
    mutated_df.loc[k:, ["open", "high", "low", "close"]] *= 5.0
    mutated_signal = signal.copy()
    mutated_signal.iloc[k:] = 1.0 - mutated_signal.iloc[k:]
    altered = run_backtest(mutated_df, mutated_signal, symbol="BTC/USDT", exchange="okx", timeframe="1h")
    for col in ("equity", "cash", "position_qty", "exposure", "target_weight", "benchmark"):
        assert np.allclose(res.equity_curve[col].iloc[:k], altered.equity_curve[col].iloc[:k]), col
    # Signals after the cut cannot change results up to the cut.
    prefix = run_backtest(df.iloc[:k].copy(), signal.iloc[:k].copy(), symbol="BTC/USDT", exchange="okx", timeframe="1h")
    assert np.allclose(res.equity_curve["equity"].iloc[:k], prefix.equity_curve["equity"])


def test_round_trip_costs_reduce_flat_price_equity():
    df = bars([100.0] * 5)
    signal = pd.Series([1.0, 1.0, 0.0, 0.0, 0.0])
    costs = CostConfig(fee_bps=15.0, slippage_bps=5.0, impact_coeff_bps=0.0, max_impact_bps=0.0)
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs, policy=FULL_INVEST)
    assert res.metrics["total_return"] < 0
    assert res.metrics["final_equity"] < 1.0
    assert res.metrics["trades_closed"] == 1
    assert res.metrics["fees_paid"] > 0 and res.metrics["slippage_paid"] > 0
    assert res.metrics["cash"] if "cash" in res.metrics else True
    assert (res.equity_curve["cash"] >= -1e-12).all()
    assert (res.equity_curve["equity"] > 0).all()
    # After exit the portfolio is fully in cash again.
    assert res.equity_curve.iloc[-1]["position_qty"] == 0.0
    assert res.equity_curve.iloc[-1]["cash"] == pytest.approx(res.equity_curve.iloc[-1]["equity"])
    # Approximate total drag is at least a full round trip of fees+slippage (~0.4%).
    assert res.metrics["total_return"] < -0.003
    assert res.metrics["total_return"] > -0.006


def test_risk_overlay_forces_exit_and_latches_kill_switch():
    df = bars([100, 100, 100, 91, 81], closes=[100, 100, 90, 81, 81])
    signal = pd.Series([1.0] * 5)
    policy = RiskPolicy(
        max_symbol_weight=0.25,
        max_gross_exposure=0.75,
        min_cash_weight=0.20,
        target_annual_vol=0.20,
        max_drawdown=0.02,
        max_daily_loss=0.50,
        max_order_notional_pct=0.25,
        vol_fallback=0.80,
    )
    costs = CostConfig(fee_bps=0.0, slippage_bps=0.0, impact_coeff_bps=0.0, max_impact_bps=0.0)
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs, policy=policy)
    assert res.metrics["extra"]["risk_halted"] is True
    assert res.equity_curve.loc[1, "position_qty"] > 0
    # At bar 2 close the drawdown breach flattens for bar 3 open, before the alpha exit would.
    assert res.equity_curve.loc[2, "target_weight"] == 0.0
    assert res.equity_curve.loc[3, "position_qty"] == 0.0
    assert res.equity_curve.loc[4, "position_qty"] == 0.0
    assert res.trades[0]["exit_reason"] == "risk_exit"
    assert res.trades[0]["exit_ts"] == int(df.loc[3, "ts"])
    assert res.metrics["max_drawdown"] <= 0.05
    # Without the risk overlay (drawdown limit 90%) the alpha signal stays invested after the drop.
    relaxed = run_backtest(
        df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs,
        policy=RiskPolicy(
            max_symbol_weight=0.25, max_gross_exposure=0.75, min_cash_weight=0.20,
            target_annual_vol=0.20, max_drawdown=0.90, max_daily_loss=0.90,
            max_order_notional_pct=0.25, vol_fallback=0.80,
        ),
    )
    assert relaxed.metrics["extra"]["risk_halted"] is False
    assert relaxed.equity_curve.iloc[-1]["position_qty"] > 0
    assert relaxed.trades[-1]["status"] == "open"


def test_cost_model_impact_uses_prior_volume_and_formula():
    costs = CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=25.0, max_impact_bps=100.0)
    # No volume information: only base slippage.
    assert slippage_bps_for(1_000.0, None, costs) == 5.0
    # Participation 0.1: 5 + 25*sqrt(0.1)
    assert slippage_bps_for(1_000.0, 10_000.0, costs) == pytest.approx(5.0 + 25.0 * math.sqrt(0.1))
    capped = CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=25.0, max_impact_bps=10.0)
    assert slippage_bps_for(10_000.0, 10_000.0, capped) == pytest.approx(15.0)
    buy = execution_price(100.0, "buy", 10.0, None, CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=0.0))
    assert buy.fill_price == pytest.approx(100.05)
    assert buy.fee == pytest.approx(10 * 100.05 * 0.001)
    assert buy.slippage_cost == pytest.approx(10 * 0.05)
    sell = execution_price(100.0, "sell", 10.0, None, CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=0.0))
    assert sell.fill_price == pytest.approx(99.95)
    with pytest.raises(ValueError):
        execution_price(100.0, "hold", 1.0, None, costs)
    assert round_trip_cost_fraction(CostConfig(fee_bps=10.0, slippage_bps=0.0, impact_coeff_bps=0.0)) == pytest.approx(0.001999, abs=1e-6)


def test_backtest_uses_previous_bar_volume_for_impact():
    # Bar 0 has tiny dollar volume; bar 1 huge dollar volume. Buying at bar 1 open must use bar 0.
    df = bars([100.0, 100.0, 100.0], volumes=[0.01, 1_000_000.0, 1_000_000.0])
    signal = pd.Series([1.0, 1.0, 0.0])
    costs = CostConfig(fee_bps=0.0, slippage_bps=0.0, impact_coeff_bps=150.0, max_impact_bps=100.0)
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs, policy=FULL_INVEST)
    entry = res.trades[0]["entry_price"]
    # order notional ~1 vs bar-0 quote volume 1 -> participation ~1 -> capped 100 bps impact.
    assert entry == pytest.approx(100.0 * (1 + 100 / 10_000), abs=0.02)
    # The exit at bar 2 uses bar 1 volume (100M), so impact is negligible: ~100*(1-0.0025).
    exit_px = res.trades[0]["exit_price"]
    assert exit_px == pytest.approx(100.0, abs=0.02)


def test_rebalance_tolerance_prevents_dust_trading():
    df = bars([100.0] * 8)
    signal = pd.Series([1.0] * 8)
    costs = CostConfig(fee_bps=10.0, slippage_bps=5.0, impact_coeff_bps=0.0, max_impact_bps=0.0)
    res = run_backtest(
        df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=costs,
        policy=FULL_INVEST, rebalance_tolerance=0.01,
    )
    # Only one buy should happen; the residual cash dust is below tolerance and is not traded.
    buys = [t for t in res.trades if t["status"] in {"open", "closed"}]
    assert len(buys) == 1
    assert res.metrics["trades_closed"] == 0
    assert res.metrics["turnover"] < 1.01
    assert res.equity_curve["position_qty"].iloc[1] > 0
    assert res.equity_curve["position_qty"].nunique() == 2  # zero then constant quantity


def test_flat_signal_and_empty_guards():
    df = bars([100, 105, 110, 120])
    res = run_backtest(df, pd.Series([0.0] * 4), symbol="BTC/USDT", exchange="okx", timeframe="1h", costs=ZERO_COST)
    assert res.metrics["trades_closed"] == 0 and res.metrics["exposure"] == 0.0
    assert res.metrics["final_equity"] == pytest.approx(1.0)
    assert res.metrics["total_return"] == 0.0
    assert res.metrics["benchmark_return"] == pytest.approx(120 / 100 - 1)
    with pytest.raises(ValueError):
        run_backtest(pd.DataFrame(), pd.Series([1.0]), symbol="BTC/USDT", exchange="okx", timeframe="1h")
    with pytest.raises(ValueError):
        run_backtest(df, pd.Series([0.0] * 3), symbol="BTC/USDT", exchange="okx", timeframe="1h")


def test_metrics_are_computed_from_curve_and_closed_trades():
    curve = pd.DataFrame(
        {
            "ts": [0, 1, 2, 3],
            "equity": [1.0, 1.1, 1.05, 1.2],
            "exposure": [0.0, 0.5, 0.5, 0.0],
            "benchmark": [1.0, 1.0, 1.0, 1.0],
        }
    )
    trades = [
        {"status": "closed", "pnl": 0.10},
        {"status": "closed", "pnl": -0.04},
        {"status": "open", "pnl": 0.50},
    ]
    m = compute_metrics(
        curve, trades, periods_per_year=3.0, initial_equity=1.0,
        fees_paid=0.01, slippage_paid=0.02, traded_notional=1.5,
    )
    assert m["total_return"] == pytest.approx(0.2)
    assert m["cagr"] == pytest.approx(1.2 ** (3.0 / 3) - 1.0)
    r = np.diff(curve["equity"].to_numpy()) / curve["equity"].to_numpy()[:-1]
    assert m["sharpe"] == pytest.approx(np.mean(r) / np.std(r, ddof=1) * math.sqrt(3.0))
    assert m["max_drawdown"] == pytest.approx(1.0 - 1.05 / 1.1)
    assert m["trades_closed"] == 2 and m["hit_rate"] == pytest.approx(0.5)
    assert m["profit_factor"] == pytest.approx(0.10 / 0.04)
    assert m["exposure"] == pytest.approx(0.25)
    assert m["turnover"] == pytest.approx(1.5 / np.mean(curve["equity"]))
    assert m["benchmark_return"] == 0.0
    only_wins = compute_metrics(
        curve, [{"status": "closed", "pnl": 0.1}], periods_per_year=3.0, initial_equity=1.0,
        fees_paid=0.0, slippage_paid=0.0, traded_notional=0.0,
    )
    assert only_wins["profit_factor"] is None
    single = compute_metrics(
        curve.iloc[:1], [], periods_per_year=3.0, initial_equity=1.0,
        fees_paid=0.0, slippage_paid=0.0, traded_notional=0.0,
    )
    assert single["sharpe"] == 0.0 and single["total_return"] == 0.0 and single["max_drawdown"] == 0.0


def test_record_backtest_is_append_only_and_persists_curves_and_trades(db):
    df = bars([100, 100, 105, 107, 110])
    signal = pd.Series([1.0, 1.0, 0.0, 0.0, 0.0])
    res = run_backtest(df, signal, symbol="BTC/USDT", exchange="okx", timeframe="1h")
    exp1 = record_backtest(db, res, experiment_kind="backtest", strategy_id="strat_x", config={"note": "first"}, dataset_hash="abc")
    exp2 = record_backtest(db, res, experiment_kind="backtest", strategy_id="strat_x", config={"note": "second"}, dataset_hash="abc")
    assert exp1 != exp2
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'backtest'")) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM backtest_results")) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM equity_curves")) == 5 * 2
    assert int(db.scalar("SELECT COUNT(*) FROM trades")) == 1 * 2
    row = latest_backtest_for_experiment(db, exp1)
    assert row["strategy_id"] == "strat_x" and row["dataset_hash"] == "abc"
    assert row["total_return"] == pytest.approx(res.metrics["total_return"])
    assert row["trades_closed"] == 1
    curve = load_equity_curve(db, exp1)
    trades = load_trades(db, exp1)
    assert len(curve) == 5 and len(trades) == 1
    assert trades.iloc[0]["status"] == "closed" and trades.iloc[0]["exit_reason"] == "signal_exit"
    exp_row = db.query("SELECT config_json, status FROM experiments WHERE experiment_id = ?", [exp1]).iloc[0]
    assert exp_row["status"] == "completed" and '"note": "first"' in exp_row["config_json"]
