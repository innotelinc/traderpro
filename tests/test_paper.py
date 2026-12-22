"""Paper trading tests: simulated fills, ledger accounting, validation gate, risk kill switch."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from crypto_desk.config import Settings
from crypto_desk.data.client import MarketDataError
from crypto_desk.db import CANDLE_COLUMNS
from crypto_desk.paper.broker import PaperBroker
from crypto_desk.paper.trader import PaperTrader, latest_passed_validation, load_positions
from crypto_desk.risk.policy import RiskPolicy
from crypto_desk.strategies.features import build_features
from crypto_desk.strategies.generator import build_candidates, generate_and_register
from crypto_desk.strategies.templates import generate_signals
from crypto_desk.utils import json_dumps, new_id, utc_now_ms
from crypto_desk.validation.validator import VALIDATION_COLUMNS

H = 3_600_000
PAPER_DIR = Path(__file__).resolve().parents[1] / "src" / "crypto_desk" / "paper"


class FakeMarket:
    """Stand-in for MarketDataClient. Returns real-shaped public ticker rows."""

    def __init__(self, prices, *, errors=None, ts_override=None):
        self.prices = prices
        self.errors = set(errors or [])
        self.ts_override = ts_override

    def snapshot_ticker(self, symbol, now_ms=None):
        if symbol in self.errors:
            raise MarketDataError(f"simulated ticker failure for {symbol}")
        bid, ask, last = self.prices.get(symbol, (100.0, 100.1, 100.05))
        ts = int(self.ts_override if self.ts_override is not None else now_ms)
        return {
            "exchange": "okx", "symbol": symbol, "ts": ts, "bid": float(bid), "ask": float(ask),
            "last": float(last), "base_volume": 1000.0, "quote_volume": 100_000.0, "fetched_at": int(now_ms),
        }

    def close(self):
        pass


class DummyNotifier:
    def __init__(self):
        self.calls = []

    def send(self, *, event_type, message, meta=None):
        self.calls.append({"event_type": event_type, "message": message, "meta": meta or {}})
        return {"status": "dummy", "event_type": event_type}


def _insert_bars(db, closes, start_ts, symbol="BTC/USDT"):
    closes = [float(c) for c in closes]
    opens = [closes[0]] + closes[:-1]
    n = len(closes)
    frame = pd.DataFrame(
        {
            "exchange": "okx", "symbol": symbol, "timeframe": "1h",
            "ts": [start_ts + i * H for i in range(n)],
            "open": opens, "high": [max(o, c) * 1.001 for o, c in zip(opens, closes)],
            "low": [min(o, c) * 0.999 for o, c in zip(opens, closes)], "close": closes,
            "volume": [10_000.0 + 10.0 * (i % 7) for i in range(n)],
            "quote_volume": [c * (10_000.0 + 10.0 * (i % 7)) for i, c in enumerate(closes)],
            "trades": None, "fetched_at": start_ts,
        }
    )
    db.upsert_df("candles", frame, CANDLE_COLUMNS)
    return frame


def _setup(db, *, policy=None, validation=True, prices=None, n_bars=130):
    now0 = ((1_800_000_000_000 // H) + 1) * H + 5 * 60_000
    start_ts = (now0 // H) * H - n_bars * H
    idx = np.arange(n_bars)
    closes = 100.0 + 0.8 * idx + 4.0 * np.sin(idx / 6.0)
    bars = _insert_bars(db, closes, start_ts)
    settings = Settings(
        symbols=("BTC/USDT", "ETH/USDT"),
        paper_account_id="paper-test",
        paper_starting_cash=10_000.0,
    )
    gen = generate_and_register(settings, db, templates=["ma_cross"], seed=1)
    spec = next(
        s for s in build_candidates(templates=["ma_cross"], seed=1)
        if s.params == {"fast": 10, "slow": 50, "vol_cap": None}
    )
    assert spec.strategy_id in gen["strategy_ids"]
    if validation:
        created_at = utc_now_ms()
        db.insert_rows(
            "validations",
            VALIDATION_COLUMNS,
            [
                {
                    "validation_id": new_id("val"), "experiment_id": new_id("exp"),
                    "strategy_id": spec.strategy_id, "symbol": "BTC/USDT", "exchange": "okx",
                    "timeframe": "1h", "split_ts": start_ts, "train_start_ts": start_ts,
                    "train_end_ts": start_ts, "holdout_start_ts": start_ts,
                    "holdout_end_ts": int(bars["ts"].iloc[-1]), "n_candidates": 1, "passed": True,
                    "gates_json": json_dumps([]),
                    "metrics_json": json_dumps({"holdout": {"sharpe": 1.5}}),
                    "selection_json": "{}", "created_at": created_at,
                }
            ],
        )
        db.execute("UPDATE strategies SET status = 'validated' WHERE strategy_id = ?", [spec.strategy_id])
    prices = prices or {"BTC/USDT": (99.95, 100.05, 100.0), "ETH/USDT": (1999.0, 2001.0, 2000.0)}
    return settings, spec, now0, bars, prices


def test_paper_broker_quote_and_validation():
    broker = PaperBroker()
    q = broker.quote("buy", 2.0, 99.9, 100.0)
    assert q.fill_price == pytest.approx(100.0 * 1.0005)
    assert q.fee == pytest.approx(2.0 * q.fill_price * 0.0015)
    assert q.slippage_cost == pytest.approx(2.0 * 0.05)
    assert q.notional == pytest.approx(2.0 * q.fill_price)
    s = broker.quote("sell", 2.0, 99.9, 100.0)
    assert s.fill_price == pytest.approx(99.9 * (1 - 0.0005))
    # Impact with a 20% participation in the reference dollar volume.
    qv = 2.0 * 100.0 / 0.20
    qi = broker.quote("buy", 2.0, 99.9, 100.0, reference_quote_volume=qv)
    expected_bps = 5.0 + 25.0 * np.sqrt(0.20)
    assert qi.slippage_bps == pytest.approx(expected_bps)
    assert qi.fill_price == pytest.approx(100.0 * (1 + expected_bps / 10_000))
    for args in [
        ("hold", 1.0, 99.0, 100.0), ("buy", 0.0, 99.0, 100.0), ("buy", 1.0, 101.0, 100.0), ("sell", -1.0, 99.0, 100.0)
    ]:
        with pytest.raises(ValueError):
            broker.quote(*args)


def test_paper_full_cycle_buy_hold_sell_with_ledger_accounting(db):
    settings, spec, now0, bars, prices = _setup(db)
    notifier = DummyNotifier()
    client = FakeMarket(prices)
    trader = PaperTrader(settings, db, market_client=client, notifier=notifier)

    first = trader.step(now_ms=now0)
    assert first["status"] == "ok"
    assert first["signals"]["BTC/USDT"]["strategy_id"] == spec.strategy_id
    assert first["signals"]["BTC/USDT"]["signal"] == 1.0
    assert first["signals"]["ETH/USDT"]["strategy_id"] is None
    assert first["desired_weights"] == {"BTC/USDT": 1.0, "ETH/USDT": 0.0}
    assert first["approved_weights"]["BTC/USDT"] == pytest.approx(0.25)  # .20 target vol / .80 fallback vol
    assert len(first["fills"]) == 1 and first["fills"][0]["side"] == "buy"
    buy_fill = first["fills"][0]
    assert buy_fill["quantity"] == pytest.approx(25.0)  # .25 * 10000 / mid 100
    assert buy_fill["fill_price"] > 100.05  # ask plus slippage
    assert first["equity"] < 10_000.0 and first["equity"] > 9_980.0
    assert first["halted"] is False
    assert len(first["notifications"]) == 1 and len(notifier.calls) == 1
    assert notifier.calls[0]["event_type"] == "paper_fill"
    assert "No real orders" in notifier.calls[0]["message"]

    positions = load_positions(db, "paper-test")
    assert positions["BTC/USDT"]["quantity"] == pytest.approx(25.0)
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders WHERE status = 'filled'")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM paper_fills")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM risk_decisions WHERE source = 'paper'")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'paper'")) == 1
    account = db.query("SELECT * FROM paper_accounts WHERE account_id = 'paper-test'").iloc[0]
    assert float(account["cash"]) == pytest.approx(first["cash"])
    assert float(account["last_equity"]) == pytest.approx(first["equity"])
    assert bool(account["halted"]) is False
    ticker_ts = int(db.scalar("SELECT MAX(ts) FROM tickers WHERE symbol = 'BTC/USDT'"))
    assert ticker_ts == now0

    # Second cycle, same prices and still long: drift is below the 1% rebalance tolerance.
    second = trader.step(now_ms=now0 + 60_000)
    assert second["orders"] == [] and second["fills"] == []
    assert second["signals"]["BTC/USDT"]["signal"] == 1.0
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM paper_equity")) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM risk_decisions")) == 2
    assert len(notifier.calls) == 1

    # Append a sharp decline: fast SMA crosses below slow SMA, so the signal exits.
    last_close = float(bars["close"].iloc[-1])
    drop_closes = [195.0, 185.0, 175.0, 170.0, 165.0, 160.0, 155.0, 150.0, 148.0, 146.0, 144.0, 142.0]
    new_start = int(bars["ts"].iloc[-1]) + H
    appended = _insert_bars(db, [last_close] + drop_closes, new_start)
    new_last_ts = int(appended["ts"].iloc[-1])
    now2 = new_last_ts + H + 5 * 60_000
    client.prices = {"BTC/USDT": (149.9, 150.1, 150.0), "ETH/USDT": (1999.0, 2001.0, 2000.0)}
    third = trader.step(now_ms=now2)
    assert third["signals"]["BTC/USDT"]["signal"] == 0.0
    assert third["desired_weights"]["BTC/USDT"] == 0.0
    assert third["approved_weights"]["BTC/USDT"] == 0.0
    assert len(third["fills"]) == 1 and third["fills"][0]["side"] == "sell"
    assert third["positions"] == {} and load_positions(db, "paper-test") == {}
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders WHERE status = 'filled'")) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM paper_positions")) == 0

    trade = db.query("SELECT * FROM paper_trades WHERE account_id = 'paper-test'").iloc[0]
    sell_fee = float(third["fills"][0]["fee"])
    sell_price = float(third["fills"][0]["fill_price"])
    entry_price = float(positions["BTC/USDT"]["avg_entry_price"])
    entry_fee = float(positions["BTC/USDT"]["entry_fees"])
    qty = 25.0
    expected_pnl = qty * sell_price - sell_fee - (qty * entry_price + entry_fee)
    assert float(trade["pnl"]) == pytest.approx(expected_pnl, abs=1e-6)
    assert float(trade["fees"]) == pytest.approx(entry_fee + sell_fee, abs=1e-9)
    assert float(trade["return_pct"]) == pytest.approx(expected_pnl / (qty * entry_price + entry_fee), abs=1e-9)
    assert float(trade["exit_price"]) == pytest.approx(sell_price)
    assert trade["exit_reason"] == "signal_exit"
    assert float(trade["pnl"]) > 0  # price rose from ~100 entry to ~150 exit
    assert third["cash"] == pytest.approx(third["equity"]) and third["exposure"] == 0.0
    assert len(notifier.calls) == 2
    assert int(db.scalar("SELECT COUNT(*) FROM paper_equity")) == 3


def test_paper_never_trades_without_a_validated_strategy(db):
    settings, spec, now0, bars, prices = _setup(db, validation=False)
    summary = PaperTrader(settings, db, market_client=FakeMarket(prices)).step(now_ms=now0)
    assert summary["status"] == "ok"
    assert summary["fills"] == [] and summary["orders"] == []
    assert all(d["strategy_id"] is None for d in summary["signals"].values())
    assert summary["desired_weights"] == {"BTC/USDT": 0.0, "ETH/USDT": 0.0}
    assert summary["approved"] is True  # risk evaluation succeeds, but targets are all zero
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders")) == 0
    assert float(db.scalar("SELECT cash FROM paper_accounts WHERE account_id = 'paper-test'")) == 10_000.0
    assert int(db.scalar("SELECT COUNT(*) FROM paper_trades")) == 0


def test_stale_ticker_blocks_all_paper_orders(db):
    settings, spec, now0, bars, prices = _setup(db)
    client = FakeMarket(prices, ts_override=now0 - 300_000)  # 5 minutes old
    summary = PaperTrader(settings, db, market_client=client).step(now_ms=now0)
    assert summary["approved"] is False
    assert summary["new_entries_allowed"] is False
    assert summary["fills"] == [] and summary["orders"] == []
    assert summary["quote_age_seconds"] == pytest.approx(300.0)
    assert any("quote age" in r for r in summary["reasons"])
    row = db.query("SELECT * FROM risk_decisions").iloc[0]
    assert bool(row["approved"]) is False
    checks = {c["name"]: c["passed"] for c in json.loads(row["checks_json"])}
    assert checks["data_freshness"] is False
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders")) == 0
    assert float(db.scalar("SELECT cash FROM paper_accounts WHERE account_id = 'paper-test'")) == 10_000.0
    assert int(db.scalar("SELECT COUNT(*) FROM paper_equity")) == 1


def test_paper_kill_switch_flattens_and_latches(db):
    policy = RiskPolicy(max_drawdown=0.02, max_daily_loss=0.50, target_annual_vol=0.20)
    settings, spec, now0, bars, prices = _setup(db, policy=policy)
    client = FakeMarket(prices)
    notifier = DummyNotifier()
    trader = PaperTrader(settings, db, policy=policy, market_client=client, notifier=notifier)
    first = trader.step(now_ms=now0)
    assert len(first["fills"]) == 1 and first["fills"][0]["side"] == "buy"

    # A 12% price drop on a 25% position creates roughly a 3% portfolio drawdown: breach the 2% limit.
    client.prices = {"BTC/USDT": (87.9, 88.1, 88.0), "ETH/USDT": (1999.0, 2001.0, 2000.0)}
    second = trader.step(now_ms=now0 + 60_000)
    assert second["halted"] is True and second["new_kill_switch"] is True
    assert second["approved"] is True  # liquidation is approved
    assert second["new_entries_allowed"] is False
    assert second["approved_weights"]["BTC/USDT"] == 0.0
    assert len(second["fills"]) == 1 and second["fills"][0]["side"] == "sell"
    assert second["positions"] == {}
    assert any("max drawdown" in r for r in second["reasons"])
    account = db.query("SELECT * FROM paper_accounts WHERE account_id = 'paper-test'").iloc[0]
    assert bool(account["halted"]) is True and "max drawdown" in account["halt_reason"]
    assert db.scalar("SELECT halt_reason FROM paper_accounts WHERE account_id = 'paper-test'") is not None
    events = db.query("SELECT * FROM risk_events WHERE event_type = 'kill_switch'")
    assert len(events) == 1 and events.iloc[0]["severity"] == "critical"
    trade = db.query("SELECT * FROM paper_trades").iloc[0]
    assert trade["exit_reason"] == "risk_exit"
    assert [c["event_type"] for c in notifier.calls] == ["paper_fill", "paper_fill", "risk_kill_switch"]

    # Prices recover and the alpha signal is still long, but the kill switch stays latched.
    client.prices = {"BTC/USDT": (99.95, 100.05, 100.0), "ETH/USDT": (1999.0, 2001.0, 2000.0)}
    third = trader.step(now_ms=now0 + 120_000)
    assert third["signals"]["BTC/USDT"]["signal"] == 1.0
    assert third["halted"] is True and third["new_kill_switch"] is False
    assert third["new_entries_allowed"] is False
    assert third["approved_weights"] == {"BTC/USDT": 0.0, "ETH/USDT": 0.0}
    assert third["orders"] == [] and third["fills"] == [] and third["positions"] == {}
    assert int(db.scalar("SELECT COUNT(*) FROM risk_events WHERE event_type = 'kill_switch'")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders WHERE status = 'filled'")) == 2


def test_paper_aborts_cycle_when_held_symbol_has_no_quote(db):
    settings, spec, now0, bars, prices = _setup(db)
    client = FakeMarket(prices)
    trader = PaperTrader(settings, db, market_client=client)
    first = trader.step(now_ms=now0)
    assert len(first["fills"]) == 1
    client.errors.add("BTC/USDT")
    second = trader.step(now_ms=now0 + 60_000)
    assert second["status"] == "aborted"
    assert "no quote for held position" in second["reason"]
    assert second["orders"] == [] and second["fills"] == []
    assert "BTC/USDT" in load_positions(db, "paper-test")
    assert int(db.scalar("SELECT COUNT(*) FROM risk_decisions")) == 1
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders")) == 1
    event = db.query("SELECT * FROM risk_events WHERE event_type = 'missing_quote'").iloc[0]
    assert event["severity"] == "warning"


def test_paper_requires_current_passing_validation_in_matching_scope(db):
    settings, spec, now0, bars, prices = _setup(db)
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is not None
    assert latest_passed_validation(db, "BTC/USDT", exchange="kraken", timeframe="1h") is None
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="4h") is None

    # A demoted strategy can never re-use an old passing row for new paper entries.
    db.execute("UPDATE strategies SET status = 'not_validated' WHERE strategy_id = ?", [spec.strategy_id])
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is None
    blocked = PaperTrader(settings, db, market_client=FakeMarket(prices)).step(now_ms=now0)
    assert blocked["fills"] == [] and blocked["orders"] == []
    assert all(d["strategy_id"] is None for d in blocked["signals"].values())

    # Even if the registry is 'validated' again (for example via another symbol), a newer
    # failed validation in this symbol/exchange/timeframe scope blocks eligibility.
    old = db.query("SELECT * FROM validations LIMIT 1").iloc[0]
    failed = {col: old[col] for col in VALIDATION_COLUMNS}
    failed.update({
        "validation_id": new_id("val"), "experiment_id": new_id("exp"), "passed": False,
        "created_at": int(old["created_at"]) + 1000,
    })
    db.insert_rows("validations", VALIDATION_COLUMNS, [failed])
    db.execute("UPDATE strategies SET status = 'validated' WHERE strategy_id = ?", [spec.strategy_id])
    assert latest_passed_validation(db, "BTC/USDT", exchange="okx", timeframe="1h") is None
    blocked_again = PaperTrader(settings, db, market_client=FakeMarket(prices)).step(now_ms=now0)
    assert blocked_again["fills"] == [] and blocked_again["orders"] == []
    assert int(db.scalar("SELECT COUNT(*) FROM paper_orders")) == 0


def test_paper_package_has_no_exchange_trading_code():
    for path in sorted(PAPER_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for name in names:
                assert "ccxt" not in name, f"{path.name} imports {name}"
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr in {
                    "append", "close", "get", "items", "values", "keys", "join", "strip", "lower", "upper",
                    "split", "replace", "format", "add", "pop", "copy", "to_dict", "now", "utc",
                } or not node.func.attr.startswith(("create_order", "fetch_balance", "withdraw"))
