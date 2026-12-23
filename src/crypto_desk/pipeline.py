"""Daily research pipeline, UTC scheduler, and continuous paper loop."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .anomalies.service import detect_all
from .config import Settings
from .data.market import fetch_market_snapshot
from .db import Database
from .news.service import ingest_news
from .notify.telegram import TelegramNotifier, format_report_notification
from .paper.trader import PaperTrader
from .paper.trader import load_positions
from .reports.daily import generate_daily_report
from .research import run_research
from .risk.policy import RiskPolicy
from .utils import iso_utc, utc_now_ms
from .strategies.registry import list_strategies
from .notify.telegram import TelegramNotifierFast


def run_paper_loop(
    settings,
    db,
    *,
    symbols: tuple[str, ...] | None = None,
    refresh_days: int = 3,
    interval: float = 300.0,
    max_runs: int = 0,
    run_once: bool = False,
    skip_fetch: bool = False,
    notifier=None,
    progress=None,
) -> None:
    """Continuous paper-trading loop against public quotes.

    The loop runs on its own timing and does not contend with the dashboard or a daily
    scheduler. Each cycle fetches a short fresh window of public candles, refreshes
    strategy signals, and takes one paper step with realistic simulated fills. It keeps
    running even if a single cycle fails.
    """
    log = progress or (lambda _m: None)
    policy = RiskPolicy()
    if notifier is None:
        notifier = TelegramNotifierFast(db)
    symbols_tuple = tuple(symbols or settings.symbols)
    positions = set(symbols_tuple)
    included_ml = bool(getattr(settings, "include_ml", False))
    log(f"paper loop: symbols={', '.join(symbols_tuple)} refresh={refresh_days}d interval={interval}s ml={bool(included_ml)}")
    remaining = max_runs if max_runs and max_runs > 0 else None
    ticket_providers = None
    try:
        while remaining is None or remaining > 0:
            if not skip_fetch:
                try:
                    _ = fetch_market_snapshot(
                        settings, db, symbols=positions or symbols_tuple,
                        days=refresh_days, funding_days=refresh_days, include_tickers=False,
                        include_funding=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    log(f"paper loop refresh warning: {type(exc).__name__}: {exc}")
            trader = PaperTrader(settings, db, policy=policy, notifier=notifier)
            try:
                summary = trader.step(symbols=symbols_tuple)
                log(
                    f"paper loop @ {iso_utc(summary['ts'])}: status={summary['status']} "
                    f"equity={summary.get('equity')} fills={len(summary.get('fills', []))} "
                    f"positions={len(summary.get('positions', {}))} halted={summary.get('halted')}"
                )
                for err in summary.get("errors", []):
                    log(f"paper loop step error {err.get('symbol')}: {err.get('error')}")
            except Exception as exc:  # noqa: BLE001
                log(f"paper loop step failed: {type(exc).__name__}: {exc}")
            finally:
                trader.close()

            # Auto-fill resting sim-ticket limits when public quotes cross their limits.
            try:
                from .terminal import ticket as ticket_mod
                from .terminal.providers import PublicProviders

                if ticket_providers is None:
                    ticket_providers = PublicProviders()
                sync = ticket_mod.process_open_ticket_orders(settings, db, ticket_providers)
                if sync.get("filled"):
                    log(
                        f"paper loop ticket sync: {len(sync['filled'])} resting limit order(s) filled "
                        f"({sync.get('still_open', 0)} still open)"
                    )
            except Exception as exc:  # noqa: BLE001 - ticket sync must not stop the loop
                log(f"paper loop ticket sync warning: {type(exc).__name__}: {exc}")

            # Keep the dashboard report current even when the daily scheduler is off.
            try:
                report = generate_daily_report(settings, db, policy=policy)
                log(
                    f"paper loop report @ {iso_utc(utc_now_ms())}: date={report['report_date']} "
                    f"sections={report['n_sections']} path={report['path']}"
                )
            except Exception as exc:  # noqa: BLE001 - report failure must not stop the loop
                log(f"paper loop report failed: {type(exc).__name__}: {exc}")

            if remaining is not None:
                remaining -= 1
                if remaining <= 0:
                    break
            time.sleep(max(1.0, float(interval)))
    except KeyboardInterrupt:
        log("paper loop stopped by user")


def run_paper_once(
    settings,
    db,
    *,
    symbols: tuple[str, ...] | None = None,
    refresh_days: int = 3,
    notifier=None,
    progress=None,
) -> dict[str, Any]:
    """Run one paper step against public quotes after a short fresh fetch.

    This is the startup path for a single paper cycle. It fetches a short fresh window
    of public candles first, then takes one paper step.
    """
    if notifier is None:
        notifier = TelegramNotifierFast(db)
    symbols_tuple = tuple(symbols or settings.symbols)
    positions = set(symbols_tuple)
    try:
        _ = fetch_market_snapshot(
            settings, db, symbols=positions or symbols_tuple,
            days=refresh_days, funding_days=refresh_days, include_tickers=False,
            include_funding=True,
        )
    except Exception as exc:  # noqa: BLE001
        if progress is not None:
            progress(f"paper startup refresh warning: {type(exc).__name__}: {exc}")
        else:
            raise RuntimeError(f"paper startup refresh failed: {exc}") from exc
    trader = PaperTrader(settings, db, policy=RiskPolicy(), notifier=notifier)
    try:
        summary = trader.step(symbols=symbols_tuple)
        if progress is not None:
            progress(
                f"paper startup: status={summary['status']} equity={summary.get('equity')} "
                f"fills={len(summary.get('fills', []))} halted={summary.get('halted')}"
            )
        return summary
    finally:
        trader.close()


def refresh_and_report(
    settings,
    db,
    *,
    symbols: tuple[str, ...] | None = None,
    refresh_days: int = 3,
) -> dict[str, Any]:
    """Refresh a short public data window, then build the latest daily report from stored data.

    Held symbols are included in the refresh so the latest signals are available for the
    report and for any subsequent paper step.
    """
    symbols_set: set[str] = set(symbols or settings.symbols)
    try:
        owned_positions = load_positions(db, settings.paper_account_id)
    except Exception:  # noqa: BLE001 - a missing paper account is not fatal here
        owned_positions = {}
    symbols_set.update(owned_positions.keys())
    symbols_tuple = tuple(dict.fromkeys(symbols_set))
    try:
        _ = fetch_market_snapshot(
            settings, db, symbols=symbols_tuple,
            days=refresh_days, funding_days=refresh_days, include_tickers=False,
            include_funding=True,
        )
    except Exception:  # noqa: BLE001
        pass
    report = generate_daily_report(settings, db, policy=RiskPolicy())
    return report


def next_run_utc_ms(now_ms: int, at_utc: str = "06:00") -> int:
    """Return the next UTC epoch ms at HH:MM strictly after now_ms."""
    try:
        hour_text, minute_text = at_utc.strip().split(":")
        hour, minute = int(hour_text), int(minute_text)
    except (ValueError, AttributeError) as exc:
        raise ValueError("at_utc must use HH:MM (24-hour UTC), e.g. 06:00") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("at_utc must use HH:MM in 00:00..23:59")
    now = datetime.fromtimestamp(int(now_ms) / 1000.0, tz=timezone.utc)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() * 1000 <= int(now_ms):
        target = target + timedelta(days=1)
    return int(target.timestamp() * 1000)


def daily_research_pipeline(
    settings: Settings,
    db: Database,
    *,
    symbols: tuple[str, ...] | list[str] | None = None,
    days: int | None = None,
    funding_days: int | None = None,
    templates: list[str] | tuple[str, ...] | None = None,
    seed: int = 42,
    max_candidates: int | None = None,
    include_ml: bool = False,
    policy: RiskPolicy | None = None,
    skip_fetch: bool = False,
    skip_news: bool = False,
    skip_paper: bool = False,
    notifier: Any | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run fetch -> anomalies -> news -> research -> paper -> report -> notification.

    A failure in a data or paper step is captured and reported; the daily report is still
    generated from whatever is stored so the state is visible.
    """
    log = progress or (lambda _m: None)
    settings.ensure_dirs()
    policy = policy or RiskPolicy()
    symbols_tuple = tuple(symbols or settings.symbols)
    errors: list[dict[str, Any]] = []
    summary: dict[str, Any] = {"started_at": utc_now_ms(), "errors": errors}

    # 1. Public market data
    if skip_fetch:
        summary["fetch"] = {"skipped": True}
        log("fetch: skipped")
    else:
        log(f"fetch: public market data for {', '.join(symbols_tuple)}")
        try:
            summary["fetch"] = fetch_market_snapshot(
                settings, db, symbols=symbols_tuple, days=days, funding_days=funding_days
            )
            for err in summary["fetch"].get("errors", []):
                errors.append({"step": "fetch", **err})
            log(
                f"fetch: stored {sum(summary['fetch']['candles'].values())} candle rows, "
                f"{sum(summary['fetch']['funding'].values())} funding rows, "
                f"{len(summary['fetch']['tickers'])} tickers; errors={len(summary['fetch']['errors'])}"
            )
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            errors.append({"step": "fetch", "error": err})
            summary["fetch"] = {"error": err}
            log(f"fetch: failed ({err})")

    # 2. Anomalies
    try:
        summary["anomalies"] = detect_all(settings, db, symbols=symbols_tuple)
        log(f"anomalies: {summary['anomalies']['total']} rows stored")
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        errors.append({"step": "anomalies", "error": err})
        summary["anomalies"] = {"error": err}
        log(f"anomalies: failed ({err})")

    # 3. News and sentiment
    if skip_news:
        summary["news"] = {"skipped": True}
        log("news: skipped")
    else:
        log("news: fetching public RSS feeds")
        try:
            summary["news"] = ingest_news(settings, db)
            for err in summary["news"].get("errors", []):
                errors.append({"step": "news", **err})
            log(
                f"news: new={summary['news']['new_articles']} fetched={summary['news']['fetched_articles']} "
                f"buckets={summary['news']['buckets']} errors={len(summary['news']['errors'])}"
            )
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            errors.append({"step": "news", "error": err})
            summary["news"] = {"error": err}
            log(f"news: failed ({err})")

    # 4. Generation, training selection, holdout validation
    log(f"research: generating candidates and validating on holdout for {', '.join(symbols_tuple)}")
    try:
        summary["research"] = run_research(
            settings, db, symbols=symbols_tuple, templates=templates, seed=seed,
            max_candidates=max_candidates, policy=policy, include_ml=include_ml, progress=log,
        )
        for err in summary["research"].get("errors", []):
            errors.append({"step": "research", **err})
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        errors.append({"step": "research", "error": err})
        summary["research"] = {"error": err}
        log(f"research: failed ({err})")

    # 5. Paper trading
    if notifier is None:
        notifier = TelegramNotifier(db)
    if skip_paper:
        summary["paper"] = {"skipped": True}
        log("paper: skipped")
    else:
        log("paper: evaluating public quotes and validated strategies")
        trader = PaperTrader(settings, db, policy=policy, notifier=notifier)
        try:
            summary["paper"] = trader.step(symbols=symbols_tuple)
            log(
                f"paper: status={summary['paper']['status']} equity={summary['paper'].get('equity')} "
                f"fills={len(summary['paper'].get('fills', []))} halted={summary['paper'].get('halted')}"
            )
            for err in summary["paper"].get("errors", []):
                errors.append({"step": "paper", **err})
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            errors.append({"step": "paper", "error": err})
            summary["paper"] = {"status": "error", "error": err}
            log(f"paper: failed ({err})")
        finally:
            trader.close()

    # 6. Daily report
    log("report: writing daily research report")
    report = generate_daily_report(settings, db, policy=policy)
    summary["report"] = {
        "report_id": report["report_id"],
        "report_date": report["report_date"],
        "path": report["path"],
        "n_sections": report["n_sections"],
    }
    log(f"report: saved {report['path']}")

    # 7. Telegram (real if configured, otherwise local dry-run outbox)
    message = format_report_notification(report["report_date"], report["markdown"], report["path"])
    notification = notifier.send(
        event_type="daily_report",
        message=message,
        meta={"report_id": report["report_id"], "path": report["path"], "errors": len(errors)},
    )
    summary["notification"] = notification
    log(f"notify: channel={notification.get('channel')} status={notification.get('status')}")
    summary["finished_at"] = utc_now_ms()
    return summary


def run_scheduler(settings: Settings, db: Database, *, at_utc: str = "06:00", run_now: bool = False, **pipeline_kwargs: Any) -> None:
    """Blocking daily scheduler. Use Ctrl+C to stop. Designed for a persistent local process."""
    next_run_utc_ms(utc_now_ms(), at_utc)  # validate input early
    if run_now:
        print(f"[{iso_utc(utc_now_ms())}] running daily pipeline now", flush=True)
        daily_research_pipeline(settings, db, progress=print, **pipeline_kwargs)
    while True:
        now = utc_now_ms()
        target = next_run_utc_ms(now, at_utc)
        delay = max(1.0, (target - now) / 1000.0)
        print(f"[{iso_utc(utc_now_ms())}] next daily run at {iso_utc(target)} UTC", flush=True)
        time.sleep(delay)
        print(f"[{iso_utc(utc_now_ms())}] starting scheduled daily pipeline", flush=True)
        try:
            daily_research_pipeline(settings, db, progress=print, **pipeline_kwargs)
        except Exception as exc:  # noqa: BLE001 - keep scheduler alive
            print(f"scheduled run failed: {type(exc).__name__}: {exc}", flush=True)


def run_continuous(settings, db, *, interval: float = 300.0, refresh_days: int = 3, run_once: bool = False, notifier=None, progress=None):
    """Idempotent wrapper used by the serve command so the container can be restarted."""
    return run_paper_loop(
        settings, db, interval=interval, refresh_days=refresh_days,
        max_runs=0 if not run_once else 1, run_once=run_once,
        skip_fetch=False, notifier=notifier, progress=progress,
    )
