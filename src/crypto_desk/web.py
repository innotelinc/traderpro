"""TraderPro Terminal HTTP server.

Serves the interactive terminal at `/`, the legacy server-rendered dashboard at `/classic`,
JSON status at `/api/status`, the latest Markdown report at `/report`, and the terminal JSON
API under `/api/terminal/*`. Writes need either the admin token (DESK_ADMIN_TOKEN) or a direct
loopback request with no proxy forwarding headers.
"""

from __future__ import annotations

import html
import json
import math
import re
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Settings
from .db import Database
from .strategies.specs import strategy_family
from .terminal.api import ApiError, TerminalAPI
from .terminal.providers import PublicDataError, PublicProviders
from .utils import iso_utc, utc_now_ms


def _json_safe(value: Any) -> Any:
    """Replace NaN/Infinity and numpy scalars so every API response is valid JSON."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    item = getattr(value, "item", None)
    if callable(item) and type(value).__module__.startswith("numpy"):
        return _json_safe(item())
    return value

STATIC_DIR = Path(__file__).with_name("terminal") / "static"
_STATIC_CACHE: dict[str, tuple[float, bytes]] = {}
_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'"
)
_TERMINAL_API_PREFIX = "/api/terminal/"


def _read_static(name: str) -> bytes:
    base = STATIC_DIR.resolve()
    path = (STATIC_DIR / name).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise FileNotFoundError(name)
    mtime = path.stat().st_mtime
    hit = _STATIC_CACHE.get(name)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    data = path.read_bytes()
    _STATIC_CACHE[name] = (mtime, data)
    return data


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
        "safety": "Public market data. Paper trading is the default. Live broker routing stays locked unless server env gates and an armed session allow it.",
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
        "terminal": {"ui": "/", "classic": "/classic", "api": "/api/terminal/summary", "live_trading_default": "locked"},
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
    """Legacy server-rendered dashboard kept at /classic."""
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
            "Simulated strategy account.</p>"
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
<title>TraderPro research desk (classic)</title>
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
<p><a href="/">Open the TraderPro Terminal</a> · classic view</p>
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
    def __init__(
        self,
        settings: Settings,
        db: Database | None = None,
        *,
        providers: Any = None,
        api: TerminalAPI | None = None,
        admin_token: str | None = None,
        arm_state: Any = None,
        gateway: Any = None,
        notifier_factory: Any = None,
    ) -> None:
        self.settings = settings
        self._owns_db = db is None
        self.db = db or Database(settings.db_path)
        self.providers = providers if providers is not None else PublicProviders()
        self.api = api if api is not None else TerminalAPI(
            settings, self.db, providers=self.providers, admin_token=admin_token,
            arm_state=arm_state, gateway=gateway, notifier_factory=notifier_factory,
        )
        self._rate: dict[tuple[str, str], list[float]] = {}
        self._rate_lock = threading.Lock()

    def allow(self, bucket: str, ip: str, limit: int, window: float = 60.0) -> bool:
        now = time.monotonic()
        key = (bucket, ip)
        with self._rate_lock:
            stamps = [t for t in self._rate.get(key, []) if now - t < window]
            if len(stamps) >= limit:
                self._rate[key] = stamps
                return False
            stamps.append(now)
            self._rate[key] = stamps
            if len(self._rate) > 4000:
                self._rate = {k: v for k, v in self._rate.items() if any(now - t < window for t in v)}
            return True

    def close(self) -> None:
        if self._owns_db:
            self.db.close()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "TraderProTerminal/0.2"

    def log_message(self, fmt: str, *args: Any) -> None:
        if getattr(self.server, "quiet", False):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------------ responses
    def _send(
        self, code: int, body: bytes, content_type: str, *, head_only: bool = False, csp: bool = False
    ) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp:
            self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, code: int, payload: Any, *, head_only: bool = False) -> None:
        body = json.dumps(_json_safe(payload), sort_keys=True, default=str, allow_nan=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8", head_only=head_only)

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length")
        if raw_length in (None, ""):
            return {}
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise ApiError(400, "invalid Content-Length") from exc
        if length < 0:
            raise ApiError(400, "invalid Content-Length")
        if length > 65_536:
            raise ApiError(413, "request body too large (limit 64 KB)")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "JSON body must be an object")
        return data

    def _write_access(self) -> dict[str, Any]:
        app: DashboardApp = self.server.app  # type: ignore[attr-defined]
        header = self.headers.get("X-Desk-Token", "")
        forwarded = any(
            self.headers.get(name)
            for name in ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP")
        )
        return app.api.write_access(header, self.client_address[0], forwarded)

    # ------------------------------------------------------------------ GET
    def _handle_get(self, *, head_only: bool) -> None:
        app: DashboardApp = self.server.app  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        def q1(key: str, default: str | None = None) -> str | None:
            values = query.get(key)
            return values[0] if values else default

        try:
            if path.startswith(_TERMINAL_API_PREFIX):
                if not app.allow("read", self.client_address[0], 300):
                    raise ApiError(429, "too many requests; slow down")
            if path == "/healthz":
                self._json(200, {"status": "ok", "service": "traderpro", "time": _iso(utc_now_ms())}, head_only=head_only)
            elif path == "/api/status":
                self._json(200, build_status(app.settings, app.db), head_only=head_only)
            elif path in {"/", "/terminal", "/app"}:
                body = _read_static("index.html")
                self._send(200, body, "text/html; charset=utf-8", head_only=head_only, csp=True)
            elif path == "/classic":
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
            elif re.fullmatch(r"/static/[A-Za-z0-9_.-]+\.(?:css|js)", path):
                name = path.rsplit("/", 1)[-1]
                ctype = "text/css; charset=utf-8" if name.endswith(".css") else "application/javascript; charset=utf-8"
                self._send(200, _read_static(name), ctype, head_only=head_only)
            elif path == "/api/terminal/summary":
                self._json(200, app.api.summary(write_access=self._write_access()), head_only=head_only)
            elif path == "/api/terminal/quotes":
                self._json(200, app.api.quotes(q1("asset_class", "all") or "all"), head_only=head_only)
            elif path == "/api/terminal/search":
                self._json(200, app.api.search(q1("q", "") or ""), head_only=head_only)
            elif path == "/api/terminal/quote":
                self._json(200, app.api.quote(q1("symbol", "") or "", q1("asset_class")), head_only=head_only)
            elif path == "/api/terminal/chart":
                self._json(
                    200,
                    app.api.chart(q1("symbol", "") or "", q1("asset_class", "crypto") or "crypto", q1("timeframe", "1d") or "1d"),
                    head_only=head_only,
                )
            elif path == "/api/terminal/options/underlyings":
                self._json(200, app.api.options_underlyings(), head_only=head_only)
            elif path == "/api/terminal/options":
                self._json(200, app.api.options(q1("underlying", "") or "", q1("expiration")), head_only=head_only)
            elif path == "/api/terminal/sniper":
                self._json(200, app.api.latest_sniper(), head_only=head_only)
            elif path == "/api/terminal/portfolio":
                self._json(200, app.api.portfolio(), head_only=head_only)
            elif path == "/api/terminal/correlation":
                self._json(200, app.api.correlation(), head_only=head_only)
            elif path == "/api/terminal/venues":
                self._json(200, app.api.venues(), head_only=head_only)
            elif path == "/api/terminal/company":
                self._json(200, app.api.company(q1("symbol", "") or ""), head_only=head_only)
            elif path == "/api/terminal/allocation":
                self._json(200, app.api.allocation(), head_only=head_only)
            elif path == "/api/terminal/research/lab":
                self._json(
                    200,
                    app.api.research_lab(
                        q1("symbol", "") or "",
                        q1("asset_class", "crypto") or "crypto",
                        q1("timeframe", "1d") or "1d",
                        fee_bps=q1("fee_bps"),
                        slippage_bps=q1("slippage_bps"),
                        cost_bps=q1("cost_bps"),
                    ),
                    head_only=head_only,
                )
            elif path == "/api/terminal/automation":
                self._json(
                    200,
                    {**app.api.automation_rules(), "paper_interval_seconds": 300},
                    head_only=head_only,
                )
            elif path == "/api/terminal/watchlist":
                self._json(200, {"watchlist": app.api.watchlist()}, head_only=head_only)
            elif path == "/api/terminal/research":
                self._json(200, app.api.research(), head_only=head_only)
            elif path == "/api/terminal/connections":
                self._json(200, app.api.connections(), head_only=head_only)
            elif path == "/api/terminal/live/overview":
                refreshFlag = str(q1("refresh", "") or "").strip().lower() in {"1", "true", "yes"}
                self._json(200, app.api.live_overview(refresh=refreshFlag), head_only=head_only)
            elif path == "/api/terminal/live/reconciliation":
                self._json(200, app.api.live_reconciliation(), head_only=head_only)
            elif path == "/api/terminal/live/status":
                self._json(200, {"live": app.api._readiness()}, head_only=head_only)
            else:
                raise ApiError(404, "not found")
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message}, head_only=head_only)
        except FileNotFoundError:
            self._json(503, {"error": "terminal assets are missing"}, head_only=head_only)
        except Exception as exc:  # noqa: BLE001 - keep the server up with a clear error
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"}, head_only=head_only)

    # ------------------------------------------------------------------ writes
    def _handle_write(self, method: str) -> None:
        app: DashboardApp = self.server.app  # type: ignore[attr-defined]
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        api = app.api
        try:
            if not path.startswith(_TERMINAL_API_PREFIX):
                raise ApiError(405, "read-only endpoint; method not allowed")
            if not app.allow("write", self.client_address[0], 60):
                raise ApiError(429, "too many requests; slow down")
            is_preview = method == "POST" and path == "/api/terminal/ticket/preview"
            access = self._write_access()
            if not access["allowed"] and not is_preview:
                raise ApiError(403, access["reason"] or "writes are locked")
            body = self._read_json()

            if method == "POST":
                if path == "/api/terminal/sniper/scan":
                    result = api.scan_sniper(body)
                elif path == "/api/terminal/automation/rules":
                    result = api.create_automation_rule(body)
                elif re.fullmatch(r"/api/terminal/automation/rules/[^/]+/run", path):
                    rule_id = path.split("/")[-2]
                    result = api.run_automation_rule(rule_id, body)
                elif path == "/api/terminal/ticket/preview":
                    result = api.ticket_preview(body)
                elif path == "/api/terminal/ticket/order":
                    result = api.ticket_order(body)
                elif path == "/api/terminal/ticket/cancel":
                    result = api.ticket_cancel(body)
                elif path == "/api/terminal/ticket/close":
                    result = api.ticket_close(body)
                elif path == "/api/terminal/ticket/sync":
                    result = api.ticket_sync(body)
                elif path == "/api/terminal/paper/cycle":
                    result = api.run_paper_cycle()
                elif path == "/api/terminal/watchlist":
                    result = api.add_watchlist(body)
                elif path == "/api/terminal/live/arm":
                    result = api.arm_live(body)
                elif path == "/api/terminal/live/disarm":
                    result = api.disarm_live()
                elif path == "/api/terminal/live/test":
                    result = api.live_test()
                elif path == "/api/terminal/live/order":
                    result = api.live_order(body)
                elif path == "/api/terminal/live/reconcile":
                    result = api.live_reconcile()
                elif path == "/api/terminal/research/promote":
                    result = api.promote_research(body)
                else:
                    raise ApiError(404, "not found")
            elif method == "PATCH":
                match = re.fullmatch(r"/api/terminal/automation/rules/([^/]+)", path)
                if not match:
                    raise ApiError(404, "not found")
                result = api.update_automation_rule(match.group(1), body)
            elif method == "DELETE":
                match = re.fullmatch(r"/api/terminal/automation/rules/([^/]+)", path)
                if match:
                    result = api.delete_automation_rule(match.group(1))
                elif path == "/api/terminal/watchlist":
                    query = parse_qs(parsed.query)
                    symbol = (query.get("symbol") or [body.get("symbol")])[0]
                    asset_class = (query.get("asset_class") or [body.get("asset_class")])[0]
                    result = api.remove_watchlist(str(symbol or ""), str(asset_class or ""))
                else:
                    raise ApiError(404, "not found")
            else:
                raise ApiError(404, "not found")
            self._json(200, result)
        except ApiError as exc:
            self._json(exc.status, {"error": exc.message})
        except PublicDataError as exc:
            self._json(502, {"error": str(exc)})
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802
        self._handle_get(head_only=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_get(head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        self._handle_write("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle_write("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle_write("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle_write("DELETE")


def create_server(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    db: Database | None = None,
    quiet: bool = False,
    providers: Any = None,
    api: TerminalAPI | None = None,
    admin_token: str | None = None,
    arm_state: Any = None,
    gateway: Any = None,
    notifier_factory: Any = None,
) -> ThreadingHTTPServer:
    """Create the TraderPro Terminal HTTP server. Call serve_forever() in a thread or main."""
    app = DashboardApp(
        settings, db=db, providers=providers, api=api, admin_token=admin_token,
        arm_state=arm_state, gateway=gateway, notifier_factory=notifier_factory,
    )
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
