"""Independent risk controls: sizing, limits, circuit breakers, freshness, persistence."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_desk.risk.manager import RiskManager, persist_decision, persist_risk_event
from crypto_desk.risk.metrics import concentration, historical_var_cvar, portfolio_volatility
from crypto_desk.risk.policy import RiskPolicy, RiskRequest

RISK_DIR = Path(__file__).resolve().parents[1] / "src" / "crypto_desk" / "risk"


def _req(**kwargs):
    base = dict(ts_ms=1_797_900_000_000, equity=100.0, day_key="2026-12-21")
    base.update(kwargs)
    return RiskRequest(**base)


def test_volatility_targeting_per_symbol_cap_and_cash_buffer():
    p = RiskPolicy(
        max_symbol_weight=0.30,
        max_gross_exposure=0.80,
        min_cash_weight=0.20,
        target_annual_vol=0.20,
        max_order_notional_pct=0.50,
    )
    m = RiskManager(p, initial_equity=100.0)
    req = _req(
        equity=100.0,
        desired_weights={"BTC": 1.0, "ETH": 1.0},
        volatilities={"BTC": 0.5, "ETH": 0.8},
    )
    d = m.evaluate(req)
    assert d.approved and d.new_entries_allowed and not d.halted
    # per-asset budget = 0.20 / sqrt(2); BTC = .1414/.5 = .2828; ETH = .1414/.8 = .1768
    assert d.approved_weights["BTC"] == pytest.approx(0.20 / np.sqrt(2) / 0.5, abs=1e-9)
    assert d.approved_weights["ETH"] == pytest.approx(0.20 / np.sqrt(2) / 0.8, abs=1e-9)
    assert sum(d.approved_weights.values()) <= 0.80 + 1e-9
    assert 1.0 - sum(d.approved_weights.values()) >= 0.20 - 1e-9
    checks = {c["name"]: c["passed"] for c in d.checks}
    assert all(checks.values())

    single = RiskManager(
        RiskPolicy(max_symbol_weight=0.25, max_order_notional_pct=0.25), initial_equity=100.0
    ).evaluate(_req(desired_weights={"BTC": 1.0}, volatilities={"BTC": 0.4}))
    assert single.approved_weights["BTC"] == pytest.approx(0.25)


def test_gross_scaling_fallback_vol_and_order_ramp():
    p = RiskPolicy(
        max_symbol_weight=0.60,
        max_gross_exposure=0.90,
        min_cash_weight=0.10,
        target_annual_vol=0.40,
        max_order_notional_pct=0.20,
        vol_fallback=0.8,
    )
    m = RiskManager(p, initial_equity=100.0)
    # Two assets each want min(.60, .4/sqrt(2)/.2=1.414)=.60 -> gross 1.2 > .90 -> scaled to .45 each.
    # Ramp cap .20 allows only .20 each on the first step.
    d1 = m.evaluate(
        _req(desired_weights={"BTC": 1.0, "ETH": 1.0}, volatilities={"BTC": 0.2, "ETH": 0.2})
    )
    assert d1.approved_weights == pytest.approx({"BTC": 0.20, "ETH": 0.20})
    d2 = m.evaluate(
        _req(
            equity=100.0,
            desired_weights={"BTC": 1.0, "ETH": 1.0},
            volatilities={"BTC": 0.2, "ETH": 0.2},
            current_weights=d1.approved_weights,
        )
    )
    assert d2.approved_weights == pytest.approx({"BTC": 0.40, "ETH": 0.40})
    assert sum(d2.approved_weights.values()) <= 0.90 + 1e-9
    # Missing volatility uses the conservative fallback 0.8.
    d3 = RiskManager(
        RiskPolicy(max_symbol_weight=0.60, max_order_notional_pct=0.60, target_annual_vol=0.40),
        initial_equity=100.0,
    ).evaluate(_req(desired_weights={"SOL": 1.0}, volatilities={}))
    assert d3.approved_weights["SOL"] == pytest.approx(0.40 / 0.8)
    # Reductions are never delayed by the entry ramp cap.
    d4 = m.evaluate(
        _req(
            equity=100.0,
            desired_weights={"BTC": 0.0, "ETH": 0.0},
            current_weights={"BTC": 0.40, "ETH": 0.40},
        )
    )
    assert d4.approved_weights == {"BTC": 0.0, "ETH": 0.0}


def test_drawdown_kill_switch_latches_even_after_recovery():
    p = RiskPolicy(max_drawdown=0.15, max_daily_loss=0.50, target_annual_vol=0.40)
    m = RiskManager(p, initial_equity=100.0)
    m.evaluate(_req(equity=100.0, desired_weights={"BTC": 0.0}))
    breach = m.evaluate(
        _req(equity=84.0, current_weights={"BTC": 0.25}, desired_weights={"BTC": 1.0}, volatilities={"BTC": 0.4})
    )
    assert breach.halted and not breach.new_entries_allowed and breach.approved
    assert breach.approved_weights == {"BTC": 0.0}
    assert any("max drawdown" in r for r in breach.reasons)
    checks = {c["name"]: c["passed"] for c in breach.checks}
    assert checks["drawdown_limit"] is False and checks["kill_switch"] is False

    later = m.evaluate(
        _req(
            ts_ms=1_797_986_400_000,
            equity=99.0,
            day_key="2026-12-22",
            current_weights={"BTC": 0.0},
            desired_weights={"BTC": 1.0},
            volatilities={"BTC": 0.4},
        )
    )
    assert later.halted and not later.new_entries_allowed
    assert later.approved_weights == {"BTC": 0.0}
    assert later.state.halted and "max drawdown" in (later.state.halt_reason or "")
    assert later.state.peak_equity == 100.0


def test_daily_loss_limit_flattens_then_resets_next_day():
    p = RiskPolicy(max_drawdown=0.20, max_daily_loss=0.03, max_symbol_weight=0.25, target_annual_vol=0.20)
    m = RiskManager(p, initial_equity=100.0)
    m.evaluate(_req(equity=100.0, desired_weights={"BTC": 0.0}))
    breach = m.evaluate(
        _req(
            equity=96.5,
            day_key="2026-12-21",
            current_weights={"BTC": 0.25},
            desired_weights={"BTC": 1.0},
            volatilities={"BTC": 0.4},
        )
    )
    assert not breach.halted and not breach.new_entries_allowed and breach.approved
    assert breach.approved_weights == {"BTC": 0.0}
    assert any("daily loss" in r for r in breach.reasons)
    checks = {c["name"]: c["passed"] for c in breach.checks}
    assert checks["daily_loss_limit"] is False and checks["drawdown_limit"] is True

    next_day = m.evaluate(
        _req(
            ts_ms=1_797_986_400_000,
            equity=97.0,
            day_key="2026-12-22",
            current_weights={"BTC": 0.0},
            desired_weights={"BTC": 1.0},
            volatilities={"BTC": 0.4},
        )
    )
    assert not next_day.halted and next_day.new_entries_allowed
    assert next_day.approved_weights["BTC"] == pytest.approx(0.25)
    assert next_day.state.day_start_equity == 97.0


def test_stale_or_future_data_blocks_all_orders():
    p = RiskPolicy(max_quote_age_seconds=120.0, max_bar_age_seconds=5400.0)
    base = dict(
        current_weights={"BTC": 0.25},
        desired_weights={"BTC": 1.0},
        volatilities={"BTC": 0.4},
    )
    stale_quote = RiskManager(p, initial_equity=100.0).evaluate(_req(quote_age_seconds=121.0, **base))
    assert not stale_quote.approved and not stale_quote.new_entries_allowed
    assert stale_quote.approved_weights == {"BTC": 0.25}
    assert any("quote age" in r for r in stale_quote.reasons)
    assert {c["name"]: c["passed"] for c in stale_quote.checks}["data_freshness"] is False

    stale_bar = RiskManager(p, initial_equity=100.0).evaluate(_req(bar_age_seconds=5401.0, **base))
    assert not stale_bar.approved and stale_bar.approved_weights == {"BTC": 0.25}

    future = RiskManager(p, initial_equity=100.0).evaluate(_req(quote_age_seconds=-1.0, **base))
    assert not future.approved

    edge = RiskManager(p, initial_equity=100.0).evaluate(
        _req(quote_age_seconds=120.0, bar_age_seconds=5400.0, **base)
    )
    assert edge.approved and edge.new_entries_allowed
    assert edge.approved_weights["BTC"] == 0.25  # increase capped at .25 (default order cap)


def test_invalid_equity_and_desired_weight_sanitization():
    m = RiskManager(RiskPolicy(), initial_equity=100.0)
    bad = m.evaluate(_req(equity=0.0, desired_weights={"BTC": 1.0}))
    assert not bad.approved and bad.approved_weights == {}
    assert bad.state.peak_equity == 100.0
    edged = RiskManager(RiskPolicy(max_order_notional_pct=1.0), initial_equity=100.0).evaluate(
        _req(desired_weights={"BTC": 9.0, "ETH": -5.0}, volatilities={"BTC": 1.0, "ETH": 1.0})
    )
    assert edged.approved_weights["BTC"] <= 0.25 + 1e-9
    assert edged.approved_weights["ETH"] == 0.0
    assert sum(edged.approved_weights.values()) <= 0.75 + 1e-9


def test_risk_package_is_independent_of_alpha_and_execution():
    forbidden = ("strategies", "backtest", "paper", "safety", "ccxt", "validation")
    for path in sorted(RISK_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                for word in forbidden:
                    assert word not in name, f"{path.name} imports {name}"


def test_persistence_and_risk_metrics(db):
    d = RiskManager(RiskPolicy(), initial_equity=100.0).evaluate(
        _req(desired_weights={"BTC": 1.0}, volatilities={"BTC": 0.4})
    )
    did = persist_decision(db, d, source="paper", account_id="paper-main")
    row = db.query("SELECT * FROM risk_decisions WHERE decision_id = ?", [did]).iloc[0]
    assert bool(row["approved"]) is True and bool(row["halted"]) is False
    assert json.loads(row["approved_weights_json"])["BTC"] == pytest.approx(0.25)
    assert {c["name"] for c in json.loads(row["checks_json"])} >= {"drawdown_limit", "data_freshness"}
    ev = persist_risk_event(db, event_type="test", severity="info", message="hello", account_id="paper-main")
    assert db.scalar("SELECT event_id FROM risk_events WHERE event_id = ?", [ev]) == ev

    returns = np.linspace(-0.10, 0.10, 101)
    vc = historical_var_cvar(pd.Series(returns), confidence=0.95)
    q = float(np.quantile(returns, 0.05))
    assert vc["var"] == pytest.approx(-q)
    assert vc["cvar"] == pytest.approx(-float(returns[returns <= q].mean()))
    assert historical_var_cvar([]) == {"var": None, "cvar": None}

    corr = pd.DataFrame([[1.0, 0.5], [0.5, 1.0]], index=["BTC", "ETH"], columns=["BTC", "ETH"])
    vol = portfolio_volatility({"BTC": 0.5, "ETH": 0.5}, {"BTC": 0.6, "ETH": 0.4}, corr)
    assert vol == pytest.approx(np.sqrt(0.19))
    vol_zero = portfolio_volatility({"BTC": 0.5, "ETH": 0.5}, {"BTC": 0.6, "ETH": 0.4})
    assert vol_zero == pytest.approx(np.sqrt(0.13))
    assert portfolio_volatility({}, {}) == 0.0
    conc = concentration({"BTC": 0.6, "ETH": 0.4})
    assert conc["gross"] == pytest.approx(1.0) and conc["max_weight"] == pytest.approx(0.6)
    assert conc["hhi"] == pytest.approx(0.52)
