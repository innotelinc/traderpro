"""JSON API for TraderPro Terminal.

Reads can be public. Writes are gated in the HTTP layer and re-checked here where relevant.
No endpoint returns credential values. Live broker orders need env gates plus an armed session.
"""

from __future__ import annotations

import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import Any, Callable

from ..config import Settings
from ..db import Database
from ..notify.telegram import TelegramNotifier
from ..paper.trader import PaperTrader
from ..risk.policy import RiskPolicy
from ..utils import iso_utc, json_dumps, new_id, utc_now_ms
from . import automation, live_sync, sniper, ticket
from . import live as live_mod
from .allocation import build_allocation_plan
from .correlation import build_correlation_snapshot
from .features import FEATURE_MIGRATIONS, MIGRATION_NOTE
from .live_analysis import analyze_live_account
from .providers import PublicDataError, PublicProviders
from .research_lab import run_research_lab
from .research_promotion import promote_research_model
from .universe import (
    DEFAULT_WATCHLIST,
    STOCK_BY_SYMBOL,
    STOCK_SYMBOL_RE,
    UNDERLYING_BY_SYMBOL,
    get_instrument,
    normalize_crypto_symbol,
    parse_option_occ,
)


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)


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


def _loads(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError, json.JSONDecodeError):
        return default


class TerminalAPI:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        providers: Any = None,
        admin_token: str | None = None,
        arm_state: live_mod.LiveArmState | None = None,
        gateway: Any = None,
        notifier_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.providers = providers if providers is not None else PublicProviders()
        self.admin_token = (admin_token if admin_token is not None else getattr(settings, "admin_token", "") or "").strip()
        self.arm_state = arm_state or live_mod.LiveArmState()
        self.gateway = gateway if gateway is not None else live_mod.gateway_from_env()
        self._notifier_factory = notifier_factory or (lambda: TelegramNotifier(db))
        self._live_snapshot: dict[str, Any] | None = None
        self._seed()

    # ------------------------------------------------------------------ seed/setup
    def _seed(self) -> None:
        now = utc_now_ms()
        if int(self.db.scalar("SELECT COUNT(*) FROM watchlist") or 0) == 0:
            rows = []
            for symbol, cls in DEFAULT_WATCHLIST:
                inst = get_instrument(symbol, "crypto" if cls == "crypto" else cls)
                rows.append({"symbol": symbol, "asset_class": cls, "name": inst.name if inst else symbol, "added_at": now})
            with self.db.session():
                self.db.insert_rows("watchlist", ["symbol", "asset_class", "name", "added_at"], rows)
        automation.ensure_default_rules(self.db, now_ms=now)
        ticket.ensure_ticket_account(self.db, now_ms=now)

    def _notifier(self) -> Any:
        return self._notifier_factory()

    # ------------------------------------------------------------------ auth
    def write_access(self, token_header: str, client_ip: str, forwarded: bool) -> dict[str, Any]:
        token = self.admin_token
        if token:
            supplied = str(token_header or "").strip()
            if supplied and secrets.compare_digest(supplied, token):
                return {"allowed": True, "reason": "admin token", "token_required": True}
            return {
                "allowed": False,
                "reason": "This action needs the admin token. Enter it in Connections (sent as X-Desk-Token).",
                "token_required": True,
            }
        if client_ip in {"127.0.0.1", "::1", "::ffff:127.0.0.1"} and not forwarded:
            return {"allowed": True, "reason": "local request", "token_required": False}
        return {
            "allowed": False,
            "reason": "Writes are locked on this host. Set DESK_ADMIN_TOKEN on the server, restart, and enter the token in Connections.",
            "token_required": True,
        }

    # ------------------------------------------------------------------ queries/helpers
    def _rows(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        frame = self.db.query(sql, params) if params is not None else self.db.query(sql)
        return frame.to_dict(orient="records") if not frame.empty else []

    def _paper_snapshot(self) -> dict[str, Any]:
        account_id = self.settings.paper_account_id
        account_rows = self._rows("SELECT * FROM paper_accounts WHERE account_id = ?", [account_id])
        if not account_rows:
            return {"exists": False, "account_id": account_id, "starting_cash": float(self.settings.paper_starting_cash)}
        a = account_rows[0]
        snap = self._rows("SELECT * FROM paper_equity WHERE account_id = ? ORDER BY ts DESC LIMIT 1", [account_id])
        s = snap[0] if snap else None
        starting = _num(a.get("starting_cash")) or 0.0
        cash = _num(s.get("cash")) if s else _num(a.get("cash"))
        equity = _num(s.get("equity")) if s else _num(a.get("last_equity"))
        if equity is None:
            equity = cash if cash is not None else starting
        day_start = _num(a.get("day_start_equity")) or starting
        positions_count = int(self.db.scalar("SELECT COUNT(*) FROM paper_positions WHERE account_id = ?", [account_id]) or 0)
        return {
            "exists": True,
            "account_id": account_id,
            "halted": bool(a.get("halted")),
            "halt_reason": a.get("halt_reason"),
            "starting_cash": starting,
            "cash": cash,
            "equity": equity,
            "exposure": _num(s.get("exposure")) if s else None,
            "drawdown": _num(s.get("drawdown")) if s else None,
            "positions_value": _num(s.get("positions_value")) if s else None,
            "high_water_mark": _num(s.get("high_water_mark") or a.get("high_water_mark")) if s else _num(a.get("high_water_mark")),
            "day_pnl": (equity - day_start) if equity is not None else None,
            "day_pnl_pct": ((equity - day_start) / day_start) if (equity is not None and day_start > 0) else None,
            "return_pct": ((equity / starting - 1.0) if (equity is not None and starting > 0) else None),
            "open_positions": positions_count,
            "last_snapshot_ts": _iso(s.get("ts")) if s else None,
            "updated_at": _iso(a.get("updated_at")) if a.get("updated_at") else None,
        }

    def _latest_validations(self, *, limit: int = 8) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT v.validation_id, v.strategy_id, v.symbol, v.exchange, v.timeframe, v.passed, "
            "v.metrics_json, v.created_at, s.template AS strategy_template "
            "FROM validations v LEFT JOIN strategies s ON s.strategy_id = v.strategy_id "
            "ORDER BY v.created_at DESC, v.validation_id DESC LIMIT 60"
        )
        latest: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            template = str(row.get("strategy_template") or "")
            family = "ml" if "ml" in template.lower() else "rule"
            key = (str(row.get("symbol") or ""), family)
            if key in latest:
                continue
            metrics = _loads(row.get("metrics_json"), {})
            hold = metrics.get("holdout") or {}
            latest[key] = {
                "validation_id": row.get("validation_id"),
                "strategy_id": row.get("strategy_id"),
                "symbol": row.get("symbol"),
                "exchange": row.get("exchange"),
                "timeframe": row.get("timeframe"),
                "family": family,
                "passed": bool(row.get("passed")),
                "holdout": {
                    "total_return": _num(hold.get("total_return")),
                    "sharpe": _num(hold.get("sharpe")),
                    "max_drawdown": _num(hold.get("max_drawdown")),
                    "trades_closed": int(hold.get("trades_closed") or 0),
                    "benchmark_return": _num(hold.get("benchmark_return")),
                },
                "created_at": _iso(row.get("created_at")),
            }
        ordered = [latest[k] for k in sorted(latest, key=lambda k: (k[0], 0 if k[1] == "ml" else 1))]
        return ordered[:limit]

    def _recent_news(self, *, limit: int = 8) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT published_at, source, title, url, sentiment, sentiment_label FROM news_articles "
            "ORDER BY published_at DESC, article_id DESC LIMIT ?", [int(limit)]
        )
        return [
            {**r, "published_at": _iso(r.get("published_at")), "sentiment": _num(r.get("sentiment"))}
            for r in rows
        ]

    def _pulse_summary(self) -> dict[str, Any]:
        """Compact lexicon-sentiment summary of stored public RSS news for the pulse panel."""
        row = self.db.query(
            "SELECT COUNT(*) AS n, AVG(sentiment) AS avg_sentiment, "
            "COALESCE(SUM(CASE WHEN sentiment > 0.15 THEN 1 ELSE 0 END), 0) AS positive, "
            "COALESCE(SUM(CASE WHEN sentiment < -0.15 THEN 1 ELSE 0 END), 0) AS negative "
            "FROM news_articles"
        ).iloc[0].to_dict()
        total = int(row.get("n") or 0)
        positive = int(row.get("positive") or 0)
        negative = int(row.get("negative") or 0)
        avg_sentiment = _num(row.get("avg_sentiment"))
        sources = self._rows(
            "SELECT source, COUNT(*) AS count FROM news_articles GROUP BY source ORDER BY count DESC, source ASC LIMIT 5"
        )
        label = "neutral"
        if avg_sentiment is not None and avg_sentiment > 0.15:
            label = "positive"
        elif avg_sentiment is not None and avg_sentiment < -0.15:
            label = "negative"
        return {
            "total": total, "positive": positive, "negative": negative,
            "neutral": max(0, total - positive - negative),
            "avg_sentiment": avg_sentiment, "label": label,
            "sources": [{"source": r.get("source"), "count": int(r.get("count") or 0)} for r in sources],
            "note": "Stored public RSS headlines scored with the local lexicon. Descriptive only.",
        }

    def _latest_risk(self) -> dict[str, Any] | None:
        rows = self._rows(
            "SELECT ts, source, approved, halted, new_entries_allowed, reasons_json, checks_json "
            "FROM risk_decisions ORDER BY ts DESC LIMIT 1"
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "ts": _iso(row.get("ts")),
            "source": row.get("source"),
            "approved": bool(row.get("approved")),
            "halted": bool(row.get("halted")),
            "new_entries_allowed": bool(row.get("new_entries_allowed")),
            "reasons": _loads(row.get("reasons_json"), []),
            "checks": _loads(row.get("checks_json"), []),
        }

    def _last_live_check(self, broker: str, environment: str | None = None) -> dict[str, Any] | None:
        rows = self._rows(
            "SELECT * FROM live_checks WHERE broker = ? ORDER BY ts DESC, check_id DESC LIMIT 5",
            [str(broker or "")],
        )
        for row in rows:
            if environment is not None and row.get("environment") not in (None, "", environment):
                continue
            summary = _loads(row.get("summary_json"), {})
            return {
                "checked_at": _iso(row.get("ts")),
                "ok": bool(row.get("ok")),
                "broker": row.get("broker"),
                "environment": row.get("environment"),
                "real_money": bool(row.get("real_money")),
                "buying_power": _num(summary.get("buying_power")),
                "cash": _num(summary.get("cash")),
                "equity": _num(summary.get("equity")),
                "options_trading_level": summary.get("options_trading_level"),
                "error": row.get("error"),
            }
        return None

    def _record_live_check(self, broker: str, environment: str | None, ok: bool, summary: dict[str, Any] | None, error: str | None = None) -> None:
        safe_summary = {
            "buying_power": (summary or {}).get("buying_power"),
            "cash": (summary or {}).get("cash"),
            "equity": (summary or {}).get("equity"),
            "options_trading_level": (summary or {}).get("options_trading_level"),
            "status": (summary or {}).get("status"),
        }
        try:
            self.db.insert_rows(
                "live_checks",
                ["check_id", "ts", "broker", "ok", "environment", "real_money", "summary_json", "error"],
                [{
                    "check_id": new_id("livechk"), "ts": int(utc_now_ms()), "broker": str(broker or ""),
                    "ok": bool(ok), "environment": str(environment or ""),
                    "real_money": bool((summary or {}).get("real_money")),
                    "summary_json": json_dumps(safe_summary), "error": str(error)[:300] if error else None,
                }],
            )
        except Exception:  # noqa: BLE001 - keep the live response even if audit storage fails
            pass

    def _readiness(self) -> dict[str, Any]:
        result = dict(self.gateway.readiness())
        arm = self.arm_state.state()
        result.update(
            {
                "armed": arm["armed"],
                "armed_until": arm["armed_until"],
                "armed_until_iso": _iso(arm["armed_until"]) if arm.get("armed_until") else None,
                "remaining_seconds": arm["remaining_seconds"],
                "arm_ttl_seconds": arm["ttl_seconds"],
                "arm_phrase": arm["arm_phrase"],
                "paper_gateway": {
                    "active": True,
                    "label": "Sim order ticket + strategy paper loop",
                    "broker": "DuckDB paper ledgers",
                },
            }
        )
        broker = str(result.get("broker") or "")
        env = str(result.get("environment") or "")
        last_check = self._last_live_check(broker, env)
        result["credential_test"] = last_check
        result["verified_with_credentials"] = bool(last_check and last_check.get("ok"))
        return result

    # ------------------------------------------------------------------ summary/read endpoints
    def summary(self, *, write_access: dict[str, Any] | None = None) -> dict[str, Any]:
        access = write_access or {"allowed": False, "reason": "not checked", "token_required": bool(self.admin_token)}
        now = utc_now_ms()
        scan = sniper.latest_scan(self.db, limit=6)
        if scan is not None:
            scan.pop("rejected", None)
        rules = automation.list_rules(self.db)
        runs = automation.recent_runs(self.db, limit=4)
        counts = self.db.query(
            "SELECT (SELECT COUNT(*) FROM candles) AS candles, (SELECT COUNT(*) FROM news_articles) AS news, "
            "(SELECT COUNT(*) FROM strategies) AS strategies, (SELECT COUNT(*) FROM validations) AS validations, "
            "(SELECT COUNT(*) FROM terminal_scans) AS scans"
        ).iloc[0].to_dict()
        paper = self._paper_snapshot()
        risk = self._latest_risk()
        readiness = self._readiness()
        return {
            "service": "traderpro",
            "terminal": "TraderPro Terminal",
            "generated_at": _iso(now),
            "server_time_ms": now,
            "mode": "paper_default_live_gated",
            "safety": "Public market data. Paper execution is the default. Live broker orders are locked unless server env gates and an armed session allow them.",
            "write_access": access,
            "paper": paper,
            "ticket": ticket.ticket_portfolio(
                self.db, order_limit=5, providers=self.providers, protection_config=self.settings,
            ),
            "latest_scan": scan,
            "sniper": {
                "n_scans": int(counts.get("scans") or 0),
                "last_scan_ts": _iso(scan.get("ts")) if scan else None,
                "n_candidates": int(scan.get("n_candidates") or 0) if scan else 0,
                "grade_counts": scan.get("grade_counts") if scan else None,
            },
            "automation": {
                "total": len(rules),
                "enabled": sum(1 for r in rules if r.get("enabled")),
                "rules": rules,
                "recent_runs": runs,
            },
            "validations": {
                "total": int(counts.get("validations") or 0),
                "latest": self._latest_validations(limit=4),
            },
            "data": {
                "candles": int(counts.get("candles") or 0),
                "news": int(counts.get("news") or 0),
                "strategies": int(counts.get("strategies") or 0),
            },
            "risk": {
                "policy": RiskPolicy().to_dict(),
                "latest_decision": risk,
                "halted": bool(paper.get("halted")) if paper.get("exists") else False,
            },
            "news": self._recent_news(limit=5),
            "pulse": self._pulse_summary(),
            "watchlist": self.watchlist(),
            "live": readiness,
            "connections": {
                "paper_active": True,
                "live_broker": readiness.get("broker"),
                "live_configured": bool(readiness.get("configured")),
                "live_armed": bool(readiness.get("armed")),
                "public_configured": bool(
                    str(os.environ.get("PUBLIC_API_SECRET") or os.environ.get("PUBLIC_COM_API_SECRET") or "").strip()
                ),
                "alpaca_configured": bool(
                    str(os.environ.get("ALPACA_API_KEY") or "").strip()
                    and str(os.environ.get("ALPACA_API_SECRET") or "").strip()
                ),
                "alpaca_armed": bool(readiness.get("armed")) and readiness.get("broker") == "alpaca",
                "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
                "providers": self.providers.status(),
            },
        }

    def _mark_watched(self, quote: dict[str, Any], watch: set[tuple[Any, Any]]) -> dict[str, Any]:
        cls = str(quote.get("asset_class") or "").lower()
        quote["watched"] = (quote.get("symbol"), cls) in watch
        return quote

    def quotes(self, scope: str = "all") -> dict[str, Any]:
        scope = (scope or "all").strip().lower()
        if scope not in {"all", "crypto", "stocks"}:
            raise ApiError(400, "asset_class must be all, crypto, or stocks")
        watch_rows = self.watchlist()
        result = self.providers.quotes(scope)
        quotes = result.setdefault("quotes", [])
        errors = result.setdefault("errors", [])
        existing = {str(q.get("symbol") or "").upper() for q in quotes}
        missing = []
        for row in watch_rows:
            cls = str(row.get("asset_class") or "").strip().lower()
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym or sym in existing:
                continue
            if scope == "crypto" and cls != "crypto":
                continue
            if scope == "stocks" and cls not in {"stock", "etf"}:
                continue
            inst = get_instrument(sym, "crypto" if cls == "crypto" else (cls if cls in {"stock", "etf"} else "stock"))
            if inst is None:
                continue
            missing.append((row, inst))
        if missing:
            with ThreadPoolExecutor(max_workers=min(6, max(1, len(missing)))) as pool:
                futures = {
                    pool.submit(self.providers.quote_for, inst.asset_class, inst.symbol): (row, inst)
                    for row, inst in missing
                }
                for fut in as_completed(futures):
                    row, inst = futures[fut]
                    try:
                        quote = dict(fut.result())
                    except Exception as exc:  # noqa: BLE001 - report per-symbol error
                        errors.append({"symbol": inst.symbol, "source": "watchlist", "error": str(exc)[:200]})
                        continue
                    quote["symbol"] = inst.symbol
                    quote["asset_class"] = inst.asset_class
                    if not quote.get("name") or str(quote.get("name")) == inst.symbol:
                        quote["name"] = str(row.get("name") or inst.name)
                    quotes.append(quote)
                    existing.add(inst.symbol.upper())
        watch = {(w["symbol"], w["asset_class"]) for w in watch_rows}
        for quote in quotes:
            self._mark_watched(quote, watch)
        return result

    def search(self, query: str) -> dict[str, Any]:
        """Search any US stock/ETF, supported crypto, or OCC option symbol."""
        q = str(query or "").strip()
        if not q:
            raise ApiError(400, "q is required")
        if len(q) > 80:
            raise ApiError(400, "query is too long")
        occ = parse_option_occ(q)
        if occ is not None:
            label = "Call" if occ["right"] == "call" else "Put"
            results = [{
                "symbol": occ["symbol"], "name": f"{occ['underlying']} {occ['expiration']} {occ['strike']:g} {label}",
                "asset_class": "option", "exchange": "OCC", "source": "occ",
                "underlying": occ["underlying"], "expiration": occ["expiration"],
                "strike": occ["strike"], "right": occ["right"],
            }]
            return {"query": q, "results": results, "as_of": _iso(utc_now_ms())}
        try:
            results = self.providers.search_symbols(q, limit=12)
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        return {"query": q, "results": results, "as_of": _iso(utc_now_ms())}

    def quote(self, symbol: str, asset_class: str | None = None) -> dict[str, Any]:
        """Look up one stock, ETF, or crypto quote by symbol, including uncurated tickers."""
        raw = str(symbol or "").strip()
        if not raw:
            raise ApiError(400, "symbol is required")
        cls = str(asset_class or "").strip().lower()
        if cls and cls not in {"crypto", "stock", "etf"}:
            raise ApiError(400, "asset_class must be crypto, stock, or etf")
        if cls:
            inst = get_instrument(raw, "crypto" if cls == "crypto" else cls)
            if inst is None or (cls == "crypto" and inst.asset_class != "crypto") or (
                cls in {"stock", "etf"} and inst.asset_class not in {"stock", "etf"}
            ):
                raise ApiError(400, f"unsupported {cls} symbol: {raw}")
        else:
            inst = get_instrument(raw)
            if inst is None:
                raise ApiError(400, f"unsupported symbol: {raw}")
            cls = inst.asset_class
        try:
            quote = dict(self.providers.quote_for(inst.asset_class, inst.symbol))
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        quote["symbol"] = inst.symbol
        quote["asset_class"] = inst.asset_class
        if not quote.get("name") or str(quote.get("name")) == inst.symbol:
            quote["name"] = inst.name
        watch = {(w["symbol"], w["asset_class"]) for w in self.watchlist()}
        self._mark_watched(quote, watch)
        return {"quote": quote, "as_of": _iso(utc_now_ms())}

    def chart(self, symbol: str, asset_class: str = "crypto", timeframe: str = "1d") -> dict[str, Any]:
        if not symbol:
            raise ApiError(400, "symbol is required")
        cls = (asset_class or "crypto").strip().lower()
        if cls not in {"crypto", "stock", "etf"}:
            raise ApiError(400, "asset_class must be crypto, stock, or etf")
        try:
            return self.providers.chart_data(symbol, cls, timeframe or "1d")
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    def options_underlyings(self) -> dict[str, Any]:
        return {"underlyings": self.providers.option_underlyings(), "as_of": iso_utc(utc_now_ms())}

    def options(self, underlying: str, expiration: str | None = None) -> dict[str, Any]:
        sym = str(underlying or "").strip().upper()
        if not sym:
            raise ApiError(400, "underlying is required")
        occ = parse_option_occ(sym)
        if occ is not None:
            sym = str(occ["underlying"])
            if expiration in (None, ""):
                expiration = str(occ["expiration"])
        if "/" in sym:
            base, quote = sym.split("/", 1)
            if quote in {"USD", "USDT", "USDC"}:
                sym = f"{base}-USD"
        exp: str | None = None
        if expiration not in (None, ""):
            exp = str(expiration).strip()
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", exp):
                raise ApiError(400, "expiration must use YYYY-MM-DD")
            try:
                datetime.strptime(exp, "%Y-%m-%d")
            except ValueError as exc:
                raise ApiError(400, "expiration must be a valid YYYY-MM-DD date") from exc
        inst = UNDERLYING_BY_SYMBOL.get(sym)
        if inst is not None:
            cls = inst.asset_class
        elif sym.endswith("-USD"):
            cls = "crypto_option"
        else:
            cls = "stock_option"
        try:
            if cls == "crypto_option":
                summary = self.providers.crypto_option_summary(sym, exp)
            else:
                summary = self.providers.stock_option_summary(sym, exp)
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        return summary

    def latest_sniper(self) -> dict[str, Any]:
        return {"scan": sniper.latest_scan(self.db), "history": sniper.scan_history(self.db, limit=8)}

    def watchlist(self) -> list[dict[str, Any]]:
        rows = self._rows("SELECT symbol, asset_class, name, added_at FROM watchlist ORDER BY added_at ASC, symbol ASC")
        for row in rows:
            row["added_at"] = _iso(row.get("added_at"))
        return rows

    def add_watchlist(self, body: dict[str, Any]) -> dict[str, Any]:
        symbol_raw = str(body.get("symbol") or "").strip()
        cls = str(body.get("asset_class") or "").strip().lower()
        if cls not in {"crypto", "stock", "etf"}:
            raise ApiError(400, "asset_class must be crypto, stock, or etf")
        inst = get_instrument(symbol_raw, "crypto" if cls == "crypto" else cls)
        if inst is None or (cls == "crypto" and inst.asset_class != "crypto") or (cls in {"stock", "etf"} and inst.asset_class not in {"stock", "etf"}):
            raise ApiError(400, f"unsupported {cls} symbol: {symbol_raw or '(empty)'}")
        existing = self.db.query("SELECT COUNT(*) AS n FROM watchlist").iloc[0]["n"]
        already = self.db.scalar("SELECT COUNT(*) FROM watchlist WHERE symbol = ? AND asset_class = ?", [inst.symbol, inst.asset_class])
        if int(existing) >= 50 and not already:
            raise ApiError(400, "watchlist limit reached (50 symbols)")
        name = inst.name
        if inst.asset_class in {"stock", "etf"} and inst.symbol not in STOCK_BY_SYMBOL:
            try:
                quote = self.providers.quote_for(inst.asset_class, inst.symbol)
                qname = str(quote.get("name") or "").strip()
                if qname and qname.upper() != inst.symbol:
                    name = qname[:120]
            except Exception:  # noqa: BLE001 - keep the symbol even if the name lookup fails
                pass
        self.db.upsert_rows(
            "watchlist", ["symbol", "asset_class", "name", "added_at"],
            [{"symbol": inst.symbol, "asset_class": inst.asset_class, "name": name, "added_at": utc_now_ms()}],
        )
        return {"watchlist": self.watchlist(), "added": {"symbol": inst.symbol, "asset_class": inst.asset_class}}

    def remove_watchlist(self, symbol: str, asset_class: str) -> dict[str, Any]:
        sym = str(symbol or "").strip().upper()
        cls = str(asset_class or "").strip().lower()
        if cls == "crypto":
            sym = normalize_crypto_symbol(sym)
        if not sym or not cls:
            raise ApiError(400, "symbol and asset_class are required")
        before = int(self.db.scalar("SELECT COUNT(*) FROM watchlist WHERE symbol = ? AND asset_class = ?", [sym, cls]) or 0)
        self.db.execute("DELETE FROM watchlist WHERE symbol = ? AND asset_class = ?", [sym, cls])
        return {"removed": before > 0, "watchlist": self.watchlist()}

    def correlation(self) -> dict[str, Any]:
        snapshot = build_correlation_snapshot(self.providers, self.watchlist())
        snapshot["as_of"] = _iso(utc_now_ms())
        return snapshot

    def venues(self) -> dict[str, Any]:
        """Cross-venue crypto top-of-book comparison (OKX USDT vs Coinbase USD)."""
        result = self.providers.venues()
        result["as_of"] = _iso(utc_now_ms())
        return result

    def company(self, symbol: str) -> dict[str, Any]:
        """SEC EDGAR company profile, recent filings, and key fundamentals for a US ticker."""
        sym = str(symbol or "").strip().upper()
        if not sym:
            raise ApiError(400, "symbol is required")
        inst = get_instrument(sym, "stock")
        underlying = UNDERLYING_BY_SYMBOL.get(sym)
        if (
            inst is None or inst.asset_class not in {"stock", "etf"}
            or not STOCK_SYMBOL_RE.fullmatch(sym)
            or (underlying is not None and underlying.asset_class == "crypto_option")
        ):
            raise ApiError(400, "company insight supports US stock and ETF tickers only")
        try:
            result = self.providers.company_insight(sym)
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        if isinstance(result.get("as_of"), int):
            result["as_of"] = _iso(result["as_of"])
        return result

    def allocation(self) -> dict[str, Any]:
        """Inverse-volatility target allocation plan for the watchlist."""
        plan = build_allocation_plan(self.providers, self.watchlist())
        plan["as_of"] = _iso(utc_now_ms())
        return plan

    def research_lab(
        self,
        symbol: str,
        asset_class: str = "crypto",
        timeframe: str = "1d",
        *,
        fee_bps: float | str | None = None,
        slippage_bps: float | str | None = None,
        cost_bps: float | str | None = None,
    ) -> dict[str, Any]:
        """RL/model zoo with walk-forward folds, fees, slippage, and holdout gates."""
        try:
            result = run_research_lab(
                self.providers, symbol, asset_class, timeframe,
                fee_bps=None if fee_bps in (None, "") else float(fee_bps),
                slippage_bps=None if slippage_bps in (None, "") else float(slippage_bps),
                cost_bps=None if cost_bps in (None, "") else float(cost_bps),
            )
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return result

    def research_promotions(self) -> list[dict[str, Any]]:
        rows = self._rows(
            "SELECT * FROM research_promotions ORDER BY ts DESC LIMIT 12"
        )
        for row in rows:
            row["ts"] = _iso(row.get("ts"))
            row["gates"] = _loads(row.pop("gates_json", None), [])
        return rows

    def promote_research(self, body: dict[str, Any]) -> dict[str, Any]:
        """Promote a passing Research Lab model to paper only (strategy + capped rule)."""
        try:
            result = promote_research_model(self.settings, self.db, self.providers, body)
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, str(exc)) from exc
        try:
            self.db.insert_rows(
                "research_promotions",
                ["promotion_id", "ts", "strategy_id", "model", "symbol", "asset_class", "timeframe",
                 "fee_bps", "slippage_bps", "gates_json", "rule_id", "paper_only"],
                [{
                    "promotion_id": new_id("promo"), "ts": utc_now_ms(),
                    "strategy_id": result["strategy"]["strategy_id"], "model": result["model"],
                    "symbol": result["symbol"], "asset_class": result["asset_class"],
                    "timeframe": result["timeframe"], "fee_bps": result.get("fee_bps"),
                    "slippage_bps": result.get("slippage_bps"),
                    "gates_json": json_dumps(result["gates"]),
                    "rule_id": (result.get("rule") or {}).get("rule_id"), "paper_only": True,
                }],
            )
        except Exception:  # noqa: BLE001 - promotion result is still usable without the summary row
            pass
        return result

    def portfolio(self) -> dict[str, Any]:
        account_id = self.settings.paper_account_id
        paper = self._paper_snapshot()
        paper_extra: dict[str, Any] = {}
        if paper.get("exists"):
            equity_curve = self._rows(
                "SELECT ts, equity, cash, positions_value, exposure, drawdown FROM paper_equity "
                "WHERE account_id = ? ORDER BY ts DESC LIMIT 160", [account_id]
            )
            equity_curve.reverse()
            for point in equity_curve:
                point["ts"] = _iso(point.get("ts"))
            positions = self._rows(
                "SELECT symbol, quantity, avg_entry_price, strategy_id, entry_ts, entry_fees FROM paper_positions "
                "WHERE account_id = ? ORDER BY symbol", [account_id]
            )
            for p in positions:
                p["entry_ts"] = _iso(p.get("entry_ts"))
            orders = self._rows(
                "SELECT order_id, ts, symbol, side, quantity, requested_quantity, status, fill_price, fee, "
                "slippage_cost, notional, reason, strategy_id FROM paper_orders WHERE account_id = ? "
                "ORDER BY ts DESC LIMIT 15", [account_id]
            )
            for o in orders:
                o["ts"] = _iso(o.get("ts"))
            trades = self._rows(
                "SELECT trade_id, symbol, strategy_id, entry_ts, exit_ts, quantity, entry_price, exit_price, fees, "
                "pnl, return_pct, exit_reason FROM paper_trades WHERE account_id = ? ORDER BY exit_ts DESC LIMIT 12",
                [account_id],
            )
            for t in trades:
                t["entry_ts"] = _iso(t.get("entry_ts"))
                t["exit_ts"] = _iso(t.get("exit_ts"))
            filled = self._rows("SELECT side, notional, fee FROM paper_orders WHERE account_id = ? AND status = 'filled'", [account_id])
            realized = sum(float(r.get("pnl") or 0.0) for r in self._rows("SELECT pnl FROM paper_trades WHERE account_id = ?", [account_id]))
            fees_paid = sum(_num(r.get("fee")) or 0.0 for r in filled)
            buys = sum(_num(r.get("notional")) or 0.0 for r in filled if r.get("side") == "buy")
            sells = sum(_num(r.get("notional")) or 0.0 for r in filled if r.get("side") == "sell")
            starting = float(paper.get("starting_cash") or 0.0)
            equity = float(paper.get("equity") or starting)
            paper_extra = {
                "equity_curve": equity_curve,
                "positions": positions,
                "orders": orders,
                "trades": trades,
                "cashflow": {
                    "starting_cash": starting,
                    "buy_notional": buys,
                    "sell_notional": sells,
                    "fees_paid": fees_paid,
                    "realized_pnl": realized,
                    "unrealized_pnl": equity - starting - realized,
                    "cash": float(paper.get("cash") or 0.0),
                    "equity": equity,
                },
            }
        risk_policy = RiskPolicy()
        decisions = self._rows(
            "SELECT ts, source, approved, halted, new_entries_allowed, reasons_json, checks_json "
            "FROM risk_decisions ORDER BY ts DESC LIMIT 5"
        )
        for d in decisions:
            d["ts"] = _iso(d.get("ts"))
            d["reasons"] = _loads(d.pop("reasons_json", None), [])
            d["checks"] = _loads(d.pop("checks_json", None), [])
        events = self._rows(
            "SELECT ts, account_id, event_type, severity, message FROM risk_events ORDER BY ts DESC LIMIT 10"
        )
        for e in events:
            e["ts"] = _iso(e.get("ts"))
        try:
            reconciliation = live_sync.reconcile_live_account(self.settings, self.db, self.gateway)
        except Exception as exc:  # noqa: BLE001 - keep the paper portfolio available
            reconciliation = {**live_sync.live_reconciliation_view(self.settings, self.db), "error": str(exc)[:200]}
        return {
            "paper": {**paper, **paper_extra},
            "live_reconciliation": reconciliation,
            "ticket": ticket.ticket_portfolio(
                self.db, order_limit=30, providers=self.providers, protection_config=self.settings,
            ),
            "risk": {
                "policy": risk_policy.to_dict(),
                "decisions": decisions,
                "events": events,
                "latest": self._latest_risk(),
            },
            "generated_at": _iso(utc_now_ms()),
        }

    def research(self) -> dict[str, Any]:
        strategy_counts = {
            str(r["status"]): int(r["n"])
            for r in self._rows("SELECT status, COUNT(*) AS n FROM strategies GROUP BY status")
        }
        experiment_counts = {
            str(r["kind"]): int(r["n"])
            for r in self._rows("SELECT kind, COUNT(*) AS n FROM experiments GROUP BY kind")
        }
        val_totals = self.db.query(
            "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN passed THEN 1 ELSE 0 END), 0) AS p FROM validations"
        ).iloc[0]
        data_counts = self.db.query(
            "SELECT (SELECT COUNT(*) FROM candles) AS candles, (SELECT COUNT(DISTINCT symbol) FROM candles) AS symbols, "
            "(SELECT COUNT(*) FROM funding_rates) AS funding_rows, (SELECT COUNT(*) FROM news_articles) AS news_articles, "
            "(SELECT COUNT(*) FROM anomalies) AS anomalies, (SELECT COUNT(*) FROM ml_models) AS ml_models"
        ).iloc[0].to_dict()
        strategies = self._rows(
            "SELECT strategy_id, name, template, status, created_at FROM strategies "
            "ORDER BY CASE WHEN status = 'validated' THEN 0 ELSE 1 END, created_at DESC, strategy_id ASC LIMIT 12"
        )
        for s in strategies:
            s["created_at"] = _iso(s.get("created_at"))
        report_row = self._rows(
            "SELECT report_id, report_date, created_at, n_sections FROM report_runs ORDER BY created_at DESC LIMIT 1"
        )
        report = None
        if report_row:
            report = {**report_row[0], "created_at": _iso(report_row[0].get("created_at"))}
        anomalies = self._rows(
            "SELECT available_at, symbol, kind, direction, value, score FROM anomalies ORDER BY available_at DESC LIMIT 6"
        )
        for a in anomalies:
            a["available_at"] = _iso(a.get("available_at"))
        return {
            "strategies": strategy_counts,
            "experiments": experiment_counts,
            "validations": {
                "total": int(val_totals["n"] or 0),
                "passed": int(val_totals["p"] or 0),
                "latest": self._latest_validations(limit=16),
            },
            "data": {
                "candles": int(data_counts.get("candles") or 0),
                "symbols": int(data_counts.get("symbols") or 0),
                "funding_rows": int(data_counts.get("funding_rows") or 0),
                "news_articles": int(data_counts.get("news_articles") or 0),
                "anomalies": int(data_counts.get("anomalies") or 0),
                "ml_models": int(data_counts.get("ml_models") or 0),
            },
            "strategy_rows": strategies,
            "research_promotions": self.research_promotions(),
            "anomalies": anomalies,
            "news": self._recent_news(limit=12),
            "pulse": self._pulse_summary(),
            "latest_report": report,
            "migrations": list(FEATURE_MIGRATIONS),
            "migration_note": MIGRATION_NOTE,
        }

    def connections(self) -> dict[str, Any]:
        provider_status = self.providers.status()
        return {
            "providers": provider_status.get("providers") or [],
            "provider_errors": provider_status.get("last_errors") or {},
            "cache_entries": provider_status.get("cache_entries") or 0,
            "live": self._readiness(),
            "live_reconciliation": live_sync.live_reconciliation_view(self.settings, self.db),
            "execution_audits": live_mod.recent_audits(self.db, limit=12),
            "telegram": {
                "configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")),
                "mode": "telegram" if (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")) else "dry-run outbox",
            },
            "paper_gateway": {"active": True, "book": "sim-ticket", "strategy_account": self.settings.paper_account_id},
            "migrations": list(FEATURE_MIGRATIONS),
            "migration_note": MIGRATION_NOTE,
            "as_of": _iso(utc_now_ms()),
        }

    # ------------------------------------------------------------------ write endpoints
    def scan_sniper(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return sniper.run_sniper_scan(self.settings, self.db, self.providers, body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    def automation_rules(self) -> dict[str, Any]:
        return {
            "rules": automation.list_rules(self.db),
            "runs": automation.recent_runs(self.db, limit=25),
            "kinds": sorted(automation.RULE_KINDS),
        }

    def create_automation_rule(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = automation.create_rule(self.db, body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"rule": rule, "rules": automation.list_rules(self.db)}

    def update_automation_rule(self, rule_id: str, body: dict[str, Any]) -> dict[str, Any]:
        try:
            rule = automation.update_rule(self.db, rule_id, body)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"rule": rule, "rules": automation.list_rules(self.db)}

    def delete_automation_rule(self, rule_id: str) -> dict[str, Any]:
        try:
            automation.delete_rule(self.db, rule_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        return {"deleted": True, "rule_id": rule_id, "rules": automation.list_rules(self.db)}

    def run_automation_rule(self, rule_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            rule = automation.get_rule(self.db, rule_id)
        except KeyError as exc:
            raise ApiError(404, str(exc)) from exc
        result = automation.run_rule(
            self.settings, self.db, rule, trigger="manual", providers=self.providers, notifier=self._notifier()
        )
        if result.get("status") == "skipped":
            raise ApiError(409, result.get("summary") or "rule is already running")
        return {"result": result, "rule": automation.get_rule(self.db, rule_id)}

    def ticket_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return ticket.preview_ticket(self.db, self.providers, self.settings, body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc

    def ticket_order(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return ticket.submit_ticket_order(self.settings, self.db, self.providers, body)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc

    def ticket_cancel(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return ticket.cancel_ticket_order(
                self.db, str(body.get("order_id") or ""), providers=self.providers,
                protection_config=self.settings,
            )
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    def ticket_close(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return ticket.close_ticket_position(self.settings, self.db, self.providers, str(body.get("symbol") or ""))
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except PublicDataError as exc:
            raise ApiError(502, str(exc)) from exc

    def ticket_sync(self, body: dict[str, Any] | None = None) -> dict[str, Any]:
        """Fill open resting ticket limits whose public quote is now marketable (paper only)."""
        try:
            return ticket.process_open_ticket_orders(self.settings, self.db, self.providers)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc

    def run_paper_cycle(self) -> dict[str, Any]:
        trader = PaperTrader(self.settings, self.db, notifier=self._notifier())
        try:
            summary = trader.step()
        except Exception as exc:  # noqa: BLE001 - keep the dashboard informed
            raise ApiError(502, f"paper cycle failed: {type(exc).__name__}: {exc}") from exc
        finally:
            trader.close()
        return {
            "status": summary.get("status"),
            "ts": _iso(summary.get("ts")),
            "equity": summary.get("equity"),
            "cash": summary.get("cash"),
            "exposure": summary.get("exposure"),
            "drawdown": summary.get("drawdown"),
            "halted": summary.get("halted"),
            "reasons": summary.get("reasons") or [],
            "fills": summary.get("fills") or [],
            "orders": len(summary.get("orders") or []),
            "signals": {
                sym: {
                    "strategy_id": d.get("strategy_id"),
                    "signal": d.get("signal"),
                    "block_reason": d.get("block_reason"),
                }
                for sym, d in (summary.get("signals") or {}).items()
            },
        }

    def arm_live(self, body: dict[str, Any]) -> dict[str, Any]:
        confirm = body.get("confirm_real_money") is True or body.get("confirmRealMoney") is True
        try:
            self.arm_state.arm(
                str(body.get("phrase") or ""), self.gateway.readiness(), confirm_real_money=confirm
            )
        except live_mod.LiveTradingLocked as exc:
            raise ApiError(403, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return {"live": self._readiness()}

    def disarm_live(self) -> dict[str, Any]:
        self.arm_state.disarm()
        return {"live": self._readiness()}

    def live_test(self) -> dict[str, Any]:
        broker = str(getattr(self.gateway, "broker", "") or "")
        environment = str(getattr(self.gateway, "environment", "") or "")
        try:
            snapshot_fn = getattr(self.gateway, "account_snapshot", None) or self.gateway.test_connection
            result = snapshot_fn()
        except live_mod.LiveTradingLocked as exc:
            raise ApiError(403, str(exc)) from exc
        except live_mod.LiveOrderError as exc:
            self._record_live_check(broker, environment, False, None, str(exc))
            raise ApiError(502, str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            self._record_live_check(broker, environment, False, None, f"{type(exc).__name__}: {exc}")
            raise ApiError(502, f"{type(exc).__name__}: {exc}") from exc
        if not isinstance(result, dict):
            raise ApiError(502, "unexpected live account response")
        checked_ms = utc_now_ms()
        self._live_snapshot = {"ts": checked_ms, "data": result}
        self._record_live_check(broker or str(result.get("broker") or ""), environment or str(result.get("environment") or ""), True, result)
        try:
            live_sync.reconcile_live_account(self.settings, self.db, self.gateway, force=True)
        except Exception:  # noqa: BLE001 - the read-only test itself already succeeded
            pass
        out = dict(result)
        out["verified_with_credentials"] = True
        out["checked_at"] = _iso(checked_ms)
        return out

    def live_reconcile(self) -> dict[str, Any]:
        """Force one read-only reconciliation sync (never sends a broker order)."""
        return live_sync.reconcile_live_account(self.settings, self.db, self.gateway, force=True)

    def live_reconciliation(self) -> dict[str, Any]:
        return live_sync.reconcile_live_account(self.settings, self.db, self.gateway, force=False)

    def _live_option_contracts(self, watch_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        underlyings: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in watch_rows:
            cls = str(row.get("asset_class") or "").strip().lower()
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            if cls == "crypto":
                underlying = sym.split("/", 1)[0].split("-", 1)[0] + "-USD"
                kind = "crypto_option"
            elif cls in {"stock", "etf"}:
                underlying = sym
                kind = "stock_option"
            else:
                continue
            if underlying in seen:
                continue
            seen.add(underlying)
            underlyings.append((underlying, kind))
            if len(underlyings) >= 3:
                break
        if not underlyings:
            underlyings = [("BTC-USD", "crypto_option"), ("AAPL", "stock_option")]

        def load_chain(item: tuple[str, str]) -> list[dict[str, Any]]:
            underlying, kind = item
            try:
                if kind == "crypto_option":
                    summary = self.providers.crypto_option_summary(underlying)
                else:
                    summary = self.providers.stock_option_summary(underlying)
            except Exception:  # noqa: BLE001 - one chain failure must not break the live view
                return []
            if not isinstance(summary, dict) or summary.get("error"):
                return []
            spot = _num(summary.get("spot")) or 0.0
            contracts = [c for c in (summary.get("contracts") or []) if isinstance(c, dict)]
            contracts.sort(key=lambda c: (
                abs((_num(c.get("strike")) or spot) - spot) / spot if spot > 0 else 0.0,
                _num(c.get("dte")) if _num(c.get("dte")) is not None else 10**6,
                str(c.get("contract") or ""),
            ))
            rows: list[dict[str, Any]] = []
            for contract in contracts[:12]:
                row = dict(contract)
                row.setdefault("underlying", summary.get("underlying") or underlying)
                row.setdefault("asset_class", kind)
                if row.get("expiration") is None:
                    row["expiration"] = summary.get("expiration")
                if row.get("dte") is None:
                    row["dte"] = summary.get("dte")
                rows.append(row)
            return rows

        out: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(3, len(underlyings))) as pool:
            futures = [pool.submit(load_chain, item) for item in underlyings]
            for fut in as_completed(futures):
                try:
                    out.extend(fut.result())
                except Exception:  # noqa: BLE001
                    continue
        return out

    def live_overview(self, *, refresh: bool = False) -> dict[str, Any]:
        """Live account snapshot, read-only reconciliation, checks, and affordability analysis."""
        readiness = self._readiness()
        snapshot: dict[str, Any] | None = None
        account_error: str | None = None
        cached = False
        reconciliation: dict[str, Any]
        if readiness.get("configured"):
            reconciliation = live_sync.reconcile_live_account(
                self.settings, self.db, self.gateway, force=bool(refresh)
            )
            cached = bool(reconciliation.get("cached"))
            snapshot = reconciliation.get("snapshot") if isinstance(reconciliation.get("snapshot"), dict) else None
            if snapshot is not None:
                if reconciliation.get("credential_ok"):
                    readiness = self._readiness()
            else:
                account_error = (
                    reconciliation.get("error")
                    or (reconciliation.get("warnings") or [None])[0]
                    or "no live account snapshot available yet"
                )
        else:
            account_error = "; ".join(readiness.get("reasons") or ["live broker is not configured"])
            reconciliation = live_sync.live_reconciliation_view(self.settings, self.db)

        scan_candidates: list[dict[str, Any]] = []
        try:
            scan = sniper.latest_scan(self.db, limit=25)
            if scan:
                scan_candidates = [c for c in scan.get("candidates") or [] if c.get("eligible")]
        except Exception:  # noqa: BLE001 - analysis still works without a scan
            scan_candidates = []

        watch_rows = self.watchlist()[:30]
        watch_quotes: list[dict[str, Any]] = []
        if watch_rows:
            def load_quote(row: dict[str, Any]) -> dict[str, Any] | None:
                cls = str(row.get("asset_class") or "stock").strip().lower()
                inst = get_instrument(str(row.get("symbol") or ""), "crypto" if cls == "crypto" else (cls if cls in {"stock", "etf"} else "stock"))
                if inst is None:
                    return None
                quote = dict(self.providers.quote_for(inst.asset_class, inst.symbol))
                quote["symbol"] = inst.symbol
                quote["asset_class"] = inst.asset_class
                if not quote.get("name") or str(quote.get("name")) == inst.symbol:
                    quote["name"] = str(row.get("name") or inst.name)
                return quote

            with ThreadPoolExecutor(max_workers=min(6, max(1, len(watch_rows)))) as pool:
                futures = [pool.submit(load_quote, row) for row in watch_rows]
                for fut in as_completed(futures):
                    try:
                        q = fut.result()
                    except Exception:  # noqa: BLE001 - skip unquoted symbol
                        continue
                    if q is not None:
                        watch_quotes.append(q)

        try:
            limits = live_mod.live_limits(getattr(self.gateway, "_env", os.environ))
        except Exception:  # noqa: BLE001
            limits = live_mod.live_limits()
        cap = float(limits["max_order_notional"])
        option_contracts = self._live_option_contracts(watch_rows) if snapshot is not None else []
        now_iso = _iso(utc_now_ms())
        analysis = analyze_live_account(
            snapshot,
            readiness=readiness,
            scan_candidates=scan_candidates,
            watchlist_quotes=watch_quotes,
            option_contracts=option_contracts,
            max_notional=cap,
            options_max_loss=float(limits["options_max_loss"]),
            account_error=account_error,
            as_of=now_iso,
        )
        if snapshot is not None:
            snapshot = {**snapshot}
            for key in ("options_trading_level", "account_type", "status", "trade_permissions"):
                if not snapshot.get(key) and reconciliation.get("snapshot"):
                    snapshot[key] = (reconciliation.get("snapshot") or {}).get(key)
        return {
            "live": readiness,
            "session": readiness,
            "account": snapshot,
            "account_error": account_error,
            "account_cached": cached,
            "reconciliation": reconciliation,
            "analysis": analysis,
            "audits": live_mod.recent_audits(self.db, limit=10),
            "as_of": now_iso,
        }

    def live_order(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            result = live_mod.submit_live_order(self.db, self.arm_state, self.gateway, body)
        except live_mod.LiveTradingLocked as exc:
            raise ApiError(403, str(exc)) from exc
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        except live_mod.LiveOrderError as exc:
            raise ApiError(502, str(exc)) from exc
        try:
            live_sync.reconcile_live_account(self.settings, self.db, self.gateway, force=True)
        except Exception:  # noqa: BLE001 - a submitted order stands even if the read-only sync fails
            pass
        return result


__all__ = ["ApiError", "TerminalAPI"]
