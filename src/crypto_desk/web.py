"""Read-only HTTP dashboard and JSON status endpoint for deployment health checks."""

from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .db import Database
from .strategies.specs import strategy_family
from .utils import iso_utc, utc_now_ms


def _iso(ts_ms: Any) -> str | None:
    try:
        value = int(ts_ms)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(value / 1000.0, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def build_status(settings: Settings, db: Database) -> dict[str, Any]:
    """Build the JSON payload from DuckDB. Missing tables/rows are reported as zeros/None."""
    counts = db.query(
        """
        SELECT (SELECT COUNT(*) FROM candles) AS candles,
               (SELECT COUNT(DISTINCT symbol) FROM candles) AS symbols,
               (SELECT COUNT(*) FROM funding_rates) AS funding_rows,
               (SELECT COUNT(*) FROM news_articles) AS news_articles,
               (SELECT COUNT(*) FROM anomalies) AS anomalies,
               (SELECT COUNT(*) FROM strategies) AS strategies,
               (SELECT COUNT(*) FROM experiments) AS experiments,
               (SELECT COUNT(*) FROM validations) AS validations,
               (SELECT COUNT(*) FROM ml_models) AS ml_models
        """
    ).iloc[0].to_dict()
    data_counts = {
        "candles": int(counts["candles"] or 0),
        "symbols": int(counts["symbols"] or 0),
        "funding_rows": int(counts["funding_rows"] or 0),
        "news_articles": int(counts["news_articles"] or 0),
        "anomalies": int(counts["anomalies"] or 0),
    }
    strategy_counts = {
        str(r["status"]): int(r["n"])
        for r in db.query("SELECT status, COUNT(*) AS n FROM strategies GROUP BY status").to_dict(orient="records")
    }
    val_totals = db.query(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN passed THEN 1 ELSE 0 END), 0) AS p FROM validations"
    ).iloc[0]
    val_rows = db.query(
        "SELECT v.validation_id, v.strategy_id, v.symbol, v.exchange, v.timeframe, v.passed, "
        "v.metrics_json, v.created_at, s.template AS strategy_template "
        "FROM validations v LEFT JOIN strategies s ON s.strategy_id = v.strategy_id "
        "ORDER BY v.created_at DESC, v.validation_id DESC"
    ).to_dict(orient="records")
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in val_rows:
        fam = strategy_family(str(row.get("strategy_template") or ""))
        key = (str(row["symbol"]), fam)
        if key in latest:
            continue
        try:
            metrics = json.loads(row.get("metrics_json") or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            metrics = {}
        hold = metrics.get("holdout") or {}
        latest[key] = {
            "symbol": str(row["symbol"]),
            "family": "ml" if fam == "ml" else "rule",
            "strategy_id": row["strategy_id"],
            "exchange": row["exchange"],
            "timeframe": row["timeframe"],
            "validation_id": row["validation_id"],
            "passed": bool(row["passed"]),
            "ml_model_id": metrics.get("ml_model_id"),
            "holdout": {
                "total_return": _num(hold.get("total_return")),
                "sharpe": _num(hold.get("sharpe")),
                "max_drawdown": _num(hold.get("max_drawdown")),
                "trades_closed": int(hold.get("trades_closed") or 0),
                "benchmark_return": _num(hold.get("benchmark_return")),
            },
            "created_at": _iso(row["created_at"]),
        }
    validations_latest = [latest[k] for k in sorted(latest, key=lambda k: (k[0], 0 if k[1] == "ml" else 1))]

    account_frame = db.query(
        "SELECT * FROM paper_accounts WHERE account_id = ?", [settings.paper_account_id]
    )
    paper: dict[str, Any]
    if account_frame.empty:
        paper = {"account_id": settings.paper_account_id, "exists": False}
    else:
        account = account_frame.iloc[0].to_dict()
        snap = db.query(
            "SELECT ts, cash, positions_value, equity, drawdown, exposure FROM paper_equity "
            "WHERE account_id = ? ORDER BY ts DESC LIMIT 1",
            [settings.paper_account_id],
        )
        snapshot = snap.iloc[0].to_dict() if not snap.empty else None
        paper = {
            "account_id": settings.paper_account_id,
            "exists": True,
            "halted": bool(account["halted"]),
            "halt_reason": account.get("halt_reason"),
            "starting_cash": _num(account["starting_cash"]),
            "cash": _num(account["cash"]),
            "last_equity": _num(account["last_equity"]),
            "equity": _num(snapshot["equity"]) if snapshot else None,
            "drawdown": _num(snapshot["drawdown"]) if snapshot else None,
            "exposure": _num(snapshot["exposure"]) if snapshot else None,
            "snapshot_ts": _iso(snapshot["ts"]) if snapshot else None,
        }

    report_frame = db.query(
        "SELECT report_id, report_date, path, created_at, n_sections FROM report_runs "
        "ORDER BY created_at DESC LIMIT 1"
    )
    latest_report = None
    if not report_frame.empty:
        r = report_frame.iloc[0].to_dict()
        latest_report = {
            "report_id": r["report_id"],
            "report_date": str(r["report_date"]),
            "n_sections": int(r["n_sections"] or 0),
            "created_at": _iso(r["created_at"]),
        }

    return {
        "service": "traderpro",
        "mode": "research_and_paper_only",
        "safety": "Public data and simulated paper trading only. No real orders. No funded accounts.",
        "generated_at": _iso(utc_now_ms()),
        "exchange": settings.exchange,
        "timeframe": settings.timeframe,
        "symbols": list(settings.symbols),
        "data": data_counts,
        "strategies": strategy_counts,
        "validations": {
            "total": int(val_totals["n"] or 0),
            "passed": int(val_totals["p"] or 0),
            "latest": validations_latest,
        },
        "ml_models": int(counts["ml_models"] or 0),
        "experiments": int(counts["experiments"] or 0),
        "paper": paper,
        "latest_paper_cycle": _latest_paper_cycle(db),
        "latest_report": latest_report,
    }


def _latest_paper_cycle(db: Database) -> dict[str, Any] | None:
    """Return the latest paper cycle signals and risk block reasons from stored rows."""
    frame = db.query(
        "SELECT experiment_id, created_at, config_json FROM experiments "
        "WHERE kind = 'paper' ORDER BY created_at DESC, experiment_id DESC LIMIT 1"
    )
    if frame.empty:
        return None
    row = frame.iloc[0].to_dict()
    try:
        config = json.loads(row.get("config_json") or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        config = {}
    decision_id = config.get("decision_id")
    risk_row: dict[str, Any] = {}
    if decision_id:
        dec = db.query(
            "SELECT approved, halted, new_entries_allowed, reasons_json, desired_weights_json, "
            "approved_weights_json FROM risk_decisions WHERE decision_id = ?",
            [decision_id],
        )
        if not dec.empty:
            risk_row = dec.iloc[0].to_dict()
    reasons = risk_row.get("reasons_json") or "[]"
    try:
        risk_reasons = json.loads(reasons) if isinstance(reasons, str) else list(reasons)
    except (TypeError, ValueError, json.JSONDecodeError):
        risk_reasons = []

    def _weights(raw_key: str, fallback: dict[str, Any]) -> dict[str, float]:
        raw = risk_row.get(raw_key)
        if raw:
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
                return {str(k): float(v) for k, v in dict(data).items()}
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        return {str(k): float(v) for k, v in dict(fallback or {}).items()}

    signals: dict[str, Any] = {}
    for symbol, detail in sorted(dict(config.get("signals") or {}).items()):
        if not isinstance(detail, dict):
            continue
        item = dict(detail)
        item["signal_ts"] = _iso(item.get("signal_ts"))
        item["bar_close_ts"] = _iso(item.get("bar_close_ts"))
        item["signal"] = _num(item.get("signal"))
        for key in (
            "bar_age_seconds", "ml_probability", "ml_probability_threshold",
            "funding_z", "funding_z_window", "funding_z_threshold", "close",
        ):
            if key in item:
                item[key] = _num(item.get(key))
        signals[str(symbol)] = item
    return {
        "ts": _iso(row.get("created_at")),
        "experiment_id": row.get("experiment_id"),
        "decision_id": decision_id,
        "approved": bool(risk_row.get("approved")) if risk_row else None,
        "halted": bool(risk_row.get("halted")) if risk_row else None,
        "new_entries_allowed": bool(risk_row.get("new_entries_allowed")) if risk_row else None,
        "risk_reasons": risk_reasons,
        "quote_age_seconds": _num(config.get("quote_age_seconds")),
        "bar_age_seconds": _num(config.get("bar_age_seconds")),
        "desired_weights": _weights("desired_weights_json", config.get("desired_weights") or {}),
        "approved_weights": _weights("approved_weights_json", config.get("approved_weights") or {}),
        "signals": signals,
    }


def read_latest_report(settings: Settings, db: Database) -> tuple[dict[str, Any] | None, str | None]:
    frame = db.query(
        "SELECT report_id, report_date, path, created_at FROM report_runs "
        "ORDER BY created_at DESC LIMIT 1"
    )
    if frame.empty:
        return None, None
    row = frame.iloc[0].to_dict()
    report_dir = settings.report_dir.resolve()
    candidates: list[Path] = []
    raw_path = row.get("path")
    if raw_path:
        p = Path(str(raw_path))
        candidates.append(p)
        candidates.append(settings.report_dir / p.name)
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(report_dir):
            continue
        if resolved.is_file():
            meta = {
                "report_id": row["report_id"],
                "report_date": str(row["report_date"]),
                "created_at": _iso(row["created_at"]),
            }
            return meta, resolved.read_text(encoding="utf-8")
    return None, None


def _fmt_pct(value: Any, digits: int = 2) -> str:
    x = _num(value)
    if x is None:
        return "n/a"
    return f"{x * 100:+.{digits}f}%"


def _fmt_num(value: Any, digits: int = 2) -> str:
    x = _num(value)
    if x is None:
        return "n/a"
    return f"{x:,.{digits}f}"


def render_dashboard(status: dict[str, Any], report_markdown: str | None) -> str:
    esc = html.escape
    rows = []
    for v in status.get("validations", {}).get("latest", []):
        hold = v.get("holdout") or {}
        rows.append(
            "<tr>"
            f"<td>{esc(str(v.get('symbol')))}</td>"
            f"<td>{esc(str(v.get('family', 'rule')).upper())}</td>"
            f"<td><code>{esc(str(v.get('strategy_id')))}</code></td>"
            f"<td>{'PASS' if v.get('passed') else 'FAIL'}</td>"
            f"<td>{esc(_fmt_pct(hold.get('total_return')))}</td>"
            f"<td>{esc(_fmt_num(hold.get('sharpe')))}</td>"
            f"<td>{esc(_fmt_pct(hold.get('max_drawdown')))}</td>"
            f"<td>{int(hold.get('trades_closed') or 0)}</td>"
            "</tr>"
        )
    val_table = (
        "<table><thead><tr><th>Symbol</th><th>Family</th><th>Strategy</th><th>Gates</th>"
        "<th>Holdout return</th><th>Sharpe</th><th>Max DD</th><th>Trades</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        if rows
        else "<p>No holdout validations recorded yet.</p>"
    )
    paper = status.get("paper") or {}
    if paper.get("exists"):
        paper_html = (
            f"<p>Account <code>{esc(str(paper.get('account_id')))}</code> — "
            f"status <strong>{'HALTED' if paper.get('halted') else 'active'}</strong>, "
            f"equity <strong>${esc(_fmt_num(paper.get('equity') or paper.get('last_equity')))}</strong>, "
            f"cash ${esc(_fmt_num(paper.get('cash')))}, exposure {esc(_fmt_pct(paper.get('exposure')))}. "
            "Simulated only.</p>"
        )
    else:
        paper_html = "<p>No paper account has been started yet.</p>"
    data = status.get("data") or {}
    report_meta = status.get("latest_report")
    report_html = (
        f"<details open><summary>Latest report: {esc(str(report_meta.get('report_date')))} "
        f"({esc(str(report_meta.get('created_at')))})</summary>"
        f"<pre class=\"report\">{esc(report_markdown or '')}</pre></details>"
        if report_markdown and report_meta
        else "<p>No daily report has been generated yet.</p>"
    )
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TraderPro research desk</title>
<style>
body {{ font-family: system-ui, -apple-system, Segoe UI, sans-serif; margin: 2rem auto; max-width: 1100px; padding: 0 1rem; color: #17212b; background: #f6f8fa; }}
h1 {{ margin-bottom: .25rem; }}
.muted {{ color: #57606a; }}
.card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 1rem 1.25rem; margin: 1rem 0; }}
table {{ border-collapse: collapse; width: 100%; font-size: .9rem; }}
th, td {{ border-bottom: 1px solid #d0d7de; padding: .4rem .5rem; text-align: left; vertical-align: top; }}
th {{ background: #f6f8fa; }}
pre.report {{ white-space: pre-wrap; word-break: break-word; font-size: .85rem; line-height: 1.45; background: #f6f8fa; padding: 1rem; border-radius: 6px; overflow-x: auto; }}
code {{ font-size: .85em; }}
</style>
</head>
<body>
<h1>TraderPro crypto research desk</h1>
<p class="muted">{esc(str(status.get('safety', '')))}</p>
<div class="card">
<h2>Status</h2>
<p>Exchange <strong>{esc(str(status.get('exchange')))}</strong> · timeframe {esc(str(status.get('timeframe')))} · symbols {esc(', '.join(status.get('symbols') or []))}</p>
<p>Data: {int(data.get('candles') or 0):,} candles ({int(data.get('symbols') or 0)} symbols),
{int(data.get('funding_rows') or 0):,} funding rows, {int(data.get('news_articles') or 0):,} news articles,
{int(data.get('anomalies') or 0):,} anomalies. Experiments: {int(status.get('experiments') or 0):,};
validations: {int((status.get('validations') or {}).get('total') or 0):,}
(passed {int((status.get('validations') or {}).get('passed') or 0):,}); ML models stored: {int(status.get('ml_models') or 0):,}.</p>
<p class="muted">Generated {esc(str(status.get('generated_at')))} · <a href="/api/status">JSON status</a> · <a href="/report">Latest report Markdown</a> · <a href="/healthz">Health</a></p>
</div>
<div class="card"><h2>Paper trading (simulated)</h2>{paper_html}</div>
<div class="card"><h2>Latest holdout validation per symbol and family</h2>
<p class="muted">Rule templates are the baseline. Optional ML candidates must pass the same gates and paper eligibility rules.</p>
{val_table}
</div>
<div class="card"><h2>Daily report</h2>{report_html}</div>
</body>
</html>
"""


class DashboardApp:
    def __init__(self, settings: Settings, db: Database | None = None) -> None:
        self.settings = settings
        self._owns_db = db is None
        self.db = db or Database(settings.db_path)

    def close(self) -> None:
        if self._owns_db:
            self.db.close()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "TraderProDashboard/0.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    def _send(self, code: int, body: bytes, content_type: str, *, head_only: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, code: int, payload: Any, *, head_only: bool = False) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", head_only=head_only)

    def _handle(self, *, head_only: bool) -> None:
        app: DashboardApp = self.server.app  # type: ignore[attr-defined]
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/healthz":
                self._json(
                    200,
                    {"status": "ok", "service": "traderpro", "time": _iso(utc_now_ms())},
                    head_only=head_only,
                )
            elif path == "/api/status":
                self._json(200, build_status(app.settings, app.db), head_only=head_only)
            elif path == "/":
                status = build_status(app.settings, app.db)
                _, report_md = read_latest_report(app.settings, app.db)
                body = render_dashboard(status, report_md).encode("utf-8")
                self._send(200, body, "text/html; charset=utf-8", head_only=head_only)
            elif path in {"/report", "/report.md"}:
                meta, report_md = read_latest_report(app.settings, app.db)
                if report_md is None:
                    self._json(404, {"error": "no report available"}, head_only=head_only)
                else:
                    body = report_md.encode("utf-8")
                    self._send(200, body, "text/markdown; charset=utf-8", head_only=head_only)
            else:
                self._json(404, {"error": "not found"}, head_only=head_only)
        except Exception as exc:  # noqa: BLE001 - dashboard must return a clear error, never crash the server
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"}, head_only=head_only)

    def do_GET(self) -> None:  # noqa: N802
        self._handle(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle(head_only=True)

    def _not_allowed(self) -> None:
        self._json(405, {"error": "read-only dashboard; method not allowed"})

    def do_POST(self) -> None:  # noqa: N802
        self._not_allowed()

    def do_PUT(self) -> None:  # noqa: N802
        self._not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._not_allowed()


def create_server(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    db: Database | None = None,
    quiet: bool = False,
) -> ThreadingHTTPServer:
    """Create the read-only dashboard HTTP server. Call serve_forever() in a thread or main."""
    app = DashboardApp(settings, db=db)
    try:
        server = ThreadingHTTPServer((host, int(port)), DashboardHandler)
    except Exception:
        app.close()
        raise
    server.app = app  # type: ignore[attr-defined]
    server.quiet = quiet  # type: ignore[attr-defined]
    server.daemon_threads = True
    return server


__all__ = ["DashboardApp", "build_status", "create_server", "read_latest_report", "render_dashboard"]
