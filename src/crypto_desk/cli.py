"""Command-line interface for the crypto research desk."""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .anomalies.service import detect_all, list_anomalies
from .anomalies.volume import VolumeParams
from .anomalies.funding import FundingParams
from .backtest.engine import run_backtest
from .backtest.store import record_backtest
from .config import Settings
from .data.client import MarketDataClient
from .data.market import fetch_market_snapshot, verify_candles
from .datasets import frame_fingerprint, load_feature_frame
from .db import Database
from .news.service import ingest_news, recent_news
from .notify.telegram import TelegramNotifier, TelegramNotifierFast, format_report_notification
from .paper.trader import PaperTrader, ensure_account, load_positions
from .pipeline import daily_research_pipeline, run_scheduler, run_paper_loop
from .reports.daily import generate_daily_report
from .research import run_research
from .risk.policy import RiskPolicy
from .safety import PublicMarketClient
from .strategies.generator import generate_and_register
from .strategies.ml import is_ml_template, train_signals
from .strategies.registry import get_spec, list_strategies
from .strategies.specs import strategy_family
from .strategies.templates import generate_signals
from .utils import iso_utc
from .validation.validator import validate_from_db


def _fmt(value: Any, digits: int = 4) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if x != x or x in (float("inf"), float("-inf")):
        return "n/a"
    return f"{x:,.{digits}f}"


def _pct(value: Any, digits: int = 2) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if x != x or abs(x) == float("inf"):
        return "n/a"
    return f"{x * 100:.{digits}f}%"


def _parse_symbols(text: str | None) -> tuple[str, ...] | None:
    if not text:
        return None
    out = tuple(s.strip().upper() for s in text.split(",") if s.strip())
    return out or None


def _settings_for(args: argparse.Namespace) -> Settings:
    base = Settings.from_env()
    changes: dict[str, Any] = {}
    if getattr(args, "data_dir", None):
        changes["data_dir"] = Path(args.data_dir)
    if getattr(args, "report_dir", None):
        changes["report_dir"] = Path(args.report_dir)
    return replace(base, **changes) if changes else base


def _cmd_init(args, settings: Settings, db: Database) -> int:
    settings.ensure_dirs()
    account = ensure_account(db, settings.paper_account_id, settings.paper_starting_cash)
    print(f"Database ready: {settings.db_path}")
    print(f"Reports directory: {settings.report_dir}")
    print(f"Paper account: {account['account_id']} (starting cash {_fmt(account['starting_cash'], 2)} USDT)")
    print("Mode: public market data and paper trading by default. No API keys are needed for public data; live broker routing needs env gates and an armed session.")
    return 0


def _cmd_status(args, settings: Settings, db: Database) -> int:
    print(f"Database: {settings.db_path}")
    data = db.query(
        """
        SELECT (SELECT COUNT(*) FROM candles) AS candles,
               (SELECT COUNT(DISTINCT symbol) FROM candles) AS symbols,
               (SELECT COUNT(*) FROM funding_rates) AS funding,
               (SELECT COUNT(*) FROM tickers) AS tickers,
               (SELECT COUNT(*) FROM anomalies) AS anomalies,
               (SELECT COUNT(*) FROM news_articles) AS articles,
               (SELECT COUNT(*) FROM sentiment_buckets) AS buckets
        """
    ).iloc[0]
    print(
        f"Data: {int(data['candles'])} candles across {int(data['symbols'])} symbol(s), "
        f"{int(data['funding'])} funding rows, {int(data['tickers'])} tickers, "
        f"{int(data['anomalies'])} anomalies, {int(data['articles'])} news articles ({int(data['buckets'])} buckets)."
    )
    runs = db.query("SELECT component, status, COUNT(*) AS n FROM ingestion_runs GROUP BY component, status ORDER BY component, status")
    if not runs.empty:
        print("Ingestion runs: " + ", ".join(f"{r['component']}[{r['status']}]={int(r['n'])}" for _, r in runs.iterrows()))
    strat = db.query("SELECT status, COUNT(*) AS n FROM strategies GROUP BY status ORDER BY status")
    if not strat.empty:
        print("Strategies: " + ", ".join(f"{r['status']}={int(r['n'])}" for _, r in strat.iterrows()))
    exps = db.query("SELECT kind, COUNT(*) AS n FROM experiments GROUP BY kind ORDER BY kind")
    if not exps.empty:
        print("Experiments: " + ", ".join(f"{r['kind']}={int(r['n'])}" for _, r in exps.iterrows()))
    vals = db.query("SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN passed THEN 1 ELSE 0 END), 0) AS p FROM validations").iloc[0]
    print(f"Validations: {int(vals['n'])} total, {int(vals['p'])} passed.")
    acc = db.query("SELECT * FROM paper_accounts WHERE account_id = ?", [settings.paper_account_id])
    if acc.empty:
        print("Paper account: not started.")
    else:
        row = acc.iloc[0]
        print(
            f"Paper account: cash={_fmt(row['cash'], 2)}, last_equity={_fmt(row['last_equity'], 2)}, "
            f"halted={bool(row['halted'])}."
        )
    last_report = db.scalar("SELECT path FROM report_runs ORDER BY created_at DESC LIMIT 1")
    print(f"Latest report: {last_report or 'none'}")
    return 0


def _cmd_data_fetch(args, settings: Settings, db: Database) -> int:
    symbols = _parse_symbols(args.symbols) or settings.symbols
    summary = fetch_market_snapshot(
        settings, db, symbols=symbols, days=args.days, funding_days=args.funding_days,
        include_funding=not args.no_funding, include_tickers=not args.no_tickers,
    )
    for sym, n in summary["candles"].items():
        print(f"Candles {sym}: {n} closed bars stored (requested {args.days or settings.history_days} days).")
    for sym, n in summary["funding"].items():
        print(f"Funding {sym}: {n} settled rates stored.")
    for sym, t in summary["tickers"].items():
        print(f"Ticker {sym}: bid={t['bid']} ask={t['ask']} last={t['last']} ts={iso_utc(t['ts'])}")
    for err in summary["errors"]:
        print(f"ERROR {err['kind']} {err['symbol']}: {err['error']}", file=sys.stderr)
    return 1 if summary["errors"] else 0


def _cmd_data_verify(args, settings: Settings, db: Database) -> int:
    symbols = _parse_symbols(args.symbols) or settings.symbols
    raw = PublicMarketClient(settings.exchange)
    client = MarketDataClient(raw)
    all_ok = True
    try:
        for symbol in symbols:
            result = verify_candles(
                db, client, exchange=settings.exchange, symbol=symbol,
                timeframe=settings.timeframe, bars=args.bars,
            )
            status = "OK" if result["ok"] else "MISMATCH"
            print(
                f"{status} {symbol} {settings.timeframe} on {settings.exchange}: "
                f"{result['matched_rows']}/{result['exchange_rows_checked']} recent closed bars match; "
                f"missing={len(result['missing_in_db'])}, mismatches={len(result['mismatches'])}"
            )
            for mismatch in result["mismatches"][:3]:
                print(f"   ts={iso_utc(mismatch['ts'])} diffs={mismatch['diffs']}")
            all_ok = all_ok and result["ok"]
    finally:
        client.close()
    print("Stored candles match the public exchange feed." if all_ok else "Stored candles did NOT fully match; fetch again and inspect.")
    return 0 if all_ok else 1


def _cmd_data_quality(args, settings: Settings, db: Database) -> int:
    rows = db.query(
        "SELECT ts, dataset, symbol, check_name, status, value FROM data_quality ORDER BY ts DESC, check_name LIMIT ?",
        [int(args.limit)],
    )
    if rows.empty:
        print("No data-quality checks recorded yet.")
        return 0
    for r in rows.to_dict(orient="records"):
        print(f"{iso_utc(r['ts'])} {r['dataset']:7s} {str(r['symbol'] or '-'):16s} {r['check_name']:26s} {r['status']:4s} value={_fmt(r['value'], 4)}")
    return 0


def _cmd_anomalies_detect(args, settings: Settings, db: Database) -> int:
    vp = VolumeParams(window=args.volume_window, z_threshold=args.volume_z)
    if args.volume_window != vp.window:
        vp = replace(vp, min_periods=min(vp.min_periods, max(1, args.volume_window)))
    fp = FundingParams(window=args.funding_window, z_threshold=args.funding_z)
    if args.funding_window != fp.window:
        fp = replace(fp, min_periods=min(fp.min_periods, max(1, args.funding_window)))
    counts = detect_all(settings, db, symbols=_parse_symbols(args.symbols), volume_params=vp, funding_params=fp)
    print(f"Anomalies stored: {counts['total']} (volume={counts['volume_total']}, funding={counts['funding_total']})")
    for skipped in counts["skipped"]:
        print(f"Skipped {skipped['kind']} {skipped['symbol']}: {skipped['reason']}")
    return 0


def _cmd_anomalies_list(args, settings: Settings, db: Database) -> int:
    rows = list_anomalies(db, kind=args.kind, limit=args.limit)
    if not rows:
        print("No anomalies stored yet.")
        return 0
    for a in rows:
        value = f"{a['value'] * 10_000:.3f} bps" if a["kind"] == "funding" else f"{_fmt(a['value'], 2)} USD"
        print(
            f"{iso_utc(a['available_at'])} {a['kind']:7s} {a['symbol']:18s} {a['direction']:8s} "
            f"value={value} z={_fmt(a['score'], 2)} baseline={_fmt(a['baseline'], 6)} threshold={_fmt(a['threshold'], 2)}"
        )
    return 0


def _cmd_news_fetch(args, settings: Settings, db: Database) -> int:
    summary = ingest_news(settings, db)
    print(
        f"News: fetched={summary['fetched_articles']} new={summary['new_articles']} "
        f"buckets={summary['buckets']} feeds={len(summary['feeds'])} errors={len(summary['errors'])}"
    )
    for source, info in summary["feeds"].items():
        status = "ERROR: " + info["error"] if info.get("error") else f"fetched={info['fetched']} inserted={info['inserted']}"
        print(f"  {source}: {status}")
    return 1 if len(summary["errors"]) == len(summary["feeds"]) and summary["errors"] else 0


def _cmd_news_list(args, settings: Settings, db: Database) -> int:
    rows = recent_news(db, limit=args.limit)
    if rows.empty:
        print("No news articles stored yet.")
        return 0
    for r in rows.to_dict(orient="records"):
        print(
            f"{iso_utc(r['published_at'])} [{r['sentiment_label']:8s} {_fmt(r['sentiment'], 3)}] "
            f"{r['source']:16s} {r['title'][:100]}"
        )
    return 0


def _cmd_strategies_generate(args, settings: Settings, db: Database) -> int:
    templates = [t.strip() for t in args.templates.split(",") if t.strip()] if args.templates else None
    result = generate_and_register(
        settings, db, templates=templates, seed=args.seed, max_candidates=args.max_candidates,
        include_ml=bool(args.include_ml),
    )
    print(f"Generation experiment: {result['experiment_id']}")
    print(f"Candidates generated: {result['n_candidates']} (seed={args.seed}); templates={result['templates']}")
    print("Re-running generation never resets validation status of existing strategies.")
    return 0


def _cmd_strategies_list(args, settings: Settings, db: Database) -> int:
    rows = list_strategies(db, status=args.status)
    if rows.empty:
        print("No strategies registered yet.")
        return 0
    for r in rows.head(args.limit).to_dict(orient="records"):
        print(f"{r['strategy_id']} [{r['status']}] {r['name']}")
        print(f"    {r['description']}")
    if len(rows) > args.limit:
        print(f"... {len(rows) - args.limit} more (use --limit).")
    return 0


def _cmd_backtest_run(args, settings: Settings, db: Database) -> int:
    symbol = args.symbol or settings.symbols[0]
    spec = get_spec(db, args.strategy_id)
    frame = load_feature_frame(db, settings, symbol=symbol)
    if frame.empty:
        raise ValueError(f"No stored candles for {symbol}. Run `desk data fetch` first.")
    signal = train_signals(frame, spec)
    result = run_backtest(
        frame, signal, symbol=symbol, exchange=settings.exchange, timeframe=settings.timeframe,
        costs=settings.costs, policy=RiskPolicy(), strategy_id=spec.strategy_id,
        dataset_hash=frame_fingerprint(frame),
    )
    exp_id = record_backtest(
        db, result, experiment_kind="backtest", strategy_id=spec.strategy_id,
        config={
            "phase": "exploratory_in_sample", "full_sample": True,
            "family": strategy_family(spec.template),
            "signal_mode": "walk_forward_causal" if is_ml_template(spec.template) else "rule_causal",
        },
        notes="Exploratory full-sample backtest; NOT out-of-sample validation",
    )
    m = result.metrics
    print(f"IN-SAMPLE BACKTEST ONLY (not validation): {spec.strategy_id} on {symbol} {settings.timeframe}")
    if is_ml_template(spec.template):
        print("ML signal: causal walk-forward refits over the full sample (not a frozen train-only holdout model).")
    print(f"Experiment: {exp_id} | bars={m['bars']} | period={iso_utc(frame['ts'].iloc[0])} -> {iso_utc(frame['ts'].iloc[-1])}")
    print(f"Return: {_pct(m['total_return'])} | CAGR: {_pct(m['cagr'])} | Sharpe: {_fmt(m['sharpe'], 3)} | Sortino: {_fmt(m['sortino'], 3)}")
    print(f"Max drawdown: {_pct(m['max_drawdown'])} | Volatility: {_pct(m['volatility'])} | Calmar: {_fmt(m['calmar'], 3)}")
    print(f"Closed trades: {m['trades_closed']} | Hit rate: {_pct(m['hit_rate'])} | Exposure: {_pct(m['exposure'])} | Turnover: {_fmt(m['turnover'], 3)}")
    print(f"Fees paid: {_fmt(m['fees_paid'], 6)} | Slippage paid: {_fmt(m['slippage_paid'], 6)} | Benchmark return: {_pct(m['benchmark_return'])}")
    print(f"Costs: fee={settings.costs.fee_bps} bps, slippage={settings.costs.slippage_bps} bps, impact coeff={settings.costs.impact_coeff_bps} bps capped at {settings.costs.max_impact_bps} bps.")
    return 0


def _print_validation(result: dict[str, Any]) -> None:
    m = result["metrics"]
    print(f"Validation {result['validation_id']} | strategy={result['strategy_id']} family={result.get('family', 'rule')} symbol={result['symbol']} | {'PASSED' if result['passed'] else 'FAILED'}")
    if result.get("ml_error"):
        print(f"ML error: {result['ml_error']}")
    print(f"Holdout: {iso_utc(result['holdout_start_ts'])} -> {iso_utc(result['holdout_end_ts'])} | experiment={result['experiment_id']}")
    print(f"Holdout return={_pct(m['total_return'])} Sharpe={_fmt(m['sharpe'], 3)} maxDD={_pct(m['max_drawdown'])} trades={m['trades_closed']} benchmark={_pct(m['benchmark_return'])}")
    print(f"Independent simulator match: {result['engine_comparison']['matched']} (equity rel diff {result['engine_comparison']['final_equity_rel_diff']:.3e})")
    for g in result["gates"]:
        print(f"  [{'PASS' if g['passed'] else 'FAIL'}] {g['name']}: {g['detail']} value={g['value']} threshold={g['threshold']}")


def _cmd_validate_run(args, settings: Settings, db: Database) -> int:
    result = validate_from_db(settings, db, strategy_id=args.strategy_id, symbol=args.symbol or settings.symbols[0])
    _print_validation(result)
    return 0


def _cmd_research_run(args, settings: Settings, db: Database) -> int:
    templates = [t.strip() for t in args.templates.split(",") if t.strip()] if args.templates else None
    result = run_research(
        settings, db, symbols=_parse_symbols(args.symbols), templates=templates, seed=args.seed,
        max_candidates=args.max_candidates, include_ml=bool(args.include_ml), progress=print,
    )
    print("")
    for v in result["validations"]:
        _print_validation(v)
        print("")
    s = result["summary"]
    print(f"Research experiment: {result['research_experiment_id']}")
    print(f"Candidates={s['n_candidates']} validations={s['n_validations']} passed={s['n_passed']} skipped_symbols={s['symbols_skipped']}")
    if not result["validations"]:
        print("No candidate met the training trade-count gate; nothing was validated. No performance is claimed.")
    return 0


def _print_paper_summary(summary: dict[str, Any]) -> None:
    print(f"Paper cycle @ {iso_utc(summary['ts'])}: status={summary['status']} account={summary['account_id']}")
    if summary["status"] == "aborted":
        print(f"Aborted: {summary['reason']}")
        return
    print(
        f"Equity={_fmt(summary['equity'], 2)} cash={_fmt(summary['cash'], 2)} "
        f"exposure={_pct(summary['exposure'])} drawdown={_pct(summary['drawdown'])} halted={summary['halted']}"
    )
    print(f"Risk: approved={summary['approved']} new_entries_allowed={summary['new_entries_allowed']} reasons={'; '.join(summary['reasons'])}")
    print(f"Risk ages: quote_age={_fmt(summary['quote_age_seconds'], 1)}s bar_age={_fmt(summary['bar_age_seconds'], 1)}s")
    for sym, info in summary["signals"].items():
        print(
            f"  {sym}: strategy={info.get('strategy_id') or 'none'} signal={info.get('signal')} "
            f"desired={summary['desired_weights'].get(sym)} approved={summary['approved_weights'].get(sym)}"
        )
    if summary["fills"]:
        print("Fills (simulated):")
        for f in summary["fills"]:
            print(f"  {f['side'].upper()} {_fmt(f['quantity'], 8)} {f['symbol']} @ {_fmt(f['fill_price'], 6)} fee={_fmt(f['fee'], 4)}")
    else:
        print("Fills (simulated): none")
    for err in summary.get("errors", []):
        print(f"  feed error {err['symbol']}: {err['error']}", file=sys.stderr)


def _cmd_paper_init(args, settings: Settings, db: Database) -> int:
    account = ensure_account(db, settings.paper_account_id, settings.paper_starting_cash)
    print(f"Paper account {account['account_id']} ready with {_fmt(account['cash'], 2)} USDT simulated cash.")
    return 0


def _cmd_paper_step(args, settings: Settings, db: Database) -> int:
    trader = PaperTrader(settings, db, notifier=TelegramNotifier(db))
    try:
        summary = trader.step(symbols=_parse_symbols(args.symbols))
    finally:
        trader.close()
    _print_paper_summary(summary)
    return 0 if summary["status"] != "aborted" else 1


def _cmd_paper_status(args, settings: Settings, db: Database) -> int:
    account = db.query("SELECT * FROM paper_accounts WHERE account_id = ?", [settings.paper_account_id])
    if account.empty:
        print("No paper account yet. Run `desk paper init` or `desk paper step`.")
        return 0
    a = account.iloc[0].to_dict()
    snap = db.query(
        "SELECT * FROM paper_equity WHERE account_id = ? ORDER BY ts DESC LIMIT 1", [settings.paper_account_id]
    )
    print(f"Paper account: {a['account_id']} | started={iso_utc(a['created_at'])} | status={'HALTED' if a['halted'] else 'active'}")
    if a["halted"] and a.get("halt_reason"):
        print(f"Kill switch: {a['halt_reason']}")
    if not snap.empty:
        s = snap.iloc[0]
        ret = float(s["equity"]) / float(a["starting_cash"]) - 1 if float(a["starting_cash"]) else None
        print(
            f"Latest snapshot {iso_utc(s['ts'])}: equity={_fmt(s['equity'], 2)} ({_pct(ret)} since inception) "
            f"cash={_fmt(s['cash'], 2)} positions={_fmt(s['positions_value'], 2)} exposure={_pct(s['exposure'])} "
            f"hwm={_fmt(s['high_water_mark'], 2)} drawdown={_pct(s['drawdown'])}"
        )
    else:
        print(f"No equity snapshot yet. Cash={_fmt(a['cash'], 2)}.")
    positions = load_positions(db, settings.paper_account_id)
    if positions:
        print("Positions:")
        for sym, p in positions.items():
            print(f"  {sym}: qty={_fmt(p['quantity'], 8)} avg_entry={_fmt(p['avg_entry_price'], 6)} strategy={p['strategy_id']}")
    else:
        print("Positions: none")
    orders = db.query(
        "SELECT ts, side, symbol, status, quantity, fill_price, fee, reason FROM paper_orders WHERE account_id = ? ORDER BY ts DESC LIMIT 12",
        [settings.paper_account_id],
    )
    if not orders.empty:
        print("Recent orders:")
        for o in orders.to_dict(orient="records"):
            extra = f"price={_fmt(o['fill_price'], 6)} fee={_fmt(o['fee'], 4)}" if o["status"] == "filled" else f"reason={o['reason']}"
            print(f"  {iso_utc(o['ts'])} {o['status']:7s} {o['side']:4s} {o['symbol']:10s} qty={_fmt(o['quantity'], 8)} {extra}")
    trades = db.query(
        "SELECT COUNT(*) AS n, COALESCE(SUM(pnl), 0) AS pnl FROM paper_trades WHERE account_id = ?",
        [settings.paper_account_id],
    ).iloc[0]
    print(f"Realized paper lots: {int(trades['n'])} | realized PnL={_fmt(trades['pnl'], 2)} (simulated)")
    return 0


def _cmd_paper_run(args, settings: Settings, db: Database) -> int:
    trader = PaperTrader(settings, db, notifier=TelegramNotifier(db))
    symbols = _parse_symbols(args.symbols)
    max_cycles = 1 if args.once else int(args.max_cycles or 0)
    cycles = 0
    try:
        while True:
            if not args.no_refresh:
                refresh_symbols = tuple(dict.fromkeys([
                    *(symbols or settings.symbols),
                    *sorted(load_positions(db, settings.paper_account_id)),
                ]))
                refresh_days = max(1, int(args.refresh_days))
                try:
                    refresh = fetch_market_snapshot(
                        settings, db, symbols=refresh_symbols, days=refresh_days,
                        funding_days=refresh_days, include_tickers=False,
                    )
                    for err in refresh["errors"]:
                        print(
                            f"  refresh warning {err['kind']} {err['symbol']}: {err['error']}",
                            file=sys.stderr,
                        )
                except Exception as exc:  # noqa: BLE001 - keep the paper loop alive; stale-data guard still applies
                    print(f"  refresh warning: {type(exc).__name__}: {exc}", file=sys.stderr)
            summary = trader.step(symbols=symbols)
            _print_paper_summary(summary)
            print("-" * 60)
            cycles += 1
            if max_cycles and cycles >= max_cycles:
                break
            time.sleep(max(1.0, float(args.interval)))
    except KeyboardInterrupt:
        print("Paper loop stopped by user.")
    finally:
        trader.close()
    return 0


def _cmd_notify_test(args, settings: Settings, db: Database) -> int:
    notifier = TelegramNotifier(db)
    message = args.message or "Crypto research desk test notification. Research and paper trading only; no real orders."
    result = notifier.send(event_type="test", message=message, meta={"source": "cli"})
    print(f"Notification {result['notification_id']} channel={result['channel']} status={result['status']}")
    if result["status"] == "dry_run":
        print("Telegram is not configured; message was saved to the local notifications table (dry-run).")
        print("To send real messages, set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in your environment.")
    elif result.get("error"):
        print(f"Error: {result['error']}", file=sys.stderr)
        return 1
    return 0


def _cmd_report_daily(args, settings: Settings, db: Database) -> int:
    policy = RiskPolicy()
    report = generate_daily_report(settings, db, policy=policy)
    print(f"Daily report: {report['path']}")
    print(f"Report ID: {report['report_id']} | date={report['report_date']} | sections={report['n_sections']} | cutoff={iso_utc(report['as_of_ms'])}")
    if args.notify:
        notifier = TelegramNotifier(db)
        result = notifier.send(
            event_type="daily_report",
            message=format_report_notification(report["report_date"], report["markdown"], report["path"]),
            meta={"report_id": report["report_id"], "path": report["path"]},
        )
        print(f"Notification: channel={result['channel']} status={result['status']}")
    return 0


def _daily_kwargs(args) -> dict[str, Any]:
    templates = [t.strip() for t in args.templates.split(",") if t.strip()] if getattr(args, "templates", None) else None
    return {
        "days": getattr(args, "days", None),
        "funding_days": getattr(args, "funding_days", None),
        "templates": templates,
        "seed": getattr(args, "seed", 42),
        "max_candidates": getattr(args, "max_candidates", None),
        "include_ml": bool(getattr(args, "include_ml", False)),
        "skip_fetch": getattr(args, "skip_fetch", False),
        "skip_news": getattr(args, "skip_news", False),
        "skip_paper": getattr(args, "skip_paper", False),
    }


def _cmd_daily(args, settings: Settings, db: Database) -> int:
    summary = daily_research_pipeline(
        settings, db, progress=print, notifier=TelegramNotifier(db), **_daily_kwargs(args)
    )
    research = summary.get("research") or {}
    print("")
    print("DAILY RUN SUMMARY")
    print(f"Report: {summary['report']['path']}")
    if research and "summary" in research:
        s = research["summary"]
        print(f"Research: candidates={s['n_candidates']} validations={s['n_validations']} passed={s['n_passed']}")
        for v in research.get("validations", []):
            failed = [g["name"] for g in v["gates"] if not g["passed"]]
            print(
                f"  {v['symbol']} [{v.get('family', 'rule')}]: {v['strategy_id']} -> {'PASSED' if v['passed'] else 'FAILED: ' + ', '.join(failed)} "
                f"(holdout return {_pct(v['metrics']['total_return'])}, Sharpe {_fmt(v['metrics']['sharpe'], 2)}, "
                f"maxDD {_pct(v['metrics']['max_drawdown'])}, trades {v['metrics']['trades_closed']})"
            )
        if not research.get("validations"):
            print("  No strategy passed training eligibility; no validated strategy exists. This is a valid result.")
    paper = summary.get("paper") or {}
    if paper.get("skipped"):
        print("Paper: skipped")
    elif paper.get("status") == "error":
        print(f"Paper: failed ({paper.get('error')})")
    elif paper.get("status") == "aborted":
        print(f"Paper: aborted ({paper.get('reason')})")
    else:
        print(
            f"Paper: equity={_fmt(paper.get('equity'), 2)}, fills={len(paper.get('fills', []))}, "
            f"halted={paper.get('halted')}, positions={len(paper.get('positions', {}))}"
        )
    notif = summary.get("notification") or {}
    print(f"Telegram: channel={notif.get('channel')} status={notif.get('status')}")
    if summary.get("errors"):
        print(f"Completed with {len(summary['errors'])} recorded error(s):")
        for err in summary["errors"][:10]:
            print(f"  {err.get('step')}: {err.get('symbol') or err.get('source') or ''} {err.get('error')}".rstrip(), file=sys.stderr)
    return 0


def _cmd_schedule(args, settings: Settings, db: Database) -> int:
    try:
        run_scheduler(
            settings, db, at_utc=args.at, run_now=args.run_now,
            days=args.days, funding_days=args.funding_days, max_candidates=args.max_candidates,
            include_ml=bool(args.include_ml), skip_fetch=args.skip_fetch, notifier=TelegramNotifier(db),
        )
    except KeyboardInterrupt:
        print("Scheduler stopped by user.")
    return 0


def _cmd_serve(args, settings: Settings, db: Database) -> int:
    import os
    import threading

    from .web import create_server

    host = args.host or os.environ.get("DESK_BIND_HOST", "127.0.0.1")
    port = int(args.port if args.port is not None else os.environ.get("PORT", "8000"))
    schedule_at = args.schedule_at or os.environ.get("DESK_SCHEDULE_AT") or None
    paper_interval = float(args.paper_interval)
    paper_refresh_days = int(args.paper_refresh_days)

    if schedule_at:
        kwargs = {
            "include_ml": bool(args.include_ml),
            "skip_fetch": bool(args.skip_fetch),
            "skip_paper": bool(args.skip_paper),
        }

        def _scheduler() -> None:
            try:
                run_scheduler(
                    settings, db, at_utc=schedule_at, run_now=bool(args.run_now),
                    notifier=TelegramNotifier(db), **kwargs,
                )
            except Exception as exc:  # noqa: BLE001 - keep dashboard alive if scheduler fails
                print(f"dashboard scheduler stopped: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

        threading.Thread(target=_scheduler, name="desk-scheduler", daemon=True).start()

    def _paper_loop() -> None:
        try:
            run_paper_loop(
                settings,
                db,
                symbols=settings.symbols,
                interval=paper_interval,
                refresh_days=paper_refresh_days,
                notifier=TelegramNotifierFast(db),
                progress=lambda message: print(f"{message}", flush=True),
            )
        except Exception as exc:  # noqa: BLE001 - keep the dashboard alive if the paper loop crashes
            print(f"paper loop stopped: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=_paper_loop, name="desk-paper-loop", daemon=True).start()
    print(f"Continuous paper loop started (interval={paper_interval}s, refresh={paper_refresh_days}d)", flush=True)

    providers = None
    stop_automation = threading.Event()
    if not bool(getattr(args, "no_automation", False)):
        from .terminal.automation import automation_loop, ensure_default_rules
        from .terminal.providers import PublicProviders

        providers = PublicProviders()
        try:
            seeded = ensure_default_rules(db)
            if seeded:
                print(f"Seeded {seeded} automation rules (scans, alerts, reports, capped paper ticket orders; no live orders)", flush=True)
        except Exception as exc:  # noqa: BLE001 - keep the dashboard available if seeding fails
            print(f"automation seed warning: {type(exc).__name__}: {exc}", flush=True)
        threading.Thread(
            target=automation_loop,
            args=(settings, db, providers),
            kwargs={
                "stop_event": stop_automation,
                "poll_seconds": max(5.0, min(30.0, paper_interval)),
                "log": lambda message: print(message, flush=True),
            },
            name="desk-automation",
            daemon=True,
        ).start()
        print("Automation loop started (scheduled scans, alerts, and capped simulated paper ticket orders; no live orders).", flush=True)

    stop_live_sync = threading.Event()
    try:
        from .terminal.live import gateway_from_env
        from .terminal.live_sync import reconciliation_loop

        live_gateway = gateway_from_env()
        threading.Thread(
            target=reconciliation_loop,
            args=(settings, db, live_gateway),
            kwargs={
                "stop_event": stop_live_sync,
                "poll_seconds": max(5.0, min(30.0, float(settings.live_sync_interval_seconds) / 2.0)),
                "log": lambda message: print(message, flush=True),
            },
            name="desk-live-reconciliation",
            daemon=True,
        ).start()
        print("Read-only live reconciliation loop started (positions, open orders, fills, cash, credential health; no live orders).", flush=True)
    except Exception as exc:  # noqa: BLE001 - keep the dashboard available if the sync loop fails
        print(f"live reconciliation loop warning: {type(exc).__name__}: {exc}", flush=True)

    server = create_server(settings, host=host, port=port, db=db, providers=providers)
    print(f"TraderPro Terminal: http://{host}:{port}/ (health: /healthz, status: /api/status, classic: /classic)", flush=True)
    if schedule_at:
        print(f"Daily pipeline scheduler active at {schedule_at} UTC (run_now={bool(args.run_now)})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Dashboard stopped by user.")
    finally:
        stop_automation.set()
        stop_live_sync.set()
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="desk",
        description="Public-data multi-asset research and trading terminal. Paper trading by default; live routing is locked unless explicitly enabled.",
    )
    parser.add_argument("--data-dir", default=None, help="Directory for DuckDB data (default: ./data or DESK_DATA_DIR)")
    parser.add_argument("--report-dir", default=None, help="Directory for reports (default: ./reports or DESK_REPORT_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="Create DuckDB schema, directories, and paper account")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("status", help="Show stored data, experiments, validations, and paper state")
    p.set_defaults(func=_cmd_status)

    # data
    p_data = sub.add_parser("data", help="Market data commands")
    dsub = p_data.add_subparsers(dest="data_cmd", required=True)
    p = dsub.add_parser("fetch", help="Fetch public candles, funding rates, and live tickers")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--funding-days", type=int, default=None)
    p.add_argument("--symbols", default=None, help="Comma-separated, e.g. BTC/USDT,ETH/USDT")
    p.add_argument("--no-funding", action="store_true")
    p.add_argument("--no-tickers", action="store_true")
    p.set_defaults(func=_cmd_data_fetch)
    p = dsub.add_parser("verify", help="Refetch recent bars from the exchange and compare with DuckDB")
    p.add_argument("--symbols", default=None)
    p.add_argument("--bars", type=int, default=10)
    p.set_defaults(func=_cmd_data_verify)
    p = dsub.add_parser("quality", help="Show recent data-quality checks")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=_cmd_data_quality)

    # anomalies
    p_an = sub.add_parser("anomalies", help="Funding and volume anomaly commands")
    asub = p_an.add_subparsers(dest="anomalies_cmd", required=True)
    p = asub.add_parser("detect", help="Recompute anomalies from stored candles and funding")
    p.add_argument("--symbols", default=None)
    p.add_argument("--volume-window", type=int, default=168)
    p.add_argument("--volume-z", type=float, default=3.5)
    p.add_argument("--funding-window", type=int, default=90)
    p.add_argument("--funding-z", type=float, default=3.0)
    p.set_defaults(func=_cmd_anomalies_detect)
    p = asub.add_parser("list", help="List stored anomalies")
    p.add_argument("--kind", choices=["volume", "funding"], default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_anomalies_list)

    # news
    p_news = sub.add_parser("news", help="Public news and sentiment commands")
    nsub = p_news.add_subparsers(dest="news_cmd", required=True)
    p = nsub.add_parser("fetch", help="Fetch public RSS feeds and score sentiment")
    p.set_defaults(func=_cmd_news_fetch)
    p = nsub.add_parser("list", help="List stored articles and sentiment")
    p.add_argument("--limit", type=int, default=10)
    p.set_defaults(func=_cmd_news_list)

    # strategies
    p_str = sub.add_parser("strategies", help="Strategy registry commands")
    ssub = p_str.add_subparsers(dest="strategies_cmd", required=True)
    p = ssub.add_parser("generate", help="Generate a bounded candidate grid and register it")
    p.add_argument("--templates", default=None, help="Comma-separated template names")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-candidates", type=int, default=None)
    p.add_argument("--include-ml", action="store_true", help="Also generate optional ML candidates")
    p.set_defaults(func=_cmd_strategies_generate)
    p = ssub.add_parser("list", help="List registered strategies")
    p.add_argument("--status", default=None)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_strategies_list)

    # backtest
    p_bt = sub.add_parser("backtest", help="Backtest commands (exploratory in-sample runs)")
    bsub = p_bt.add_subparsers(dest="backtest_cmd", required=True)
    p = bsub.add_parser("run", help="Run and record a full-sample in-sample backtest")
    p.add_argument("--strategy-id", required=True)
    p.add_argument("--symbol", default=None)
    p.set_defaults(func=_cmd_backtest_run)

    # validate
    p_val = sub.add_parser("validate", help="Independent holdout validation commands")
    vsub = p_val.add_subparsers(dest="validate_cmd", required=True)
    p = vsub.add_parser("run", help="Run holdout validation for one strategy and symbol")
    p.add_argument("--strategy-id", required=True)
    p.add_argument("--symbol", default=None)
    p.set_defaults(func=_cmd_validate_run)

    # research
    p_res = sub.add_parser("research", help="Automated research commands")
    rsub = p_res.add_subparsers(dest="research_cmd", required=True)
    p = rsub.add_parser("run", help="Generate, screen on train, select, and validate on holdout")
    p.add_argument("--symbols", default=None)
    p.add_argument("--templates", default=None)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-candidates", type=int, default=None)
    p.add_argument("--include-ml", action="store_true", help="Add optional ML candidates; rules stay the baseline")
    p.set_defaults(func=_cmd_research_run)

    # paper
    p_pap = sub.add_parser("paper", help="Paper trading commands (simulation only)")
    psub = p_pap.add_subparsers(dest="paper_cmd", required=True)
    p = psub.add_parser("init", help="Initialize the paper account")
    p.set_defaults(func=_cmd_paper_init)
    p = psub.add_parser("step", help="Run one paper-trading cycle against public quotes")
    p.add_argument("--symbols", default=None)
    p.set_defaults(func=_cmd_paper_step)
    p = psub.add_parser("status", help="Show paper account, positions, and recent orders")
    p.set_defaults(func=_cmd_paper_status)
    p = psub.add_parser("run", help="Run paper cycles in a loop (simulation only)")
    p.add_argument("--interval", type=float, default=300.0, help="Seconds between cycles")
    p.add_argument("--max-cycles", type=int, default=0, help="Stop after N cycles (0 = run until Ctrl+C)")
    p.add_argument("--once", action="store_true", help="Run exactly one cycle")
    p.add_argument("--refresh-days", type=int, default=3, help="Recent candle/funding days refreshed before each cycle")
    p.add_argument("--no-refresh", action="store_true", help="Skip the per-cycle candle/funding refresh")
    p.add_argument("--symbols", default=None)
    p.set_defaults(func=_cmd_paper_run)

    # notify
    p_not = sub.add_parser("notify", help="Telegram notification commands")
    ntsub = p_not.add_subparsers(dest="notify_cmd", required=True)
    p = ntsub.add_parser("test", help="Send a test message (dry-run without Telegram env vars)")
    p.add_argument("--message", default=None)
    p.set_defaults(func=_cmd_notify_test)

    # report
    p_rep = sub.add_parser("report", help="Research report commands")
    rpsub = p_rep.add_subparsers(dest="report_cmd", required=True)
    p = rpsub.add_parser("daily", help="Generate the Markdown daily research report")
    p.add_argument("--notify", action="store_true", help="Also send it to Telegram (or dry-run outbox)")
    p.set_defaults(func=_cmd_report_daily)

    # daily pipeline
    p = sub.add_parser("daily", help="Run the full daily pipeline and write the report")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--funding-days", type=int, default=None)
    p.add_argument("--templates", default=None)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--max-candidates", type=int, default=None)
    p.add_argument("--include-ml", action="store_true", help="Add optional ML candidates; rules stay the baseline")
    p.add_argument("--skip-fetch", action="store_true")
    p.add_argument("--skip-news", action="store_true")
    p.add_argument("--skip-paper", action="store_true")
    p.set_defaults(func=_cmd_daily)

    p = sub.add_parser("schedule", help="Run the daily pipeline automatically at a UTC time each day")
    p.add_argument("--at", default="06:00", help="UTC time HH:MM (default 06:00)")
    p.add_argument("--run-now", action="store_true")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--funding-days", type=int, default=None)
    p.add_argument("--max-candidates", type=int, default=None)
    p.add_argument("--include-ml", action="store_true", help="Add optional ML candidates; rules stay the baseline")
    p.add_argument("--skip-fetch", action="store_true")
    p.set_defaults(func=_cmd_schedule)

    # web dashboard / container service
    p = sub.add_parser("serve", help="Run the TraderPro Terminal, continuous paper loop, and automation loop")
    p.add_argument("--host", default=None, help="Bind host (default: DESK_BIND_HOST or 127.0.0.1)")
    p.add_argument("--port", type=int, default=None, help="Bind port (default: PORT or 8000)")
    p.add_argument("--schedule-at", default=None, help="UTC HH:MM for daily pipeline in a background thread")
    p.add_argument("--run-now", action="store_true", help="Run the daily pipeline once when serve starts")
    p.add_argument("--include-ml", action="store_true", help="Include optional ML candidates")
    p.add_argument("--skip-fetch", action="store_true")
    p.add_argument("--skip-paper", action="store_true")
    p.add_argument("--paper-interval", type=float, default=300.0, help="Seconds between paper cycles (default 300)")
    p.add_argument("--paper-refresh-days", type=int, default=3, help="Recent candle/funding days fetched before each paper cycle (default 3)")
    p.add_argument("--no-automation", action="store_true", help="Do not start the terminal automation loop (default: enabled)")
    p.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        settings = _settings_for(args)
        settings.ensure_dirs()
        db = Database(settings.db_path)
        try:
            return int(args.func(args, settings, db))
        finally:
            db.close()
    except KeyboardInterrupt:
        print("Stopped by user.")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
