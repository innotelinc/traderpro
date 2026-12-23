"""Tests for ticket protection settings, the split ops module, and honest feature labels."""

from __future__ import annotations

from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.db import Database
from crypto_desk.terminal import features, ticket, ticket_ops
from crypto_desk.terminal.api import TerminalAPI
from crypto_desk.utils import utc_now_ms
from terminal_fakes import FakeProviders, quote

DAY_MS = 86_400_000


class _MoverProviders(FakeProviders):
    def __init__(self) -> None:
        super().__init__()
        self.crypto_px = 100.0

    def crypto_quote(self, symbol: str) -> dict:
        return quote(self._crypto_symbol(symbol), price=self.crypto_px, cls="crypto")


def _settings(tmp_path, **overrides):
    base = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-ticket-ops",
    )
    s = replace(base, **overrides)
    s.ensure_dirs()
    return s


def _buy(settings, db, providers, symbol="BTC/USDT", qty=1):
    return ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": symbol, "side": "buy", "order_type": "market", "quantity": qty,
    })


def _sell(settings, db, providers, symbol="BTC/USDT", qty=1):
    return ticket.submit_ticket_order(settings, db, providers, {
        "asset_class": "crypto", "symbol": symbol, "side": "sell", "order_type": "market", "quantity": qty,
    })


def test_ticket_ops_module_owns_protections_journal_and_sync():
    assert ticket_ops.__name__.endswith(".ticket_ops")
    assert ticket.ticket_protections.__module__ == "crypto_desk.terminal.ticket"
    assert ticket.ticket_events is ticket_ops.ticket_events
    assert ticket._parse_order_row is ticket_ops._parse_order_row
    assert "ProtectionConfig" in ticket.__all__ and "protection_config_from_settings" in ticket.__all__


def test_ticket_protections_can_be_disabled(tmp_path, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    settings = _settings(tmp_path, ticket_protections_enabled=False)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)
    _buy(settings, db, providers)
    providers.crypto_px = 90.0
    assert _sell(settings, db, providers)["order"]["realized_pnl"] < 0

    prot = ticket.ticket_protections(db, config=settings)
    assert prot["enabled"] is False and prot["buy_blocked"] is False
    assert prot["symbols"]["BTC/USDT"]["cooldown_until"] is None

    preview = ticket.preview_ticket(db, providers, settings, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    check = next(c for c in preview["checks"] if c["name"] == "protection")
    assert preview["ok"] is True and check["passed"] is True and "disabled by server setting" in check["detail"]
    assert _buy(settings, db, providers, qty=0.1)["status"] == "filled"

    book = ticket.ticket_portfolio(db, providers=providers, protection_config=settings)
    assert book["protections"]["enabled"] is False


def test_ticket_protections_can_be_tuned(tmp_path, db, monkeypatch):
    fixed = (utc_now_ms() // DAY_MS) * DAY_MS + 12 * 3_600_000
    monkeypatch.setattr(ticket, "utc_now_ms", lambda: fixed)
    providers = _MoverProviders()
    ticket.ensure_ticket_account(db)

    # Short cooldown only: no losing-close lock and no daily loss lock.
    cool = _settings(tmp_path / "cool", ticket_cooldown_minutes=5.0, ticket_max_losing_closes_per_day=0, ticket_daily_loss_pct=0.0)
    _buy(cool, db, providers)
    providers.crypto_px = 90.0
    _sell(cool, db, providers)
    prot = ticket.ticket_protections(db, config=cool)
    assert prot["enabled"] is True and prot["buy_blocked"] is False
    assert prot["cooldown_minutes"] == 5 and prot["max_losing_closes_per_day"] == 0 and prot["daily_loss_limit_pct"] == 0.0
    assert prot["symbols"]["BTC/USDT"]["cooldown_until"] == fixed + 5 * 60_000
    blocked = ticket.preview_ticket(db, providers, cool, {
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    assert blocked["ok"] is False and "cooldown" in next(c for c in blocked["checks"] if c["name"] == "protection")["detail"]
    providers.crypto_px = 100.0
    other = ticket.preview_ticket(db, providers, cool, {
        "asset_class": "crypto", "symbol": "ETH/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    assert other["ok"] is True
    later = ticket.ticket_protections(db, now_ms=fixed + 5 * 60_000 + 1000, config=cool)
    assert later["symbols"]["BTC/USDT"]["cooldown_until"] is None

    # Losing-close lock only: blocks after the tuned count (2).
    streak_cfg = _settings(tmp_path / "streak", ticket_cooldown_minutes=0.0, ticket_max_losing_closes_per_day=2, ticket_daily_loss_pct=0.0)
    streak_db = Database(tmp_path / "streak.duckdb")
    ticket.ensure_ticket_account(streak_db)
    for sym in ("BTC/USDT", "ETH/USDT"):
        providers.crypto_px = 100.0
        _buy(streak_cfg, streak_db, providers, symbol=sym)
        providers.crypto_px = 90.0
        _sell(streak_cfg, streak_db, providers, symbol=sym)
    streak = ticket.ticket_protections(streak_db, config=streak_cfg)
    assert streak["losing_closes_today"] == 2
    assert streak["buy_blocked"] is True and "loss-streak guard" in (streak["block_reason"] or "")
    assert "limit 2" in (streak["block_reason"] or "")

    # Daily loss lock only, tuned to 1% of starting cash ($1,000).
    daily_cfg = _settings(tmp_path / "daily", ticket_cooldown_minutes=0.0, ticket_max_losing_closes_per_day=0, ticket_daily_loss_pct=0.01)
    daily_db = Database(tmp_path / "daily.duckdb")
    ticket.ensure_ticket_account(daily_db)
    providers.crypto_px = 100.0
    _buy(daily_cfg, daily_db, providers, qty=20)
    providers.crypto_px = 45.0
    _sell(daily_cfg, daily_db, providers, qty=20)
    daily = ticket.ticket_protections(daily_db, config=daily_cfg)
    assert daily["buy_blocked"] is True and "daily loss limit" in (daily["block_reason"] or "")
    assert daily["daily_loss_limit_usd"] == pytest.approx(1000.0)


def test_api_portfolio_uses_ticket_protection_settings(tmp_path, db):
    settings = _settings(tmp_path, ticket_protections_enabled=False)
    providers = _MoverProviders()
    api = TerminalAPI(settings, db, providers=providers)
    assert api.ticket_order({
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 1,
    })["status"] == "filled"
    providers.crypto_px = 90.0
    assert api.ticket_order({
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "sell", "order_type": "market", "quantity": 1,
    })["order"]["realized_pnl"] < 0
    preview = api.ticket_preview({
        "asset_class": "crypto", "symbol": "BTC/USDT", "side": "buy", "order_type": "market", "quantity": 0.1,
    })
    assert preview["ok"] is True
    book = api.portfolio()["ticket"]
    assert book["protections"]["enabled"] is False


def test_settings_env_controls_ticket_protections(monkeypatch):
    for name in ("DESK_TICKET_PROTECTIONS", "DESK_TICKET_COOLDOWN_MINUTES", "DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY", "DESK_TICKET_DAILY_LOSS_PCT"):
        monkeypatch.delenv(name, raising=False)
    defaults = Settings.from_env()
    assert defaults.ticket_protections_enabled is True
    assert defaults.ticket_cooldown_minutes == 60.0
    assert defaults.ticket_max_losing_closes_per_day == 3
    assert defaults.ticket_daily_loss_pct == pytest.approx(0.02)

    monkeypatch.setenv("DESK_TICKET_PROTECTIONS", "off")
    monkeypatch.setenv("DESK_TICKET_COOLDOWN_MINUTES", "15")
    monkeypatch.setenv("DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY", "5")
    monkeypatch.setenv("DESK_TICKET_DAILY_LOSS_PCT", "4.5")
    tuned = Settings.from_env()
    assert tuned.ticket_protections_enabled is False
    assert tuned.ticket_cooldown_minutes == 15.0 and tuned.ticket_max_losing_closes_per_day == 5
    assert tuned.ticket_daily_loss_pct == pytest.approx(0.045)

    monkeypatch.setenv("DESK_TICKET_PROTECTIONS", "1")
    monkeypatch.setenv("DESK_TICKET_COOLDOWN_MINUTES", "0")
    monkeypatch.setenv("DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY", "0")
    monkeypatch.setenv("DESK_TICKET_DAILY_LOSS_PCT", "0")
    zero = Settings.from_env()
    cfg = ticket_ops.protection_config_from_settings(zero)
    assert cfg.enabled is True and cfg.cooldown_minutes == 0 and cfg.max_losing_closes_per_day == 0 and cfg.daily_loss_pct == 0.0

    monkeypatch.setenv("DESK_TICKET_PROTECTIONS", "garbage")
    monkeypatch.setenv("DESK_TICKET_COOLDOWN_MINUTES", "not-a-number")
    assert Settings.from_env().ticket_protections_enabled is True
    assert Settings.from_env().ticket_cooldown_minutes == 60.0


def test_feature_map_marks_thin_adaptations_as_partial_scope():
    thin = {
        "TradeMaster-NTU/TradeMaster",
        "OpenByteInc/QuantDinger",
        "huseinzol05/Stock-Prediction-Models",
        "koala73/worldmonitor",
    }
    rows = {row["repo"]: row for row in features.FEATURE_MIGRATIONS}
    assert len(rows) == 14 and thin <= set(rows)
    for repo in thin:
        row = rows[repo]
        assert row["status"] == "partial", repo
        assert "not full parity" in row["limitations"].lower(), repo
        assert "adapted scope only" == row["status_label"], repo
    for repo in set(rows) - thin:
        assert rows[repo]["status"] == "implemented"
    note = features.MIGRATION_NOTE
    assert "none of these rows claims full parity" in note
    assert "partial" in note and "worldmonitor" in note
