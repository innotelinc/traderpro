"""Desk configuration. Only public endpoints and paper-trading settings live here."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path

DEFAULT_SYMBOLS: tuple[str, ...] = ("BTC/USDT", "ETH/USDT", "SOL/USDT")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip().lower()
    if text in {"0", "false", "no", "off", "disabled", "disable"}:
        return False
    if text in {"1", "true", "yes", "on", "enabled", "enable"}:
        return True
    return default


def _env_float(name: str, default: float, *, low: float, high: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(str(raw).strip())
    except ValueError:
        return default
    if value != value:  # NaN
        return default
    return max(low, min(high, value))

# Public RSS feeds checked during development. Each feed is fetched independently;
# one failing feed does not stop the others.
DEFAULT_NEWS_FEEDS: tuple[tuple[str, str], ...] = (
    ("cointelegraph", "https://cointelegraph.com/rss"),
    ("decrypt", "https://decrypt.co/feed"),
    ("bitcoinmagazine", "https://bitcoinmagazine.com/feed"),
    ("theblock", "https://www.theblock.co/rss.xml"),
    ("investing_crypto", "https://www.investing.com/rss/news_301.rss"),
)


@dataclass(frozen=True)
class CostConfig:
    """Realistic spot costs. OKX's public market metadata lists 15 bps base taker fee."""

    fee_bps: float = 15.0
    slippage_bps: float = 5.0
    impact_coeff_bps: float = 25.0
    max_impact_bps: float = 100.0


@dataclass(frozen=True)
class ValidationConfig:
    holdout_fraction: float = 0.30
    min_train_bars: int = 300
    min_holdout_bars: int = 200
    min_train_trades: int = 5
    min_oos_trades: int = 3
    min_oos_sharpe: float = 0.5
    max_oos_drawdown: float = 0.20
    engine_rel_tol: float = 1e-9


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("data"))
    report_dir: Path = field(default_factory=lambda: Path("reports"))
    exchange: str = "okx"
    funding_exchange: str = "okx"
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    timeframe: str = "1h"
    history_days: int = 90
    funding_days: int = 120
    news_feeds: tuple[tuple[str, str], ...] = DEFAULT_NEWS_FEEDS
    costs: CostConfig = field(default_factory=CostConfig)
    validation: ValidationConfig = field(default_factory=ValidationConfig)
    paper_account_id: str = "paper-main"
    paper_starting_cash: float = 10_000.0
    vol_lookback_bars: int = 720
    max_quote_age_seconds: float = 120.0
    max_bar_age_seconds: float = 5400.0
    min_trade_notional: float = 5.0
    admin_token: str = ""  # DESK_ADMIN_TOKEN gates terminal write endpoints; never stored in DuckDB
    # Sim-ticket protections. Set DESK_TICKET_PROTECTIONS=off to disable all three guards.
    # Zero values turn one guard off: cooldown minutes, losing closes per day, daily loss percent.
    ticket_protections_enabled: bool = True
    ticket_cooldown_minutes: float = 60.0
    ticket_max_losing_closes_per_day: int = 3
    ticket_daily_loss_pct: float = 0.02
    # Read-only live reconciliation loop. Stale data is flagged after this many seconds.
    live_sync_interval_seconds: float = 60.0
    live_sync_stale_seconds: float = 180.0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "desk.duckdb"

    @property
    def funding_symbols(self) -> tuple[str, ...]:
        out = []
        for symbol in self.symbols:
            base, quote = symbol.split("/")
            out.append(f"{base}/{quote}:{quote}")
        return tuple(out)

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.report_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls) -> "Settings":
        base = cls()
        data_dir = Path(os.environ.get("DESK_DATA_DIR", str(base.data_dir)))
        report_dir = Path(os.environ.get("DESK_REPORT_DIR", str(base.report_dir)))
        symbols_raw = os.environ.get("DESK_SYMBOLS", "")
        symbols = tuple(s.strip().upper() for s in symbols_raw.split(",") if s.strip()) or base.symbols
        daily_loss_pct = _env_float("DESK_TICKET_DAILY_LOSS_PCT", base.ticket_daily_loss_pct * 100.0, low=0.0, high=100.0) / 100.0
        return replace(
            base,
            data_dir=data_dir,
            report_dir=report_dir,
            exchange=os.environ.get("DESK_EXCHANGE", base.exchange).lower(),
            funding_exchange=os.environ.get("DESK_FUNDING_EXCHANGE", base.funding_exchange).lower(),
            symbols=symbols,
            timeframe=os.environ.get("DESK_TIMEFRAME", base.timeframe),
            history_days=int(os.environ.get("DESK_HISTORY_DAYS", str(base.history_days))),
            funding_days=int(os.environ.get("DESK_FUNDING_DAYS", str(base.funding_days))),
            admin_token=os.environ.get("DESK_ADMIN_TOKEN", base.admin_token).strip(),
            ticket_protections_enabled=_env_bool("DESK_TICKET_PROTECTIONS", base.ticket_protections_enabled),
            ticket_cooldown_minutes=_env_float("DESK_TICKET_COOLDOWN_MINUTES", base.ticket_cooldown_minutes, low=0.0, high=1440.0),
            ticket_max_losing_closes_per_day=int(_env_float(
                "DESK_TICKET_MAX_LOSING_CLOSES_PER_DAY", float(base.ticket_max_losing_closes_per_day), low=0.0, high=100.0,
            )),
            ticket_daily_loss_pct=daily_loss_pct,
            live_sync_interval_seconds=_env_float(
                "DESK_LIVE_SYNC_INTERVAL_SECONDS", base.live_sync_interval_seconds, low=10.0, high=3600.0,
            ),
            live_sync_stale_seconds=_env_float(
                "DESK_LIVE_SYNC_STALE_SECONDS", base.live_sync_stale_seconds, low=30.0, high=14400.0,
            ),
        )
