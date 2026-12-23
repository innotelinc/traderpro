"""Offline tests for walk-forward research promotion, live reconciliation, option affordability, and live limits."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from crypto_desk.config import Settings
from crypto_desk.paper.trader import PaperTrader, latest_passed_validation
from crypto_desk.strategies.generator import build_candidates, generate_and_register
from crypto_desk.strategies.registry import get_spec
from crypto_desk.strategies.templates import generate_signals
from crypto_desk.terminal import automation, live, live_analysis, live_sync
from crypto_desk.terminal.research_lab import run_research_lab
from crypto_desk.terminal.research_promotion import promote_research_model
from crypto_desk.utils import json_dumps, new_id, utc_now_ms
from crypto_desk.validation.validator import VALIDATION_COLUMNS
from terminal_fakes import FakeProviders, bars

from test_paper import FakeMarket, _insert_bars
from test_public_live import FakePublicTransport, UnknownOutcomeTransport, _env, SECRET


class TrendProviders(FakeProviders):
    def crypto_candles(self, symbol: str, timeframe: str = "1h") -> list[dict]:
        self.candle_calls.append((str(symbol), str(timeframe)))
        return bars(240, step=0.004)


def _settings(tmp_path, **overrides) -> Settings:
    base = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), timeframe="1h", paper_account_id="paper-ops",
    )
    settings = replace(base, **overrides)
    settings.ensure_dirs()
    return settings


def test_research_lab_walk_forward_fees_slippage_and_gates():
    providers = TrendProviders()
    result = run_research_lab(providers, "BTC/USDT", "crypto", "1h", fee_bps=10, slippage_bps=5)
    assert result["fee_bps"] == pytest.approx(10.0) and result["slippage_bps"] == pytest.approx(5.0)
    assert result["cost_bps"] == pytest.approx(15.0)
    wf = result["walk_forward"]
    assert wf["n_folds"] >= 1 and wf["fee_bps"] == pytest.approx(10.0)
    for model in [*result["models"], result["rl"]]:
        assert model["walk_forward"]["n_folds"] == wf["n_folds"]
        assert model["gates"] and all("passed" in g for g in model["gates"])
        assert "fee_bps" in model["walk_forward"] or model["name"] == "tabular_q_learning"
        if model["name"] == "constant_baseline":
            assert model["eligible_for_promotion"] is False
        if model["name"] == "logistic_regression":
            assert model["eligible_for_promotion"] is True
    zero = run_research_lab(providers, "BTC/USDT", "crypto", "1h", fee_bps=0, slippage_bps=0)
    paid = run_research_lab(providers, "BTC/USDT", "crypto", "1h", fee_bps=100, slippage_bps=50)
    logistic_zero = next(m for m in zero["models"] if m["name"] == "logistic_regression")
    logistic_paid = next(m for m in paid["models"] if m["name"] == "logistic_regression")
    assert logistic_paid["fees_paid_pct"] > 0 and logistic_paid["slippage_paid_pct"] > 0
    assert logistic_paid["strategy_return"] <= logistic_zero["strategy_return"]
    assert logistic_paid["walk_forward"]["strategy_return"] <= next(
        m for m in zero["models"] if m["name"] == "logistic_regression"
    )["walk_forward"]["strategy_return"]
    with pytest.raises(ValueError):
        run_research_lab(providers, "BTC/USDT", "crypto", "1h", fee_bps=-1)


def test_research_promotion_creates_paper_strategy_and_capped_rule(tmp_path, db):
    settings = _settings(tmp_path)
    providers = TrendProviders()
    result = promote_research_model(settings, db, providers, {
        "symbol": "BTC/USDT", "asset_class": "crypto", "timeframe": "1h",
        "model": "logistic_regression", "fee_bps": 10, "slippage_bps": 5,
    })
    assert result["status"] == "promoted" and result["paper_only"] is True and result["live_orders"] is False
    assert result["paper_ready"] is True and result["rule_enabled"] is True
    assert result["exchange"] == settings.exchange and result["timeframe"] == "1h"
    strategy = db.query("SELECT * FROM strategies WHERE strategy_id = ?", [result["strategy"]["strategy_id"]]).iloc[0]
    assert strategy["template"] == "research_lab" and strategy["status"] == "validated"
    spec = get_spec(db, result["strategy"]["strategy_id"])
    assert spec.params["model"] == "logistic_regression" and spec.params["fee_bps"] == 10.0
    signal_frame = __import__("pandas").DataFrame({"close": [float(b["close"]) for b in bars(240)]})
    signals = generate_signals(signal_frame, spec)
    assert len(signals) == 240 and set(signals.unique()) <= {0.0, 1.0} and float(signals.iloc[-1]) == 1.0
    validation = latest_passed_validation(db, "BTC/USDT", exchange=settings.exchange, timeframe="1h")
    assert validation is not None and validation["strategy_id"] == result["strategy"]["strategy_id"]
    rule = result["rule"]
    assert rule["kind"] == "paper_cycle" and rule["enabled"] is True
    assert rule["conditions"]["source_strategy_id"] == result["strategy"]["strategy_id"]
    assert rule["conditions"]["paper_max_order_notional"] == 250.0
    assert rule["conditions"]["paper_max_orders_per_run"] == 1
    assert rule["conditions"]["paper_max_orders_per_day"] == 2
    assert rule["conditions"]["live_orders"] is False
    assert int(db.scalar("SELECT COUNT(*) FROM execution_audit") or 0) == 0

    again = promote_research_model(settings, db, providers, {
        "symbol": "BTC/USDT", "asset_class": "crypto", "timeframe": "1h",
        "model": "logistic_regression",
    })
    assert again["already_promoted"] is True
    assert again["strategy"]["strategy_id"] == result["strategy"]["strategy_id"]
    assert again["rule"]["rule_id"] == rule["rule_id"]

    with pytest.raises(ValueError, match="holdout and walk-forward gates"):
        promote_research_model(settings, db, providers, {
            "symbol": "BTC/USDT", "asset_class": "crypto", "timeframe": "1h", "model": "constant_baseline",
        })
    with pytest.raises(ValueError, match="holdout and walk-forward gates"):
        promote_research_model(settings, db, providers, {
            "symbol": "BTC/USDT", "asset_class": "crypto", "timeframe": "1h", "model": "tabular_q_learning",
        })
    stock = promote_research_model(settings, db, providers, {
        "symbol": "AAPL", "asset_class": "stock", "timeframe": "1h", "model": "logistic_regression",
    })
    assert stock["paper_ready"] is False and stock["dormant"] is True
    assert stock["rule_enabled"] is False and stock["rule"]["enabled"] is False
    assert "stock/ETF" in (stock["paper_ready_reason"] or "")
    assert stock["rule"]["conditions"]["paper_max_orders_per_day"] == 2
    assert stock["live_orders"] is False


def test_promoted_rule_binds_strategy_and_enforces_paper_caps(tmp_path, db, monkeypatch):
    settings = _settings(tmp_path)
    providers = TrendProviders()
    promoted = promote_research_model(settings, db, providers, {
        "symbol": "BTC/USDT", "asset_class": "crypto", "timeframe": "1h",
        "model": "logistic_regression",
    })
    strategy_id = promoted["strategy"]["strategy_id"]
    raw_bars = bars(240, step=0.004)
    start_ts = int(raw_bars[0]["ts"])
    closes = [float(b["close"]) for b in raw_bars]
    _insert_bars(db, closes, start_ts)
    now0 = start_ts + len(closes) * 3_600_000 + 5 * 60_000

    # Add a competing validated strategy with a higher holdout Sharpe. An unbound paper
    # cycle would prefer it; the promoted rule must stay bound to its own strategy.
    generate_and_register(settings, db, templates=["ma_cross"], seed=1)
    competitor = build_candidates(templates=["ma_cross"], seed=1)[0]
    db.insert_rows(
        "validations", VALIDATION_COLUMNS,
        [{
            "validation_id": new_id("val"), "experiment_id": new_id("exp"),
            "strategy_id": competitor.strategy_id, "symbol": "BTC/USDT", "exchange": settings.exchange,
            "timeframe": "1h", "split_ts": start_ts, "train_start_ts": start_ts, "train_end_ts": start_ts,
            "holdout_start_ts": start_ts, "holdout_end_ts": int(raw_bars[-1]["ts"]), "n_candidates": 1,
            "passed": True, "gates_json": json_dumps([]),
            "metrics_json": json_dumps({"holdout": {"sharpe": 99.0}}), "selection_json": "{}",
            "created_at": utc_now_ms() + 10,
        }],
    )
    db.execute("UPDATE strategies SET status = 'validated' WHERE strategy_id = ?", [competitor.strategy_id])

    last_close = closes[-1]
    client = FakeMarket({"BTC/USDT": (last_close * 0.9995, last_close * 1.0005, last_close)}, ts_override=now0)
    trader = PaperTrader(settings, db, market_client=client)
    blocked_step = trader.step(now_ms=now0, strategy_id=strategy_id, max_orders_per_day=0)
    detail = blocked_step["signals"]["BTC/USDT"]
    assert detail["strategy_id"] == strategy_id and detail["validation_id"] == promoted["validation_id"]
    assert detail["signal"] == 1.0 and blocked_step["fills"] == []
    assert any(o.get("reason") == "max_orders_per_day_cap" for o in blocked_step["orders"])

    filled = trader.step(
        now_ms=now0 + 60_000, strategy_id=strategy_id, max_orders_per_day=1,
        max_orders_per_run=1, max_order_notional=250.0,
    )
    assert filled["signals"]["BTC/USDT"]["strategy_id"] == strategy_id
    assert len(filled["fills"]) == 1
    fill = filled["fills"][0]
    assert fill["quantity"] * fill["fill_price"] <= 250.0 + 1e-6
    order_strategy = db.scalar(
        "SELECT strategy_id FROM paper_orders WHERE status = 'filled' ORDER BY ts DESC LIMIT 1"
    )
    assert order_strategy == strategy_id

    # _run_paper must pass the bound strategy and daily cap into PaperTrader.step.
    captured: dict = {}

    class FakeTrader:
        def __init__(self, *args, **kwargs):
            pass

        def step(self, **kwargs):
            captured.update(kwargs)
            return {"status": "ok", "fills": [], "orders": [], "equity": 1.0, "cash": 1.0,
                    "halted": False, "ts": 1, "reasons": []}

        def close(self):
            pass

    monkeypatch.setattr(automation, "PaperTrader", FakeTrader)
    status, _summary, details = automation._run_paper(settings, db, promoted["rule"], None)
    assert status == "ok"
    assert captured["strategy_id"] == strategy_id
    assert captured["max_orders_per_day"] == 2
    assert captured["max_orders_per_run"] == 1 and captured["max_order_notional"] == 250.0
    assert details["source_strategy_id"] == strategy_id and details["live_orders"] is False


class PortfolioOrdersTransport(FakePublicTransport):
    """Fake Public.com transport with open order, fill, and mutable cash/position state."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_account = False
        self.cash = 2500.0
        self.orders = [
            {
                "orderId": "ord-open-1", "clientOrderId": "client-open-1",
                "instrument": {"symbol": "AAPL", "type": "EQUITY"},
                "orderSide": "BUY", "orderType": "LIMIT", "status": "NEW",
                "quantity": "1", "limitPrice": "190.00", "createdAt": "2026-12-23T12:00:00Z",
            },
            {
                "orderId": "ord-fill-1", "clientOrderId": "client-fill-1",
                "instrument": {"symbol": "MSFT", "type": "EQUITY"},
                "orderSide": "BUY", "orderType": "LIMIT", "status": "FILLED",
                "quantity": "1", "filledQuantity": "1", "averagePrice": "400.00",
                "createdAt": "2026-12-23T11:00:00Z", "filledAt": "2026-12-23T11:00:05Z",
            },
        ]

    def __call__(self, method, url, payload, headers):
        if self.fail_account and method == "GET" and url.endswith("/portfolio/v2"):
            self.calls.append((method, url, payload, headers))
            raise live.LiveOrderError("Public.com rejected the request (500): unavailable")
        data = super().__call__(method, url, payload, headers)
        if method == "GET" and url.endswith("/portfolio/v2"):
            data = dict(data)
            data["orders"] = list(self.orders)
            data["equity"] = [{"type": "CASH", "value": f"{self.cash:.2f}"}, {"type": "EQUITY", "value": "7500.00"}]
        return data


def test_public_reconciliation_read_only_snapshots_drift_and_stale(tmp_path, db):
    settings = _settings(tmp_path, live_sync_interval_seconds=60.0, live_sync_stale_seconds=120.0)
    transport = PortfolioOrdersTransport()
    gateway = live.PublicComGateway(env=_env(PUBLIC_ACCOUNT_ID="acct-broker"), transport=transport)
    now = 2_000_000_000_000
    view = live_sync.reconcile_live_account(settings, db, gateway, force=True, now_ms=now)
    assert view["read_only"] is True and view["status"] == "ok" and view["stale"] is False
    assert view["credential_ok"] is True and view["credential_health"]["ok"] is True
    assert view["cash"] == pytest.approx(2500.0)
    assert len(view["positions"]) == 1 and view["positions"][0]["symbol"] == "AAPL"
    assert view["open_orders_count"] == 1 and view["open_orders"][0]["order_id"] == "ord-open-1"
    assert len(view["fills"]) == 1 and view["fills"][0]["symbol"] == "MSFT"
    assert view["drift_warnings"] and any("not in the terminal audit trail" in w for w in view["drift_warnings"])
    # Read-only: no order POST was sent.
    assert not [c for c in transport.calls if c[0] == "POST" and c[1].endswith("/order")]
    assert int(db.scalar("SELECT COUNT(*) FROM live_sync_snapshots") or 0) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM live_order_events") or 0) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM live_checks WHERE ok = TRUE") or 0) == 1
    assert "acct-broker" not in repr(view) and SECRET not in repr(view)

    # Within the interval a non-forced call returns the stored view without another broker read.
    calls_before = len(transport.calls)
    cached = live_sync.reconcile_live_account(settings, db, gateway, force=False, now_ms=now + 10_000)
    assert cached["cached"] is True and len(transport.calls) == calls_before

    # Cash moves without a new fill or open-order change: cash drift warning.
    transport.cash = 2550.0
    second = live_sync.reconcile_live_account(settings, db, gateway, force=True, now_ms=now + 61_000)
    assert any("Cash drift" in w for w in second["drift_warnings"])
    assert second["cash"] == pytest.approx(2550.0)

    # Old successful sync becomes stale at read time.
    stale = live_sync.live_reconciliation_view(settings, db, now_ms=now + 61_000 + 130_000)
    assert stale["stale"] is True and stale["status"] == "stale"
    assert stale["stale_warning"] and "Stale live data" in stale["stale_warning"]
    assert any("Stale live data" in w for w in stale["warnings"])

    # Credential/broker failure is recorded; the last good snapshot remains visible with a warning.
    transport.fail_account = True
    failed = live_sync.reconcile_live_account(settings, db, gateway, force=True, now_ms=now + 200_000)
    assert failed["status"] == "failed" and failed["credential_ok"] is False
    assert any("Credential health warning" in w for w in failed["warnings"])
    assert failed["snapshot"] is not None and failed["cash"] == pytest.approx(2550.0)
    assert int(db.scalar("SELECT COUNT(*) FROM live_checks WHERE ok = FALSE") or 0) == 1


def test_reconciliation_not_configured_is_read_only_and_does_not_crash(tmp_path, db):
    settings = _settings(tmp_path)
    view = live_sync.reconcile_live_account(settings, db, None, force=False)
    assert view["read_only"] is True and view["status"] == "not_configured"
    assert view["ok"] is False and view["warnings"]
    assert "not configured" in (view["error"] or "").lower() or view["credential_health"]["ok"] is False
    stored = live_sync.live_reconciliation_view(settings, db)
    assert stored["read_only"] is True and stored["status"] == "not_configured"


def test_option_contract_affordability_premium_breakeven_max_loss_expiry():
    account = {
        "equity": 20.0, "cash": 20.0, "buying_power": 20.0, "currency": "USD",
        "options_trading_level": "LEVEL_3", "status": "active", "account_type": "BROKERAGE",
    }
    readiness = {
        "submit_unlocked": True, "armed": False, "configured": True, "verified_with_credentials": True,
        "credential_test": {"checked_at": "2026-12-23T12:00:00Z", "ok": True},
    }
    exp_ms = int(datetime(2027, 1, 15, tzinfo=timezone.utc).timestamp() * 1000)
    contracts = [
        {"contract": "AAPL270115C00105000", "underlying": "AAPL", "side": "call", "strike": 105.0,
         "expiration": exp_ms, "dte": 23, "bid": 0.14, "ask": 0.15, "mid": 0.145},
        {"contract": "AAPL270115P00095000", "underlying": "AAPL", "side": "put", "strike": 95.0,
         "expiration": exp_ms, "dte": 23, "bid": 0.10, "ask": 0.12, "mid": 0.11},
        {"contract": "AAPL270115C00100000", "underlying": "AAPL", "side": "call", "strike": 100.0,
         "expiration": exp_ms, "dte": 23, "bid": 2.55, "ask": 2.60, "mid": 2.575},
        {"contract": "BTC-USD-OPT-1", "underlying": "BTC-USD", "side": "call", "strike": 100000.0,
         "expiration": exp_ms, "dte": 23, "bid": 0.10, "ask": 0.12, "mid": 0.11},
    ]
    result = live_analysis.analyze_live_account(
        account, readiness=readiness, option_contracts=contracts, max_notional=5000.0, options_max_loss=15.0,
    )
    basis = result["basis"]
    assert basis["option_premium_budget_per_share"] == pytest.approx(0.15)
    assert basis["options_budget"] == pytest.approx(15.0)
    rows = {r["contract"]: r for r in result["option_contracts"]}
    call = rows["AAPL270115C00105000"]
    assert call["fits"] is True and call["contracts_affordable"] == 1
    assert call["premium_per_share"] == pytest.approx(0.15) and call["premium_per_contract"] == pytest.approx(15.0)
    assert call["breakeven"] == pytest.approx(105.15)
    assert call["max_loss"] == pytest.approx(15.0) and call["max_loss_per_contract"] == pytest.approx(15.0)
    assert call["expiration"] == "2027-01-15" and call["dte"] == 23
    assert call["live_ticket_eligible"] is True and call["defined_risk"] is True
    put = rows["AAPL270115P00095000"]
    assert put["fits"] is True and put["contracts_affordable"] == 1  # $12 <= $15 defined-risk cap
    assert put["breakeven"] == pytest.approx(94.88)
    expensive = rows["AAPL270115C00100000"]
    assert expensive["fits"] is False and expensive["contracts_affordable"] == 0
    assert "12.0x" not in expensive["reason"] and "17.3x usable budget" in expensive["reason"]
    crypto_row = rows["BTC-USD-OPT-1"]
    assert crypto_row["live_ticket_eligible"] is False and crypto_row["fits"] is False
    assert crypto_row["suggested_contracts"] == 0 and crypto_row["max_loss"] == 0.0
    assert "informational only" in crypto_row["reason"]
    assert result["n_option_contracts"] == 4 and result["n_option_fitting"] == 2
    assert all(r["live_ticket_eligible"] for r in result["option_contracts"] if r["fits"])
    notes = " ".join(result["notes"])
    assert "single-leg option contract(s) fit" in notes

    # Larger usable budget (buying power $20, cap $100): $15 and $12 still fit 1 each; $260 does not.
    roomier = live_analysis.analyze_live_account(
        account, readiness=readiness, option_contracts=contracts, max_notional=100.0, options_max_loss=100.0,
    )
    room_rows = {r["contract"]: r for r in roomier["option_contracts"]}
    assert room_rows["AAPL270115C00105000"]["contracts_affordable"] == 1
    assert room_rows["AAPL270115P00095000"]["contracts_affordable"] == 1
    assert room_rows["AAPL270115C00100000"]["fits"] is False


def test_live_defined_risk_caps_daily_limits_cooldown_and_expiry(db):
    transport = FakePublicTransport()
    env = _env(
        PUBLIC_ACCOUNT_ID="acct-broker",
        DESK_LIVE_OPTIONS_MAX_LOSS="100",
        DESK_LIVE_OPTIONS_MAX_CONTRACTS="2",
        DESK_LIVE_DAILY_MAX_NOTIONAL="120",
        DESK_LIVE_MAX_ORDERS_PER_DAY="10",
        DESK_LIVE_SYMBOL_COOLDOWN_SECONDS="60",
    )
    gateway = live.PublicComGateway(env=env, transport=transport)
    state = live.LiveArmState()
    state.arm(live.LIVE_ARM_PHRASE, gateway.readiness(), confirm_real_money=True)
    limits = gateway.readiness()["live_limits"]
    assert limits["options_max_loss"] == pytest.approx(100.0)

    with pytest.raises(ValueError, match="undefined loss"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "sell",
            "quantity": 1, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
        })
    with pytest.raises(ValueError, match="max loss"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "buy",
            "quantity": 1, "limit_price": 2.5, "open_close": "open", "confirm_real_money": True,
        })
    with pytest.raises(ValueError, match="expired"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL250115C00005000", "asset_class": "option", "side": "buy",
            "quantity": 1, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
        })
    with pytest.raises(ValueError, match="whole number"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "buy",
            "quantity": 1.5, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
        })
    with pytest.raises(ValueError, match="max 2 contracts"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "buy",
            "quantity": 3, "limit_price": 0.2, "open_close": "open", "confirm_real_money": True,
        })

    first = live.submit_live_order(db, state, gateway, {
        "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "buy",
        "quantity": 1, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
    })
    assert first["real_money"] is True
    # Same symbol inside cooldown is rejected; daily notional after $50 is $70 remaining.
    with pytest.raises(ValueError, match="cooldown"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL270115C00005000", "asset_class": "option", "side": "buy",
            "quantity": 1, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
        })
    with pytest.raises(ValueError, match="daily notional"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "MSFT270115C00010000", "asset_class": "option", "side": "buy",
            "quantity": 1, "limit_price": 0.8, "open_close": "open", "confirm_real_money": True,
        })
    # MSFT option at $0.50 ($50 notional, $50 max loss) fits both remaining daily notional and daily order count.
    second = live.submit_live_order(db, state, gateway, {
        "symbol": "MSFT270115C00010000", "asset_class": "option", "side": "buy",
        "quantity": 1, "limit_price": 0.5, "open_close": "open", "confirm_real_money": True,
    })
    assert second["broker"] == "public"
    audits = live.recent_audits(db, limit=30)
    assert sum(1 for a in audits if a["status"] == "submitted") == 2
    assert all(SECRET not in repr(a) for a in audits)


def test_unknown_order_consumes_live_limits_and_raises_recent_missing_drift(tmp_path, db):
    settings = _settings(tmp_path)
    transport = UnknownOutcomeTransport()
    gateway = live.PublicComGateway(
        env=_env(PUBLIC_ACCOUNT_ID="acct-broker", DESK_LIVE_SYMBOL_COOLDOWN_SECONDS="60"),
        transport=transport,
    )
    state = live.LiveArmState()
    state.arm(live.LIVE_ARM_PHRASE, gateway.readiness(), confirm_real_money=True)
    with pytest.raises(live.LiveOrderOutcomeUnknown):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1,
            "limit_price": 100, "confirm_real_money": True,
        })
    usage = live.live_usage_today(db, "public", mode="live")
    assert usage["orders_count"] == 1 and usage["notional"] == pytest.approx(100.0)
    with pytest.raises(ValueError, match="cooldown"):
        live.submit_live_order(db, state, gateway, {
            "symbol": "AAPL", "asset_class": "stock", "side": "buy", "quantity": 1,
            "limit_price": 100, "confirm_real_money": True,
        })
    assert transport.order_attempts == 1
    view = live_sync.reconcile_live_account(settings, db, gateway, force=True, now_ms=int(utc_now_ms()))
    assert view["read_only"] is True
    assert any("not in the broker snapshot" in w for w in view["drift_warnings"])
    assert any("are not in the terminal audit trail" in w for w in view["drift_warnings"])
