"""Paper trading workflow with public data, stored signals, and independent risk checks."""

from __future__ import annotations

import json
import math
from typing import Any

import pandas as pd

from ..config import CostConfig, Settings
from ..data.client import MarketDataClient
from ..data.market import ingest_ticker
from ..datasets import load_feature_frame
from ..db import EXPERIMENT_COLUMNS, TICKER_COLUMNS, Database
from ..risk.manager import RiskManager, persist_decision, persist_risk_event
from ..risk.policy import RiskPolicy, RiskRequest, RiskState
from ..safety import PublicMarketClient
from ..strategies.ml import (
    is_ml_template,
    latest_ml_model_id,
    load_ml_model,
    ml_artifact_problem,
    ml_model_id_from_validation,
    predict_ml_proba,
    probabilities_to_target,
)
from ..strategies.registry import get_spec
from ..strategies.specs import StrategySpec
from ..strategies.templates import generate_signals
from ..utils import date_utc, json_dumps, new_id, timeframe_to_ms, utc_now_ms
from .broker import PaperBroker

EPS = 1e-12
WEIGHT_TOLERANCE = 0.01


def _finite_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _signal_block_reason(
    template: str, signal: float, detail: dict[str, Any]
) -> str | None:
    """Explain why a validated strategy does not request a long position now."""
    if signal >= 0.5:
        return None
    if template == "ml_logistic":
        prob = detail.get("ml_probability")
        threshold = detail.get("ml_probability_threshold")
        if prob is None:
            return "ML probability unavailable on latest bar"
        return f"ML probability {prob:.3f} is below threshold {float(threshold):.2f}"
    if template == "funding_contrarian":
        z = detail.get("funding_z")
        threshold = detail.get("funding_z_threshold")
        if z is None:
            return "funding z-score unavailable on latest bar"
        return f"funding z-score {z:.3f} is not below -{float(threshold):.2f}"
    return "signal is 0 on the latest closed bar"

PAPER_ORDER_COLUMNS = [
    "order_id", "account_id", "ts", "symbol", "side", "quantity", "requested_quantity", "status",
    "fill_price", "fee", "slippage_cost", "notional", "reason", "decision_id", "strategy_id", "signal_ts",
]
PAPER_FILL_COLUMNS = [
    "fill_id", "order_id", "account_id", "ts", "symbol", "side", "quantity", "price", "fee", "cash_after",
]
PAPER_TRADE_COLUMNS = [
    "trade_id", "account_id", "symbol", "strategy_id", "entry_ts", "exit_ts", "quantity",
    "entry_price", "exit_price", "fees", "pnl", "return_pct", "exit_reason",
]
PAPER_POSITION_COLUMNS = [
    "account_id", "symbol", "quantity", "avg_entry_price", "entry_fees", "strategy_id", "entry_ts", "updated_at",
]
PAPER_EQUITY_COLUMNS = [
    "snapshot_id", "account_id", "ts", "cash", "positions_value", "equity", "high_water_mark", "drawdown", "exposure",
]


def ensure_account(
    db: Database, account_id: str, starting_cash: float, *, now_ms: int | None = None
) -> dict[str, Any]:
    now = int(now_ms if now_ms is not None else utc_now_ms())
    existing = db.query("SELECT * FROM paper_accounts WHERE account_id = ?", [account_id])
    if existing.empty:
        db.insert_ignore_rows(
            "paper_accounts",
            [
                "account_id", "created_at", "updated_at", "starting_cash", "cash", "high_water_mark",
                "halted", "halt_reason", "last_equity", "day_key", "day_start_equity",
            ],
            [
                {
                    "account_id": account_id,
                    "created_at": now,
                    "updated_at": now,
                    "starting_cash": float(starting_cash),
                    "cash": float(starting_cash),
                    "high_water_mark": float(starting_cash),
                    "halted": False,
                    "halt_reason": None,
                    "last_equity": float(starting_cash),
                    "day_key": date_utc(now),
                    "day_start_equity": float(starting_cash),
                }
            ],
        )
    row = db.query("SELECT * FROM paper_accounts WHERE account_id = ?", [account_id]).iloc[0]
    return row.to_dict()


def load_positions(db: Database, account_id: str) -> dict[str, dict[str, Any]]:
    frame = db.query("SELECT * FROM paper_positions WHERE account_id = ? ORDER BY symbol", [account_id])
    out: dict[str, dict[str, Any]] = {}
    for row in frame.to_dict(orient="records"):
        if float(row["quantity"]) > EPS:
            out[row["symbol"]] = row
    return out


def latest_passed_validation(
    db: Database,
    symbol: str,
    *,
    exchange: str | None = None,
    timeframe: str | None = None,
) -> dict[str, Any] | None:
    """Pick the eligible passing holdout validation with the highest holdout Sharpe.

    Eligibility is single-authoritative: for a (strategy, symbol, exchange, timeframe) the
    most recent validation must have passed, and the strategy's current registry status must
    be 'validated'. An older pass can never be used after a later failure.
    """
    sql = """
        WITH ranked AS (
            SELECT v.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY v.strategy_id, v.symbol, v.exchange, v.timeframe
                       ORDER BY v.created_at DESC, v.validation_id DESC
                   ) AS rn
            FROM validations v
            WHERE v.symbol = ?
    """
    params: list[Any] = [symbol]
    if exchange is not None:
        sql += " AND v.exchange = ?"
        params.append(exchange)
    if timeframe is not None:
        sql += " AND v.timeframe = ?"
        params.append(timeframe)
    sql += """
        )
        SELECT r.* FROM ranked r
        JOIN strategies s ON s.strategy_id = r.strategy_id
        WHERE r.rn = 1 AND r.passed = TRUE AND s.status = 'validated'
    """
    frame = db.query(sql, params)
    best: dict[str, Any] | None = None
    best_sharpe = -math.inf
    for row in frame.to_dict(orient="records"):
        try:
            metrics = json.loads(row["metrics_json"])
            sharpe = float((metrics.get("holdout") or {}).get("sharpe", -math.inf))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if math.isfinite(sharpe) and sharpe > best_sharpe:
            best_sharpe = sharpe
            best = row
    return best


class PaperTrader:
    """One paper-trading cycle at a time. Never contacts an authenticated endpoint."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        *,
        policy: RiskPolicy | None = None,
        costs: CostConfig | None = None,
        market_client: Any | None = None,
        notifier: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.policy = policy or RiskPolicy()
        self.costs = costs or settings.costs
        self.broker = PaperBroker(self.costs)
        self.market_client = market_client
        self._owns_client = False
        self.notifier = notifier
        self._frame_cache: dict[str, tuple[int, pd.DataFrame]] = {}
        self._signal_cache: dict[tuple[str, str, int, str], dict[str, Any]] = {}

    def close(self) -> None:
        if self._owns_client and self.market_client is not None:
            try:
                self.market_client.close()
            except Exception:  # noqa: BLE001
                pass
            self.market_client = None
            self._owns_client = False

    def _client(self) -> Any:
        if self.market_client is None:
            self.market_client = MarketDataClient(PublicMarketClient(self.settings.exchange))
            self._owns_client = True
        return self.market_client

    def _frame(self, symbol: str) -> pd.DataFrame:
        last_ts = self.db.scalar(
            "SELECT MAX(ts) FROM candles WHERE exchange = ? AND symbol = ? AND timeframe = ?",
            [self.settings.exchange, symbol, self.settings.timeframe],
        )
        if last_ts is None:
            return pd.DataFrame()
        cached = self._frame_cache.get(symbol)
        if cached is not None and cached[0] == int(last_ts):
            return cached[1]
        frame = load_feature_frame(self.db, self.settings, symbol=symbol)
        self._frame_cache[symbol] = (int(last_ts), frame)
        return frame

    def _resolve_strategy(
        self,
        symbol: str,
        positions: dict[str, dict[str, Any]],
        *,
        strategy_id: str | None = None,
    ) -> tuple[StrategySpec | None, dict[str, Any] | None]:
        held = positions.get(symbol)
        if strategy_id:
            bound_id = str(strategy_id).strip()
            if held and held.get("strategy_id"):
                if str(held["strategy_id"]) != bound_id:
                    return None, None
                try:
                    return get_spec(self.db, bound_id), {
                        "source": "position_strategy",
                        "validation_id": None,
                        "strategy_id": bound_id,
                        "validation": None,
                    }
                except KeyError:
                    return None, None
            frame = self.db.query(
                "SELECT * FROM validations WHERE strategy_id = ? AND symbol = ? AND exchange = ? "
                "AND timeframe = ? AND passed = TRUE ORDER BY created_at DESC LIMIT 1",
                [bound_id, symbol, self.settings.exchange, self.settings.timeframe],
            )
            if frame.empty:
                return None, None
            validation = frame.to_dict(orient="records")[0]
            try:
                spec = get_spec(self.db, bound_id)
            except KeyError:
                return None, None
            return spec, {
                "source": "bound_strategy",
                "validation_id": validation.get("validation_id"),
                "strategy_id": bound_id,
                "holdout_experiment_id": validation.get("experiment_id"),
                "validation": validation,
            }
        if held and held.get("strategy_id"):
            try:
                return get_spec(self.db, str(held["strategy_id"])), {
                    "source": "position_strategy",
                    "validation_id": None,
                    "strategy_id": str(held["strategy_id"]),
                    "validation": None,
                }
            except KeyError:
                pass
        validation = latest_passed_validation(
            self.db,
            symbol,
            exchange=self.settings.exchange,
            timeframe=self.settings.timeframe,
        )
        if validation is None:
            return None, None
        try:
            spec = get_spec(self.db, validation["strategy_id"])
        except KeyError:
            return None, None
        return spec, {
            "source": "validated_strategy",
            "validation_id": validation["validation_id"],
            "strategy_id": spec.strategy_id,
            "holdout_experiment_id": validation["experiment_id"],
            "validation": validation,
        }

    def _ml_model_artifact(
        self, symbol: str, spec: StrategySpec, meta: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Resolve the frozen ML artifact bound to the selected validation."""
        if not is_ml_template(spec.template):
            return None, None
        validation = (meta or {}).get("validation")
        validation_split_ts = None
        if validation is not None:
            model_id = ml_model_id_from_validation(validation)
            if not model_id:
                return None, None
            validation_split_ts = validation.get("split_ts")
        else:
            model_id = latest_ml_model_id(
                self.db, spec.strategy_id, symbol, self.settings.exchange, self.settings.timeframe
            )
        if not model_id:
            return None, None
        try:
            artifact = load_ml_model(self.db, model_id)
        except (KeyError, ValueError, TypeError, json.JSONDecodeError):
            return None, None
        if ml_artifact_problem(
            artifact,
            spec=spec,
            symbol=symbol,
            exchange=self.settings.exchange,
            timeframe=self.settings.timeframe,
            validation_split_ts=validation_split_ts,
        ) is not None:
            return None, None
        return artifact, model_id

    def step(
        self,
        *,
        now_ms: int | None = None,
        symbols: tuple[str, ...] | list[str] | None = None,
        max_orders_per_run: int | None = None,
        max_order_notional: float | None = None,
        strategy_id: str | None = None,
        max_orders_per_day: int | None = None,
    ) -> dict[str, Any]:
        settings = self.settings
        db = self.db
        now = int(now_ms if now_ms is not None else utc_now_ms())
        account_id = settings.paper_account_id
        account = ensure_account(db, account_id, settings.paper_starting_cash, now_ms=now)
        positions = load_positions(db, account_id)
        held_symbols = set(positions)
        universe = tuple(dict.fromkeys([*(symbols or settings.symbols), *sorted(held_symbols)]))
        client = self._client()
        errors: list[dict[str, Any]] = []
        tickers: dict[str, dict[str, Any]] = {}

        # --- public top-of-book snapshots ------------------------------------------------
        for symbol in universe:
            try:
                ticker = client.snapshot_ticker(symbol, now_ms=now)
                tickers[symbol] = ticker
                db.upsert_rows("tickers", TICKER_COLUMNS, [ticker])
                db.log_ingestion(
                    component="ticker",
                    source=settings.exchange,
                    symbol=symbol,
                    status="ok",
                    started_at=now,
                    rows=1,
                    details={"ts": ticker["ts"], "bid": ticker["bid"], "ask": ticker["ask"], "last": ticker["last"]},
                )
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
                errors.append({"kind": "ticker", "symbol": symbol, "error": err})
                db.log_ingestion(
                    component="ticker", source=settings.exchange, symbol=symbol, status="error",
                    started_at=now, rows=0, error=err,
                )
        missing_held = sorted(sym for sym in held_symbols if sym not in tickers)
        if missing_held:
            message = f"Paper cycle aborted: no quote for held position(s) {', '.join(missing_held)}"
            persist_risk_event(
                db, event_type="missing_quote", severity="warning", message=message,
                account_id=account_id, details={"errors": errors, "held_symbols": sorted(held_symbols)}, ts_ms=now,
            )
            return {
                "status": "aborted", "reason": message, "account_id": account_id, "ts": now,
                "errors": errors, "orders": [], "fills": [], "trades": [], "notifications": [],
                "halted": bool(account["halted"]),
            }

        marks = {sym: 0.5 * (float(t["bid"]) + float(t["ask"])) for sym, t in tickers.items()}
        cash = float(account["cash"])
        positions_value = sum(float(p["quantity"]) * marks[sym] for sym, p in positions.items())
        equity = cash + positions_value
        if equity <= 0:
            message = f"Paper cycle aborted: non-positive equity {equity}"
            persist_risk_event(
                db, event_type="invalid_equity", severity="critical", message=message,
                account_id=account_id, ts_ms=now,
            )
            return {
                "status": "aborted", "reason": message, "account_id": account_id, "ts": now,
                "errors": errors, "orders": [], "fills": [], "trades": [], "notifications": [],
                "halted": bool(account["halted"]), "equity": equity,
            }
        current_weights = {
            sym: (float(pos["quantity"]) * marks[sym] / equity) if sym in marks else 0.0
            for sym, pos in positions.items()
        }

        # --- signals from stored closed candles and causal features ----------------------
        bound_strategy_id = str(strategy_id).strip() if strategy_id else None
        day_start_ms = int(now) - (int(now) % 86_400_000)
        daily_buy_orders_before = 0
        if max_orders_per_day is not None:
            daily_sql = (
                "SELECT COUNT(*) FROM paper_orders WHERE account_id = ? AND side = 'buy' "
                "AND status = 'filled' AND ts >= ?"
            )
            daily_params: list[Any] = [account_id, day_start_ms]
            if bound_strategy_id:
                daily_sql += " AND strategy_id = ?"
                daily_params.append(bound_strategy_id)
            daily_buy_orders_before = int(db.scalar(daily_sql, daily_params) or 0)
        tf_ms = timeframe_to_ms(settings.timeframe)
        desired_weights: dict[str, float] = {sym: 0.0 for sym in universe}
        volatilities: dict[str, float] = {sym: float("nan") for sym in universe}
        signal_details: dict[str, dict[str, Any]] = {}
        bar_ages: list[float] = []
        reference_qv: dict[str, float | None] = {}
        for symbol in universe:
            held_scope = positions.get(symbol)
            if (
                bound_strategy_id
                and held_scope
                and held_scope.get("strategy_id")
                and str(held_scope["strategy_id"]) != bound_strategy_id
            ):
                desired_weights[symbol] = current_weights.get(symbol, 0.0)
                signal_details[symbol] = {
                    "strategy_id": str(held_scope["strategy_id"]), "validation_id": None, "signal": 0.0,
                    "signal_ts": None, "bar_close_ts": None, "bar_age_seconds": None,
                    "block_reason": "symbol is held by another strategy; bound rule does not manage it",
                }
                continue
            spec, meta = self._resolve_strategy(symbol, positions, strategy_id=bound_strategy_id)
            if spec is None:
                signal_details[symbol] = {
                    "strategy_id": None, "validation_id": None, "signal": 0.0,
                    "signal_ts": None, "bar_close_ts": None, "bar_age_seconds": None,
                    "block_reason": "no validated strategy for this symbol",
                }
                continue
            frame = self._frame(symbol)
            if frame.empty:
                signal_details[symbol] = {
                    "strategy_id": spec.strategy_id, "validation_id": (meta or {}).get("validation_id"),
                    "signal": 0.0, "signal_ts": None, "bar_close_ts": None, "bar_age_seconds": None,
                    "error": "no stored candles",
                    "block_reason": "no stored candles",
                }
                bar_ages.append(float(self.policy.max_bar_age_seconds) + 1.0)
                continue
            last = frame.iloc[-1]
            last_ts = int(last["ts"])
            model_artifact, ml_model_id = self._ml_model_artifact(symbol, spec, meta)
            if is_ml_template(spec.template):
                artifact_error = None
                if model_artifact is None:
                    artifact_error = "missing or mismatched ML model artifact"
                elif int(model_artifact["model"].trained_end_ts) >= last_ts:
                    artifact_error = "ML model training window is not strictly before the latest bar"
                elif int(model_artifact["model"].label_end_ts) > last_ts:
                    artifact_error = "ML model labels are not known before the latest bar"
                elif (
                    int(model_artifact["model"].label_end_ts) < int(model_artifact["model"].trained_end_ts)
                    or int(model_artifact["model"].label_end_ts) > int(model_artifact["split_ts"])
                ):
                    artifact_error = "ML model training labels reach past the validation split"
                if artifact_error is not None:
                    signal_details[symbol] = {
                        "strategy_id": spec.strategy_id,
                        "validation_id": (meta or {}).get("validation_id"),
                        "source": (meta or {}).get("source"),
                        "ml_model_id": ml_model_id,
                        "signal": 0.0,
                        "signal_ts": last_ts,
                        "bar_close_ts": last_ts + tf_ms,
                        "bar_age_seconds": None,
                        "error": artifact_error,
                        "block_reason": artifact_error,
                    }
                    # Block orders until the eligibility artifact problem is fixed.
                    bar_ages.append(float(self.policy.max_bar_age_seconds) + 1.0)
                    continue
            cache_key = (symbol, spec.strategy_id, last_ts, ml_model_id or "")
            if cache_key not in self._signal_cache:
                try:
                    metric_detail: dict[str, Any] = {}
                    if model_artifact is not None:
                        model = model_artifact["model"]
                        proba = predict_ml_proba(frame, model)
                        latest_prob = _finite_float(proba[-1]) if len(proba) else None
                        threshold = float(spec.params.get("prob_threshold", 0.5))
                        hold_bars = int(
                            model.hyperparams.get("hold_bars", model.hyperparams.get("horizon", 1))
                        )
                        target = probabilities_to_target(proba, threshold, hold_bars)
                        sig_series = pd.Series(target, index=frame.index)
                        metric_detail = {
                            "ml_probability": latest_prob,
                            "ml_probability_threshold": threshold,
                        }
                    else:
                        sig_series = generate_signals(frame, spec)
                        if spec.template == "funding_contrarian":
                            window = int(spec.params.get("funding_window", 168))
                            metric_detail = {
                                "funding_z": _finite_float(last.get(f"funding_z_{window}")),
                                "funding_z_window": window,
                                "funding_z_threshold": float(spec.params.get("z_threshold", 2.0)),
                            }
                except Exception as exc:  # noqa: BLE001 - artifact failure must block, not crash the cycle
                    if not is_ml_template(spec.template):
                        raise
                    signal_details[symbol] = {
                        "strategy_id": spec.strategy_id,
                        "validation_id": (meta or {}).get("validation_id"),
                        "source": (meta or {}).get("source"),
                        "ml_model_id": ml_model_id,
                        "signal": 0.0,
                        "signal_ts": last_ts,
                        "bar_close_ts": last_ts + tf_ms,
                        "bar_age_seconds": None,
                        "error": f"ML prediction failed: {type(exc).__name__}: {exc}",
                        "block_reason": f"ML prediction failed: {type(exc).__name__}: {exc}",
                    }
                    bar_ages.append(float(self.policy.max_bar_age_seconds) + 1.0)
                    continue
                self._signal_cache[cache_key] = {
                    "signal": 1.0 if float(sig_series.iloc[-1]) >= 0.5 else 0.0,
                    **metric_detail,
                }
            cached_signal = self._signal_cache[cache_key]
            signal = float(cached_signal["signal"])
            close_ts = last_ts + tf_ms
            age = max(0.0, (now - close_ts) / 1000.0)
            bar_ages.append(age)
            desired_weights[symbol] = signal
            rv = float(last.get("rv_720", float("nan"))) if pd.notna(last.get("rv_720", float("nan"))) else float("nan")
            volatilities[symbol] = rv
            qv = float(last.get("quote_volume", 0.0)) if pd.notna(last.get("quote_volume", 0.0)) else 0.0
            reference_qv[symbol] = qv if qv > 0 else None
            signal_details[symbol] = {
                "strategy_id": spec.strategy_id,
                "template": spec.template,
                "validation_id": (meta or {}).get("validation_id"),
                "source": (meta or {}).get("source"),
                "ml_model_id": ml_model_id,
                "signal": signal,
                "signal_ts": last_ts,
                "bar_close_ts": close_ts,
                "bar_age_seconds": age,
                "close": float(last["close"]),
                **{k: v for k, v in cached_signal.items() if k != "signal"},
                "block_reason": _signal_block_reason(spec.template, signal, cached_signal),
            }

        bar_age_seconds = max(bar_ages) if bar_ages else 0.0
        used_quotes = [sym for sym in universe if sym in tickers and (sym in held_symbols or desired_weights.get(sym, 0.0) > 0)]
        quote_age_seconds = max(
            [max(0.0, (now - int(tickers[sym]["ts"])) / 1000.0) for sym in used_quotes] or [0.0]
        )

        # --- independent risk decision ---------------------------------------------------
        state = RiskState(
            peak_equity=float(account["high_water_mark"]),
            day_key=str(account["day_key"] or ""),
            day_start_equity=float(account["day_start_equity"] or account["starting_cash"]),
            halted=bool(account["halted"]),
            halt_reason=account["halt_reason"],
        )
        was_halted = bool(account["halted"])
        manager = RiskManager(self.policy, state=state, initial_equity=float(account["starting_cash"]))
        decision = manager.evaluate(
            RiskRequest(
                ts_ms=now,
                equity=equity,
                current_weights=current_weights,
                desired_weights=desired_weights,
                volatilities=volatilities,
                quote_age_seconds=quote_age_seconds,
                bar_age_seconds=bar_age_seconds,
                day_key=date_utc(now),
            )
        )
        decision_id = new_id("risk")
        experiment_id = new_id("exp")
        new_kill = bool(decision.halted and not was_halted)

        # --- translate approved target weights into simulated paper orders ---------------
        position_states: dict[str, dict[str, Any]] = {
            sym: {
                "quantity": float(p["quantity"]),
                "avg_entry_price": float(p["avg_entry_price"]),
                "entry_fees": float(p["entry_fees"] or 0.0),
                "strategy_id": p["strategy_id"],
                "entry_ts": int(p["entry_ts"]),
            }
            for sym, p in positions.items()
        }
        order_rows: list[dict[str, Any]] = []
        fill_rows: list[dict[str, Any]] = []
        trade_rows: list[dict[str, Any]] = []
        filled_summaries: list[dict[str, Any]] = []
        keys = sorted(set(universe) | set(positions))
        approved = decision.approved_weights

        if decision.approved:
            # Sells first to free cash, then buys. Optional caps limit new buy orders.
            ordered_keys = sorted(keys, key=lambda s: (0 if approved.get(s, 0.0) < current_weights.get(s, 0.0) - EPS else 1, s))
            entry_orders = 0
            for sym in ordered_keys:
                if sym not in tickers:
                    continue
                bid = float(tickers[sym]["bid"])
                ask = float(tickers[sym]["ask"])
                mid = 0.5 * (bid + ask)
                cur = position_states.get(sym)
                cur_qty = float(cur["quantity"]) if cur else 0.0
                cur_w = (cur_qty * mid / equity) if equity > 0 else 0.0
                target_w = float(approved.get(sym, 0.0))
                diff_w = target_w - cur_w
                full_exit = target_w <= EPS and cur_qty > EPS
                new_entry = target_w > EPS and cur_qty <= EPS
                if not (full_exit or new_entry) and abs(diff_w) < WEIGHT_TOLERANCE:
                    continue
                target_qty = target_w * equity / mid
                delta = target_qty - cur_qty
                strat_id = (signal_details.get(sym) or {}).get("strategy_id") or (cur or {}).get("strategy_id")
                sig_ts = (signal_details.get(sym) or {}).get("signal_ts")
                if delta < -EPS and cur is not None:
                    requested_qty = min(-delta, cur_qty)
                    if requested_qty <= EPS:
                        continue
                    est_notional = requested_qty * bid
                    if est_notional < settings.min_trade_notional and not full_exit:
                        order_rows.append(self._skipped_order(
                            account_id, now, sym, "sell", requested_qty, "below_min_trade_notional",
                            decision_id, cur["strategy_id"] or strat_id, sig_ts,
                        ))
                        continue
                    qty = min(requested_qty, cur_qty)
                    quote = self.broker.quote("sell", qty, bid, ask, reference_quote_volume=reference_qv.get(sym))
                    order_id = new_id("porder")
                    fill_id = new_id("pfill")
                    net = qty * quote.fill_price - quote.fee
                    cash += net
                    old_qty = cur_qty
                    allocated_entry_fee = cur["entry_fees"] * (qty / old_qty) if old_qty > 0 else 0.0
                    cost_basis_sold = cur["avg_entry_price"] * qty + allocated_entry_fee
                    pnl = net - cost_basis_sold
                    remaining = old_qty - qty
                    exit_reason = "risk_exit" if (decision.halted or desired_weights.get(sym, 0.0) > EPS) else "signal_exit"
                    trade_rows.append(
                        {
                            "trade_id": new_id("ptrade"), "account_id": account_id, "symbol": sym,
                            "strategy_id": cur["strategy_id"] or strat_id, "entry_ts": cur["entry_ts"],
                            "exit_ts": now, "quantity": float(qty), "entry_price": float(cur["avg_entry_price"]),
                            "exit_price": float(quote.fill_price), "fees": float(allocated_entry_fee + quote.fee),
                            "pnl": float(pnl), "return_pct": float(pnl / cost_basis_sold) if cost_basis_sold > 0 else 0.0,
                            "exit_reason": exit_reason,
                        }
                    )
                    if remaining <= 1e-10:
                        position_states.pop(sym, None)
                        remaining = 0.0
                    else:
                        cur["quantity"] = remaining
                        cur["entry_fees"] = max(0.0, cur["entry_fees"] - allocated_entry_fee)
                    order_rows.append(self._filled_order(
                        order_id, account_id, now, sym, "sell", qty, requested_qty, quote, decision_id,
                        cur["strategy_id"] or strat_id, sig_ts, "risk_approved_target" if exit_reason == "risk_exit" else "signal_exit",
                    ))
                    fill_rows.append(self._fill_row(fill_id, order_id, account_id, now, sym, "sell", qty, quote.fill_price, quote.fee, cash))
                    filled_summaries.append({"side": "sell", "symbol": sym, "quantity": float(qty), "fill_price": float(quote.fill_price), "fee": float(quote.fee)})
                elif delta > EPS:
                    if max_orders_per_run is not None and entry_orders >= max(0, int(max_orders_per_run)):
                        order_rows.append(self._skipped_order(
                            account_id, now, sym, "buy", float(delta), "max_orders_per_run_cap",
                            decision_id, strat_id, sig_ts,
                        ))
                        continue
                    if max_orders_per_day is not None and (
                        daily_buy_orders_before + entry_orders >= max(0, int(max_orders_per_day))
                    ):
                        order_rows.append(self._skipped_order(
                            account_id, now, sym, "buy", float(delta), "max_orders_per_day_cap",
                            decision_id, strat_id, sig_ts,
                        ))
                        continue
                    requested_qty = float(delta)
                    qty = requested_qty
                    for _ in range(6):
                        quote = self.broker.quote("buy", qty, bid, ask, reference_quote_volume=reference_qv.get(sym))
                        if max_order_notional is not None and max_order_notional > 0 and qty * quote.fill_price > max_order_notional + 1e-9:
                            qty = max_order_notional / max(float(quote.fill_price), 1e-9)
                            continue
                        total = qty * quote.fill_price + quote.fee
                        if total <= cash + 1e-9:
                            break
                        qty *= max(0.0, min(0.999999, cash / total)) if total > 0 else 0.0
                    if qty <= EPS or qty * bid < settings.min_trade_notional:
                        order_rows.append(self._skipped_order(
                            account_id, now, sym, "buy", requested_qty, "insufficient_cash_or_below_min_notional",
                            decision_id, strat_id, sig_ts,
                        ))
                        continue
                    quote = self.broker.quote("buy", qty, bid, ask, reference_quote_volume=reference_qv.get(sym))
                    total = qty * quote.fill_price + quote.fee
                    if total > cash + 1e-9:
                        order_rows.append(self._skipped_order(
                            account_id, now, sym, "buy", requested_qty, "insufficient_cash",
                            decision_id, strat_id, sig_ts,
                        ))
                        continue
                    order_id = new_id("porder")
                    fill_id = new_id("pfill")
                    cash -= total
                    if abs(cash) < 1e-9:
                        cash = 0.0
                    if cur is not None:
                        new_qty = cur_qty + qty
                        cur["avg_entry_price"] = (cur["avg_entry_price"] * cur_qty + quote.fill_price * qty) / new_qty
                        cur["entry_fees"] += quote.fee
                        cur["quantity"] = new_qty
                        cur["strategy_id"] = cur["strategy_id"] or strat_id
                    else:
                        position_states[sym] = {
                            "quantity": float(qty), "avg_entry_price": float(quote.fill_price),
                            "entry_fees": float(quote.fee), "strategy_id": strat_id, "entry_ts": now,
                        }
                    entry_orders += 1
                    order_rows.append(self._filled_order(
                        order_id, account_id, now, sym, "buy", qty, requested_qty, quote, decision_id,
                        strat_id, sig_ts, "risk_approved_entry" if new_entry else "risk_approved_rebalance",
                    ))
                    fill_rows.append(self._fill_row(fill_id, order_id, account_id, now, sym, "buy", qty, quote.fill_price, quote.fee, cash))
                    filled_summaries.append({"side": "buy", "symbol": sym, "quantity": float(qty), "fill_price": float(quote.fill_price), "fee": float(quote.fee)})

        # --- mark to market and persist the whole cycle atomically ----------------------
        positions_value_final = sum(
            float(p["quantity"]) * marks[sym] for sym, p in position_states.items() if sym in marks
        )
        equity_final = cash + positions_value_final
        previous_hwm = max(float(account["high_water_mark"]), float(decision.state.peak_equity))
        hwm_final = max(previous_hwm, equity_final)
        drawdown_final = 1.0 - equity_final / hwm_final if hwm_final > 0 else 0.0
        exposure_final = positions_value_final / equity_final if equity_final > 0 else 0.0
        halted_final = bool(decision.halted)
        halt_reason_final = decision.state.halt_reason

        risk_row = {
            "decision_id": decision_id, "ts": now, "source": "paper", "account_id": account_id,
            "experiment_id": experiment_id, "approved": bool(decision.approved), "halted": halted_final,
            "new_entries_allowed": bool(decision.new_entries_allowed),
            "reasons_json": json_dumps(list(decision.reasons)),
            "checks_json": json_dumps(list(decision.checks)),
            "desired_weights_json": json_dumps(desired_weights),
            "approved_weights_json": json_dumps(approved),
            "policy_json": json_dumps(self.policy.to_dict()),
        }
        experiment_config = {
            "account_id": account_id,
            "decision_id": decision_id,
            "desired_weights": desired_weights,
            "approved_weights": approved,
            "signals": signal_details,
            "quote_age_seconds": quote_age_seconds,
            "bar_age_seconds": bar_age_seconds,
            "costs": self.costs.__dict__,
            "risk_policy": self.policy.to_dict(),
            "bound_strategy_id": bound_strategy_id,
            "max_orders_per_run": max_orders_per_run,
            "max_order_notional": max_order_notional,
            "max_orders_per_day": max_orders_per_day,
            "daily_buy_orders_before": daily_buy_orders_before,
            "n_filled_orders": len(filled_summaries),
            "n_skipped_orders": sum(1 for o in order_rows if o["status"] == "skipped"),
        }
        with db.session():
            db.insert_rows(
                "experiments",
                EXPERIMENT_COLUMNS,
                [
                    {
                        "experiment_id": experiment_id, "kind": "paper", "strategy_id": None, "symbol": None,
                        "created_at": now, "data_start": now, "data_end": now, "dataset_hash": None,
                        "config_json": json_dumps(experiment_config), "code_version": "0.1.0",
                        "status": "completed",
                        "notes": f"Paper cycle {account_id}: {len(filled_summaries)} fills, equity={equity_final:.4f}, halted={halted_final}",
                    }
                ],
            )
            db.insert_rows(
                "risk_decisions",
                [
                    "decision_id", "ts", "source", "account_id", "experiment_id", "approved", "halted",
                    "new_entries_allowed", "reasons_json", "checks_json", "desired_weights_json",
                    "approved_weights_json", "policy_json",
                ],
                [risk_row],
            )
            if new_kill:
                db.insert_rows(
                    "risk_events",
                    ["event_id", "ts", "account_id", "event_type", "severity", "message", "details_json"],
                    [
                        {
                            "event_id": new_id("revent"), "ts": now, "account_id": account_id,
                            "event_type": "kill_switch", "severity": "critical",
                            "message": f"Drawdown kill switch latched: {halt_reason_final}",
                            "details_json": json_dumps({"decision_id": decision_id, "equity": equity_final, "reasons": list(decision.reasons)}),
                        }
                    ],
                )
            if order_rows:
                db.insert_rows("paper_orders", PAPER_ORDER_COLUMNS, order_rows)
            if fill_rows:
                db.insert_rows("paper_fills", PAPER_FILL_COLUMNS, fill_rows)
            if trade_rows:
                db.insert_rows("paper_trades", PAPER_TRADE_COLUMNS, trade_rows)
            db.execute("DELETE FROM paper_positions WHERE account_id = ?", [account_id])
            if position_states:
                db.insert_rows(
                    "paper_positions",
                    PAPER_POSITION_COLUMNS,
                    [
                        {
                            "account_id": account_id, "symbol": sym, "quantity": float(p["quantity"]),
                            "avg_entry_price": float(p["avg_entry_price"]), "entry_fees": float(p["entry_fees"]),
                            "strategy_id": p["strategy_id"], "entry_ts": int(p["entry_ts"]), "updated_at": now,
                        }
                        for sym, p in sorted(position_states.items())
                    ],
                )
            db.insert_rows(
                "paper_equity",
                PAPER_EQUITY_COLUMNS,
                [
                    {
                        "snapshot_id": new_id("peq"), "account_id": account_id, "ts": now, "cash": float(cash),
                        "positions_value": float(positions_value_final), "equity": float(equity_final),
                        "high_water_mark": float(hwm_final), "drawdown": float(drawdown_final),
                        "exposure": float(exposure_final),
                    }
                ],
            )
            db.execute(
                """
                UPDATE paper_accounts SET updated_at = ?, cash = ?, high_water_mark = ?, halted = ?,
                    halt_reason = ?, last_equity = ?, day_key = ?, day_start_equity = ?
                WHERE account_id = ?
                """,
                [
                    now, float(cash), float(hwm_final), halted_final, halt_reason_final, float(equity_final),
                    decision.state.day_key, float(decision.state.day_start_equity), account_id,
                ],
            )

        # --- notifications only after the ledger commit ---------------------------------
        notifications: list[Any] = []
        if self.notifier is not None:
            if filled_summaries:
                lines = [
                    f"{f['side'].upper()} {f['quantity']:.8g} {f['symbol']} @ {f['fill_price']:.8g} (fee {f['fee']:.4f})"
                    for f in filled_summaries
                ]
                msg = (
                    f"Paper fills [{account_id}]\n" + "\n".join(lines)
                    + f"\nEquity: {equity_final:.2f} | Cash: {cash:.2f} | Exposure: {exposure_final:.2%}"
                    + "\nSimulation only. No real orders."
                )
                notifications.append(
                    self.notifier.send(
                        event_type="paper_fill", message=msg,
                        meta={"account_id": account_id, "decision_id": decision_id, "fills": filled_summaries},
                    )
                )
            if new_kill:
                msg = (
                    f"RISK KILL SWITCH [{account_id}]\n{halt_reason_final}. "
                    f"Equity {equity_final:.2f}. New entries blocked; positions flattened if data was fresh."
                )
                notifications.append(
                    self.notifier.send(
                        event_type="risk_kill_switch", message=msg,
                        meta={"account_id": account_id, "decision_id": decision_id, "halt_reason": halt_reason_final},
                    )
                )

        return {
            "status": "ok" if not errors else "ok_with_errors",
            "account_id": account_id,
            "ts": now,
            "equity": float(equity_final),
            "cash": float(cash),
            "positions_value": float(positions_value_final),
            "exposure": float(exposure_final),
            "drawdown": float(drawdown_final),
            "high_water_mark": float(hwm_final),
            "halted": halted_final,
            "halt_reason": halt_reason_final,
            "new_kill_switch": new_kill,
            "approved": bool(decision.approved),
            "new_entries_allowed": bool(decision.new_entries_allowed),
            "reasons": list(decision.reasons),
            "desired_weights": desired_weights,
            "approved_weights": approved,
            "signals": signal_details,
            "quote_age_seconds": quote_age_seconds,
            "bar_age_seconds": bar_age_seconds,
            "decision_id": decision_id,
            "experiment_id": experiment_id,
            "orders": order_rows,
            "fills": filled_summaries,
            "trades": trade_rows,
            "positions": {
                sym: {k: (float(v) if isinstance(v, (int, float)) else v) for k, v in p.items()}
                for sym, p in position_states.items()
            },
            "notifications": notifications,
            "errors": errors,
        }

    @staticmethod
    def _filled_order(
        order_id: str, account_id: str, now: int, symbol: str, side: str, quantity: float,
        requested_quantity: float, quote, decision_id: str, strategy_id: str | None, signal_ts: int | None,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "order_id": order_id, "account_id": account_id, "ts": now, "symbol": symbol, "side": side,
            "quantity": float(quantity), "requested_quantity": float(requested_quantity), "status": "filled",
            "fill_price": float(quote.fill_price), "fee": float(quote.fee), "slippage_cost": float(quote.slippage_cost),
            "notional": float(quote.notional), "reason": reason, "decision_id": decision_id,
            "strategy_id": strategy_id, "signal_ts": signal_ts,
        }

    @staticmethod
    def _skipped_order(
        account_id: str, now: int, symbol: str, side: str, requested_quantity: float, reason: str,
        decision_id: str, strategy_id: str | None, signal_ts: int | None,
    ) -> dict[str, Any]:
        return {
            "order_id": new_id("porder"), "account_id": account_id, "ts": now, "symbol": symbol, "side": side,
            "quantity": 0.0, "requested_quantity": float(requested_quantity), "status": "skipped",
            "fill_price": None, "fee": 0.0, "slippage_cost": 0.0, "notional": 0.0, "reason": reason,
            "decision_id": decision_id, "strategy_id": strategy_id, "signal_ts": signal_ts,
        }

    @staticmethod
    def _fill_row(
        fill_id: str, order_id: str, account_id: str, now: int, symbol: str, side: str,
        quantity: float, price: float, fee: float, cash_after: float,
    ) -> dict[str, Any]:
        return {
            "fill_id": fill_id, "order_id": order_id, "account_id": account_id, "ts": now, "symbol": symbol,
            "side": side, "quantity": float(quantity), "price": float(price), "fee": float(fee),
            "cash_after": float(cash_after),
        }


__all__ = [
    "PaperTrader",
    "ensure_account",
    "ingest_ticker",
    "latest_passed_validation",
    "load_positions",
    "persist_decision",
    "persist_risk_event",
]
