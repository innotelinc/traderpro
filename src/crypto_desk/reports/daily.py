"""Daily research report. Every number comes from DuckDB; empty sections say so."""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd

from ..config import Settings
from ..db import Database
from ..news.service import news_summary
from ..risk.policy import RiskPolicy
from ..strategies.ml import ML_TEMPLATE_FIXED
from ..strategies.specs import ML_TEMPLATE, strategy_family
from ..utils import date_utc, funding_symbol_for, iso_utc, new_id, timeframe_to_ms, utc_now_ms

DAY_MS = 86_400_000


def _f(value: Any, digits: int = 2, suffix: str = "") -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    return f"{x:,.{digits}f}{suffix}"


def _price(value: Any) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    if abs(x) >= 1000:
        return f"{x:,.2f}"
    if abs(x) >= 1:
        return f"{x:,.4f}"
    return f"{x:,.6f}"


def _pct(value: Any, digits: int = 2) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    return f"{x * 100:.{digits}f}%"


def _signed_pct(value: Any, digits: int = 2) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    return f"{x * 100:+.{digits}f}%"


def _usd(value: Any, digits: int = 2) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    return f"${x:,.{digits}f}"


def _compact_usd(value: Any) -> str:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return "n/a"
    if not math.isfinite(x):
        return "n/a"
    sign = "-" if x < 0 else ""
    ax = abs(x)
    if ax >= 1e9:
        return f"{sign}${ax / 1e9:.2f}B"
    if ax >= 1e6:
        return f"{sign}${ax / 1e6:.2f}M"
    if ax >= 1e3:
        return f"{sign}${ax / 1e3:.2f}K"
    return f"{sign}${ax:.2f}"


def _cell(value: Any) -> str:
    text = "n/a" if value is None else str(value)
    if isinstance(value, float) and not math.isfinite(value):
        text = "n/a"
    return text.replace("|", "\\|").replace("\n", " ").strip()


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    if not rows:
        return "_None._"
    out = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        out.append("| " + " | ".join(_cell(v) for v in row) + " |")
    return "\n".join(out)


def _loads(text: Any, default: Any) -> Any:
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


def _latest_validation_by_symbol(db: Database, now: int) -> tuple[list[dict[str, Any]], int, int]:
    """Latest validation per (symbol, strategy family), so rules and ML compare side by side."""
    frame = db.query(
        "SELECT v.*, s.template AS strategy_template FROM validations v "
        "LEFT JOIN strategies s ON s.strategy_id = v.strategy_id "
        "WHERE v.created_at <= ? ORDER BY v.created_at DESC, v.validation_id DESC",
        [now],
    )
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    total = len(frame)
    passed_count = 0
    for row in frame.to_dict(orient="records"):
        if bool(row["passed"]):
            passed_count += 1
        fam = strategy_family(str(row.get("strategy_template") or ""))
        row["family"] = "ML" if fam == "ml" else "Rule"
        latest.setdefault((row["symbol"], fam), row)
    ordered = [latest[k] for k in sorted(latest, key=lambda k: (k[0], 0 if k[1] == "ml" else 1))]
    return ordered, total, passed_count


def generate_daily_report(
    settings: Settings,
    db: Database,
    *,
    as_of_ms: int | None = None,
    report_date: str | None = None,
    policy: RiskPolicy | None = None,
) -> dict[str, Any]:
    """Build and save the Markdown daily report. Returns metadata and the Markdown text."""
    now = int(as_of_ms if as_of_ms is not None else utc_now_ms())
    rdate = report_date or date_utc(now)
    tf_ms = timeframe_to_ms(settings.timeframe)
    policy = policy or RiskPolicy()
    generated_at = utc_now_ms()
    since_24h = now - DAY_MS

    # ---------------- market data ----------------
    coverage_frame = db.query(
        """
        SELECT exchange, symbol, timeframe, COUNT(*) AS n_rows, MIN(ts) AS first_ts, MAX(ts) AS last_ts,
               MAX(fetched_at) AS fetched_at
        FROM candles
        WHERE exchange = ? AND timeframe = ? AND ts + ? <= ?
        GROUP BY exchange, symbol, timeframe
        """,
        [settings.exchange, settings.timeframe, tf_ms, now],
    )
    coverage = {row["symbol"]: row for row in coverage_frame.to_dict(orient="records")}
    market_rows: list[dict[str, Any]] = []
    for symbol in settings.symbols:
        last_frame = db.query(
            """
            SELECT ts, close, volume, quote_volume FROM candles
            WHERE exchange = ? AND symbol = ? AND timeframe = ? AND ts + ? <= ?
            ORDER BY ts DESC LIMIT 1
            """,
            [settings.exchange, symbol, settings.timeframe, tf_ms, now],
        )
        row: dict[str, Any] = {
            "symbol": symbol, "has_candles": not last_frame.empty, "last_ts": None, "close": None,
            "return_24h": None, "bar_age_hours": None, "ticker": None, "funding": None,
        }
        if not last_frame.empty:
            last_ts = int(last_frame.iloc[0]["ts"])
            close = float(last_frame.iloc[0]["close"])
            row.update({"last_ts": last_ts, "close": close, "bar_age_hours": max(0.0, (now - (last_ts + tf_ms)) / 3_600_000)})
            prev = db.query(
                """
                SELECT close FROM candles
                WHERE exchange = ? AND symbol = ? AND timeframe = ? AND ts <= ?
                ORDER BY ts DESC LIMIT 1
                """,
                [settings.exchange, symbol, settings.timeframe, last_ts - DAY_MS],
            )
            if not prev.empty and float(prev.iloc[0]["close"]) > 0:
                row["return_24h"] = close / float(prev.iloc[0]["close"]) - 1.0
        ticker = db.query(
            "SELECT ts, bid, ask, last FROM tickers WHERE exchange = ? AND symbol = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
            [settings.exchange, symbol, now],
        )
        if not ticker.empty:
            row["ticker"] = ticker.iloc[0].to_dict()
        fsym = funding_symbol_for(symbol) if settings.funding_exchange == "okx" else symbol
        funding = db.query(
            "SELECT ts, rate, mark_price FROM funding_rates WHERE exchange = ? AND symbol = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
            [settings.funding_exchange, fsym, now],
        )
        if not funding.empty:
            row["funding"] = funding.iloc[0].to_dict()
            row["funding_symbol"] = fsym
        market_rows.append(row)

    # ---------------- anomalies ----------------
    anomalies = db.query(
        "SELECT * FROM anomalies WHERE available_at <= ? ORDER BY available_at DESC, ABS(score) DESC LIMIT 15",
        [now],
    ).to_dict(orient="records")
    anomaly_counts = db.query(
        """
        SELECT kind, COUNT(*) AS n FROM anomalies WHERE available_at > ? AND available_at <= ? GROUP BY kind
        """,
        [since_24h, now],
    )
    anom_24h = {r["kind"]: int(r["n"]) for r in anomaly_counts.to_dict(orient="records")}
    latest_anomaly_ts = db.scalar("SELECT MAX(available_at) FROM anomalies WHERE available_at <= ?", [now])

    # ---------------- news ----------------
    news_24h = news_summary(db, since_ms=since_24h, until_ms=now)
    news_recent = db.query(
        "SELECT published_at, source, sentiment, sentiment_label, title, url FROM news_articles "
        "WHERE published_at <= ? ORDER BY published_at DESC, article_id LIMIT 6",
        [now],
    ).to_dict(orient="records")
    sentiment_bucket_count = int(db.scalar("SELECT COUNT(*) FROM sentiment_buckets WHERE bucket_end_ts <= ?", [now]) or 0)

    # ---------------- strategies / validation ----------------
    strategy_counts = {
        r["status"]: int(r["n"])
        for r in db.query(
            "SELECT status, COUNT(*) AS n FROM strategies WHERE created_at <= ? GROUP BY status", [now]
        ).to_dict(orient="records")
    }
    experiment_counts = {
        r["kind"]: int(r["n"])
        for r in db.query(
            "SELECT kind, COUNT(*) AS n FROM experiments WHERE created_at <= ? GROUP BY kind", [now]
        ).to_dict(orient="records")
    }
    latest_validations, total_validations, passed_validations = _latest_validation_by_symbol(db, now)
    train_top = db.query(
        """
        SELECT symbol, strategy_id, strategy_template, total_return, sharpe, max_drawdown, trades_closed
        FROM (
            SELECT e.symbol, b.strategy_id, s.template AS strategy_template, b.total_return, b.sharpe,
                   b.max_drawdown, b.trades_closed,
                   ROW_NUMBER() OVER (
                       PARTITION BY e.symbol, b.strategy_id
                       ORDER BY e.created_at DESC, e.experiment_id DESC
                   ) AS rn
            FROM experiments e
            JOIN backtest_results b ON e.experiment_id = b.experiment_id
            LEFT JOIN strategies s ON s.strategy_id = b.strategy_id
            WHERE e.kind = 'train_selection' AND e.created_at <= ?
        )
        WHERE rn = 1
        ORDER BY sharpe DESC, total_return DESC LIMIT 5
        """,
        [now],
    ).to_dict(orient="records")
    for row in train_top:
        fam = strategy_family(str(row.get("strategy_template") or ""))
        row["family"] = "ML" if fam == "ml" else "Rule"

    # ---------------- paper account ----------------
    account_frame = db.query(
        "SELECT * FROM paper_accounts WHERE account_id = ? AND created_at <= ?",
        [settings.paper_account_id, now],
    )
    account = account_frame.iloc[0].to_dict() if not account_frame.empty else None
    paper_snapshot = None
    paper_positions: list[dict[str, Any]] = []
    paper_fills: list[dict[str, Any]] = []
    realized = {"n": 0, "pnl": 0.0, "wins": 0}
    skipped_orders = 0
    if account is not None:
        snap = db.query(
            "SELECT * FROM paper_equity WHERE account_id = ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
            [settings.paper_account_id, now],
        )
        paper_snapshot = snap.iloc[0].to_dict() if not snap.empty else None
        paper_positions = db.query(
            "SELECT symbol, quantity, avg_entry_price, strategy_id FROM paper_positions "
            "WHERE account_id = ? AND entry_ts <= ? ORDER BY symbol",
            [settings.paper_account_id, now],
        ).to_dict(orient="records")
        paper_fills = db.query(
            "SELECT ts, side, symbol, quantity, fill_price, fee, reason FROM paper_orders "
            "WHERE account_id = ? AND status = 'filled' AND ts <= ? ORDER BY ts DESC LIMIT 10",
            [settings.paper_account_id, now],
        ).to_dict(orient="records")
        skipped_orders = int(db.scalar(
            "SELECT COUNT(*) FROM paper_orders WHERE account_id = ? AND status = 'skipped' AND ts <= ?",
            [settings.paper_account_id, now],
        ) or 0)
        trades_frame = db.query(
            "SELECT pnl FROM paper_trades WHERE account_id = ? AND exit_ts <= ?", [settings.paper_account_id, now]
        )
        if not trades_frame.empty:
            realized = {
                "n": int(len(trades_frame)),
                "pnl": float(trades_frame["pnl"].astype(float).sum()),
                "wins": int((trades_frame["pnl"].astype(float) > 0).sum()),
            }
    risk_decisions = db.query(
        "SELECT ts, source, approved, halted, new_entries_allowed, reasons_json FROM risk_decisions "
        "WHERE ts <= ? ORDER BY ts DESC LIMIT 5",
        [now],
    ).to_dict(orient="records")
    risk_events = db.query(
        "SELECT ts, account_id, event_type, severity, message FROM risk_events WHERE ts <= ? ORDER BY ts DESC LIMIT 5",
        [now],
    ).to_dict(orient="records")

    # ---------------- build sections ----------------
    sections: list[tuple[str, str]] = []

    summary_lines = [
        f"- Symbols with closed candles: **{sum(1 for r in market_rows if r['has_candles'])} of {len(settings.symbols)}**.",
        f"- Anomalies available in the last 24h: **{anom_24h.get('volume', 0)} volume**, **{anom_24h.get('funding', 0)} funding**.",
    ]
    if news_24h["n_articles"]:
        summary_lines.append(
            f"- News published in the last 24h: **{news_24h['n_articles']}** articles; mean lexicon sentiment "
            f"**{_f(news_24h['mean_sentiment'], 3)}**."
        )
    else:
        summary_lines.append("- News published in the last 24h: **0** articles stored.")
    summary_lines.append(
        f"- Strategies registered: **{sum(strategy_counts.values())}** "
        f"(validated {strategy_counts.get('validated', 0)}, not validated {strategy_counts.get('not_validated', 0)}, "
        f"candidate {strategy_counts.get('candidate', 0)})."
    )
    summary_lines.append(
        f"- Holdout validations recorded: **{total_validations}**; passing: **{passed_validations}**."
    )
    if paper_snapshot is not None and account is not None:
        start_cash = float(account["starting_cash"]) if account else 0.0
        eq = float(paper_snapshot["equity"])
        summary_lines.append(
            f"- Paper account equity: **{_usd(eq)}** (return since inception {_signed_pct(eq / start_cash - 1 if start_cash else None)}), "
            f"status **{'HALTED' if account['halted'] else 'active'}**."
        )
    elif account is not None:
        summary_lines.append("- Paper account exists, but no equity snapshot has been recorded yet.")
    else:
        summary_lines.append("- Paper account has not been started. No paper trades yet.")
    sections.append(("Executive summary", "\n".join(summary_lines)))

    # --- market data ---
    market_table_rows = []
    for r in market_rows:
        ticker = r.get("ticker")
        quote = f"{_price(ticker['bid'])} / {_price(ticker['ask'])}" if ticker else "n/a"
        funding = r.get("funding")
        funding_txt = (
            f"{_f(funding['rate'] * 10_000, 3)} bps ({_pct(funding['rate'] * 3 * 365, 1)} annualized)"
            if funding else "n/a"
        )
        market_table_rows.append(
            [
                r["symbol"],
                _price(r["close"]) if r["has_candles"] else "n/a",
                iso_utc(r["last_ts"], "minutes") if r["last_ts"] else "n/a",
                _signed_pct(r["return_24h"]) if r["return_24h"] is not None else "n/a",
                funding_txt,
                quote,
            ]
        )
    provenance_rows = []
    for r in market_rows:
        cov = coverage.get(r["symbol"])
        if cov and cov["n_rows"]:
            provenance_rows.append(
                [
                    r["symbol"], settings.exchange, settings.timeframe, int(cov["n_rows"]),
                    iso_utc(int(cov["first_ts"]), "minutes"), iso_utc(int(cov["last_ts"]), "minutes"),
                    iso_utc(int(cov["fetched_at"]), "minutes"),
                ]
            )
        else:
            provenance_rows.append([r["symbol"], settings.exchange, settings.timeframe, 0, "n/a", "n/a", "n/a"])
    market_md = (
        f"Closed candles only, at or before {iso_utc(now)} UTC. 24h return compares the latest close with the "
        "last close at least 24 hours earlier. Funding is from public "
        f"{settings.funding_exchange.upper()} swap history; annualized assumes 3 settlements per day.\n\n"
        + _table(["Symbol", "Last close", "Last bar (UTC open)", "24h return", "Latest funding", "Latest bid / ask"], market_table_rows)
        + "\n\n**Data provenance (last fetch)**\n\n"
        + _table(["Symbol", "Exchange", "Timeframe", "Closed bars", "First bar", "Last bar", "Last fetched"], provenance_rows)
        + "\n\nNote: `quote_volume` is derived as venue base volume times bar close when the public OHLCV feed omits "
          "quote volume. Base volume and prices are venue values."
    )
    if not any(r["has_candles"] for r in market_rows):
        market_md = "No closed candle data is stored for the configured symbols yet.\n\n" + market_md
    sections.append(("1. Market data", market_md))

    # --- anomalies ---
    anom_rows = []
    for a in anomalies:
        value_txt = _compact_usd(a["value"]) if a["kind"] == "volume" else f"{_f(a['value'] * 10_000, 3)} bps"
        base_txt = _compact_usd(a["baseline"]) if a["kind"] == "volume" else f"{_f(a['baseline'] * 10_000, 3)} bps"
        anom_rows.append(
            [
                iso_utc(a["available_at"], "minutes"), a["kind"], a["symbol"], a["direction"],
                value_txt, _f(a["score"], 2), base_txt, _f(a["threshold"], 1), a["method"],
            ]
        )
    anomalies_md = (
        f"Last 24h counts: volume **{anom_24h.get('volume', 0)}**, funding **{anom_24h.get('funding', 0)}**. "
        f"Latest available anomaly: {iso_utc(latest_anomaly_ts, 'minutes') if latest_anomaly_ts else 'n/a'}.\n\n"
        + _table(["Available (UTC)", "Kind", "Symbol", "Direction", "Value", "Robust z", "Prior median", "Threshold", "Method"], anom_rows)
        + "\n\nScoring uses a robust z-score (median / MAD) against strictly prior observations. `available_at` is the "
          "bar close for volume and the settlement time for funding."
    )
    if not anomalies:
        anomalies_md = "No anomalies are recorded at or before this cutoff.\n\n" + anomalies_md
    sections.append(("2. Funding and volume anomalies", anomalies_md))

    # --- news & sentiment ---
    news_rows = [
        [
            iso_utc(n["published_at"], "minutes"), n["source"], _f(n["sentiment"], 3),
            n["sentiment_label"], (n["title"][:120] + ("..." if len(n["title"]) > 120 else "")),
        ]
        for n in news_recent
    ]
    news_md = (
        f"Published in the last 24h: **{news_24h['n_articles']}** articles "
        f"(positive {news_24h['positive']}, negative {news_24h['negative']}, neutral {news_24h['neutral']}); "
        f"mean score **{_f(news_24h['mean_sentiment'], 3)}**.\n\n"
        "Scores come from a transparent finance/crypto lexicon applied to headline and summary, with local negation "
        "handling. Score range is -1 to +1; labels use a +/-0.15 threshold.\n\n"
        + _table(["Published (UTC)", "Source", "Score", "Label", "Headline"], news_rows)
        + f"\n\nCausal sentiment buckets stored: **{sentiment_bucket_count}** hourly bucket(s). A bucket becomes usable "
          "only after `max(published_at, first fetched_at)`; backtests never see news before it was first fetched."
    )
    if not news_recent and news_24h["n_articles"] == 0:
        news_md = "No news articles are stored at or before this cutoff.\n\n" + news_md
    sections.append(("3. News and sentiment", news_md))

    # --- strategies and validation ---
    val_rows = []
    for v in latest_validations:
        metrics = _loads(v.get("metrics_json"), {})
        hold = metrics.get("holdout") or {}
        gates = _loads(v.get("gates_json"), [])
        failed = [g.get("name", "gate") for g in gates if not g.get("passed")]
        gate_txt = "PASS" if v["passed"] else ("FAIL: " + ", ".join(failed[:3]) + ("..." if len(failed) > 3 else ""))
        val_rows.append(
            [
                v["symbol"], v.get("family", "Rule"), v["strategy_id"],
                f"{iso_utc(v['holdout_start_ts'], 'minutes')} to {iso_utc(v['holdout_end_ts'], 'minutes')}",
                _signed_pct(hold.get("total_return")), _f(hold.get("sharpe"), 2), _pct(hold.get("max_drawdown")),
                _signed_pct(hold.get("benchmark_return")), int(hold.get("trades_closed") or 0), gate_txt,
                int(v.get("n_candidates") or 0),
            ]
        )
    train_rows = [
        [
            t["symbol"], t.get("family") or "Rule", t["strategy_id"], _signed_pct(t["total_return"]),
            _f(t["sharpe"], 2), _pct(t["max_drawdown"]), int(t["trades_closed"] or 0),
        ]
        for t in train_top
    ]
    engine_notes = []
    for v in latest_validations:
        metrics = _loads(v.get("metrics_json"), {})
        comp = metrics.get("engine_comparison") or {}
        engine_notes.append(
            f"- {v['symbol']} [{v.get('family', 'Rule')}] `{v['strategy_id']}`: "
            f"independent simulator match = **{bool(comp.get('matched'))}**"
        )
    exp_counts_txt = ", ".join(f"{k}: {v}" for k, v in sorted(experiment_counts.items())) or "none"
    strategy_md = (
        "**Latest holdout validation per symbol and strategy family** (untouched chronological holdout; all gates "
        "must pass). Rule templates are the baseline; optional ML candidates must pass the same gates and paper "
        "eligibility rules.\n\n"
        + _table(
            ["Symbol", "Family", "Strategy", "Holdout window (UTC)", "Return", "Sharpe", "Max DD", "Buy-and-hold", "Trades", "Gates", "Candidates"],
            val_rows,
        )
        + f"\n\nValidations recorded: **{total_validations}**; passing: **{passed_validations}**. "
          "A strategy is marked validated only when every gate passes: enough holdout bars, independent simulator "
          "agreement, minimum closed trades, positive return after costs, Sharpe threshold, drawdown limit, and beating "
          "the cost-adjusted buy-and-hold benchmark.\n\n"
        + ("**Independent simulator cross-check (latest per symbol and family)**\n\n" + "\n".join(engine_notes) + "\n\n" if engine_notes else "")
        + "**In-sample training screen: top 5 by training Sharpe**\n\n"
        + _table(["Symbol", "Family", "Strategy", "Train return", "Train Sharpe", "Train max DD", "Closed trades"], train_rows)
        + "\n\nIn-sample training results are used only to select one candidate per symbol and family. They are **not** "
          "evidence of out-of-sample performance. When ML is enabled, the best eligible rule candidate and the best "
          "eligible ML candidate are each validated on the same holdout. Every training and holdout simulation is "
          "stored in the experiments tables.\n\n"
        f"Experiments recorded up to cutoff: {exp_counts_txt}. Strategy registry: {strategy_counts or 'empty'}."
    )
    sections.append(("4. Strategy research and validation", strategy_md))

    # --- paper trading ---
    if account is None:
        paper_md = (
            "No paper account exists yet. Paper trading starts only when a strategy passes holdout validation. "
            "No real orders are ever placed."
        )
    else:
        start_cash = float(account["starting_cash"])
        if paper_snapshot is not None:
            eq = float(paper_snapshot["equity"])
            ret = eq / start_cash - 1.0 if start_cash else None
            account_lines = [
                f"- Equity: **{_usd(eq)}**; return since inception: **{_signed_pct(ret)}** (simulated).",
                f"- Cash: **{_usd(paper_snapshot['cash'])}**; positions value: **{_usd(paper_snapshot['positions_value'])}**; "
                f"exposure: **{_pct(paper_snapshot['exposure'])}**.",
                f"- High-water mark: **{_usd(paper_snapshot['high_water_mark'])}**; drawdown: **{_pct(paper_snapshot['drawdown'])}**.",
                f"- Account status: **{'HALTED' if account['halted'] else 'active'}**"
                + (f" ({account['halt_reason']})" if account["halted"] and account.get("halt_reason") else "")
                + f". Last snapshot: {iso_utc(paper_snapshot['ts'], 'minutes')} UTC.",
                f"- Realized paper lots: **{realized['n']}**; realized PnL: **{_usd(realized['pnl'])}**; "
                f"winning lots: **{realized['wins']}**.",
            ]
        else:
            account_lines = [f"- Account starting cash: **{_usd(start_cash)}**. No equity snapshot recorded yet."]
        pos_rows = [
            [p["symbol"], _f(p["quantity"], 8), _price(p["avg_entry_price"]), p["strategy_id"] or "n/a"] for p in paper_positions
        ]
        fill_rows = [
            [
                iso_utc(f["ts"], "minutes"), f["side"], f["symbol"], _f(f["quantity"], 8),
                _price(f["fill_price"]), _usd(f["fee"], 4), f["reason"],
            ]
            for f in paper_fills
        ]
        paper_md = (
            "\n".join(account_lines)
            + "\n\n**Open paper positions**\n\n"
            + _table(["Symbol", "Quantity", "Avg entry price", "Strategy"], pos_rows)
            + "\n\n**Recent simulated fills (latest 10)**\n\n"
            + _table(["Time (UTC)", "Side", "Symbol", "Quantity", "Fill price", "Fee", "Reason"], fill_rows)
            + f"\n\nSkipped paper orders recorded: **{skipped_orders}**. "
              "Paper fills use public top-of-book bid/ask plus configured costs. This is a simulation. No real orders "
              "are placed, and no funded account is accessed."
        )
    sections.append(("5. Paper trading", paper_md))

    # --- risk ---
    policy_rows = [
        ["Max weight per symbol", _pct(policy.max_symbol_weight)],
        ["Max gross exposure", _pct(policy.max_gross_exposure)],
        ["Min cash weight", _pct(policy.min_cash_weight)],
        ["Target annual volatility", _pct(policy.target_annual_vol)],
        ["Max drawdown (kill switch)", _pct(policy.max_drawdown)],
        ["Max daily loss", _pct(policy.max_daily_loss)],
        ["Max order notional per step", _pct(policy.max_order_notional_pct)],
        ["Max quote age", f"{_f(policy.max_quote_age_seconds, 0)} s"],
        ["Max bar age", f"{_f(policy.max_bar_age_seconds, 0)} s"],
    ]
    decision_rows = [
        [
            iso_utc(d["ts"], "minutes"), d["source"], "yes" if d["approved"] else "no",
            "yes" if d["halted"] else "no", "yes" if d["new_entries_allowed"] else "no",
            "; ".join(str(x) for x in _loads(d["reasons_json"], []))[:160],
        ]
        for d in risk_decisions
    ]
    event_rows = [
        [iso_utc(e["ts"], "minutes"), e["event_type"], e["severity"], e["message"]] for e in risk_events
    ]
    risk_md = (
        "Risk limits are enforced by the separate `crypto_desk.risk` module. It imports no strategy or execution code; "
        "the backtester and paper trader call it as a control layer.\n\n"
        + _table(["Policy setting", "Value"], policy_rows)
        + "\n\n**Latest risk decisions**\n\n"
        + _table(["Time (UTC)", "Source", "Approved", "Halted", "New entries", "Reasons"], decision_rows)
        + "\n\n**Recent risk events**\n\n"
        + _table(["Time (UTC)", "Event", "Severity", "Message"], event_rows)
        + ("\n\nNo risk decisions recorded yet." if not risk_decisions else "")
    )
    sections.append(("6. Risk controls", risk_md))

    # --- methodology / limitations ---
    ml_fixed = ML_TEMPLATE_FIXED.get(ML_TEMPLATE, {})
    ml_l2 = float(ml_fixed.get("l2", 10.0))
    ml_hurdle = float(ml_fixed.get("cost_hurdle_bps", 50.0))
    methodology_md = "\n".join(
        [
            f"- Data: public {settings.exchange.upper()} spot candles and funding history through CCXT; public RSS feeds. "
            "No API keys, no account endpoints, no order endpoints.",
            f"- Costs in backtests: {_f(settings.costs.fee_bps, 1)} bps taker fee, {_f(settings.costs.slippage_bps, 1)} bps base "
            f"slippage, and up to {_f(settings.costs.max_impact_bps, 0)} bps square-root impact (coefficient "
            f"{_f(settings.costs.impact_coeff_bps, 1)} bps) using the previous bar's dollar volume.",
            "- Look-ahead control: only fully closed candles are stored; features at bar i use data through bar i close; "
            "backtest trades execute at bar i+1 open; funding and news merge on timestamps not after bar close; training "
            "selection never sees holdout rows.",
            "- Validation: one chronological train/holdout split per symbol; one candidate selected on training metrics; "
            "holdout is scored once with explicit gates and a separately coded event-driven simulator. When ML is "
            "enabled, the best eligible rule candidate (baseline) and the best eligible ML candidate are both validated "
            "on the same holdout with the same gates and paper eligibility rules.",
            f"- Machine learning: optional cost-aware L2 logistic regression on causal features (L2 penalty {ml_l2:g}). "
            f"The label requires the forward return over the horizon to clear a {ml_hurdle:g} bps round-trip cost "
            "hurdle, and a signal holds for the label horizon to avoid hourly churn. The training screen uses "
            "walk-forward refits on earlier rows only. The holdout uses one model fitted on the training window only "
            "(labels that end after the train boundary are excluded). Paper trading loads that frozen stored model "
            "artifact and never retrains on holdout or live data; a model that fails the gates is not eligible.",
            "- Holdout reuse: each validation scores its chronological holdout once, but changing the model after "
            "seeing earlier holdout results reuses the same historical split. Treat such results as research "
            "evidence, not a fresh out-of-sample test.",
            "- News sentiment is a lexicon baseline, not a language model. RSS feeds only provide recent items, so stored "
            "news history starts at the first fetch and buckets use first-fetch time for causal use.",
            "- Paper trading marks positions at mid, fills buys at ask and sells at bid with costs, and records orders, "
            "fills, realized lots, equity snapshots, and risk decisions in DuckDB.",
            "- Funding rates come from OKX linear swaps and are mapped to spot symbols; basis and funding are not traded "
            "directly in the long-only spot backtests.",
            "- Nothing here is financial advice. Past or simulated performance does not predict future returns.",
        ]
    )
    sections.append(("7. Method, limitations, and safety", methodology_md))

    header = [
        f"# Daily Crypto Research Report: {rdate}",
        "",
        f"Generated: {iso_utc(generated_at, 'minutes')} UTC  ",
        f"Data cutoff: {iso_utc(now, 'minutes')} UTC  ",
        "Mode: **Research and paper trading only. No real orders. No funded account access.**",
        "",
    ]
    body_parts = ["\n".join(header)]
    for title, content in sections:
        body_parts.append(f"## {title}\n\n{content}")
    markdown = "\n\n".join(body_parts).rstrip() + "\n"

    settings.ensure_dirs()
    path = settings.report_dir / f"daily_{rdate}.md"
    path.write_text(markdown, encoding="utf-8")
    report_id = new_id("report")
    db.insert_rows(
        "report_runs",
        ["report_id", "created_at", "report_date", "path", "n_sections", "meta_json"],
        [
            {
                "report_id": report_id,
                "created_at": generated_at,
                "report_date": rdate,
                "path": str(path),
                "n_sections": len(sections),
                "meta_json": json.dumps(
                    {
                        "as_of_ms": now,
                        "symbols": list(settings.symbols),
                        "paper_equity": None if paper_snapshot is None else float(paper_snapshot["equity"]),
                        "passed_validations": passed_validations,
                        "total_validations": total_validations,
                    },
                    sort_keys=True,
                ),
            }
        ],
    )
    return {
        "report_id": report_id,
        "report_date": rdate,
        "as_of_ms": now,
        "path": str(path),
        "markdown": markdown,
        "n_sections": len(sections),
        "sections": [title for title, _ in sections],
    }
