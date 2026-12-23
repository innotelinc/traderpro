"""Research lab: walk-forward research with fees, slippage, and the small model zoo.

Adapted ideas from TradeMaster (RL research evaluation) and Stock-Prediction-Models (a
collection of prediction models). Everything here is research-only and uses causal features
computed from closed bars up to time t; holdout returns are never used for fitting. Fees and
slippage are charged whenever the simulated position changes (one-way cost per change), and
rolling walk-forward folds refit each model on past bars only. Holdout gates are shown with
every model; only models that pass all gates can be promoted to paper strategies.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from .universe import CRYPTO_BY_SYMBOL, STOCK_SYMBOL_RE, normalize_crypto_symbol

MIN_BARS = 60
MIN_ROWS = 40
DEFAULT_FEE_BPS = 10.0
DEFAULT_SLIPPAGE_BPS = 5.0
DEFAULT_COST_BPS = DEFAULT_FEE_BPS + DEFAULT_SLIPPAGE_BPS
TRAIN_FRACTION = 0.7
WALK_FORWARD_FOLDS = 4
WALK_FORWARD_MIN_TRAIN = 24
WALK_FORWARD_MIN_TEST = 5
GATES_VERSION = "research_holdout_v1"
PROBABILITY_THRESHOLD = 0.55
FEATURE_COLS = ("ret_1", "ret_5", "ret_10", "trend_fast", "trend_slow", "vol_ratio", "rsi_pos")
LABEL_COLUMN = "next_ret"
MODEL_NAMES = ("constant_baseline", "logistic_regression", "mlp_1hidden", "boosted_stumps")
RL_NAME = "tabular_q_learning"
NOTE = (
    "Research simulation on public candles only. Causal features use closed bars up to t and "
    "the label is the next-bar return, so no look-ahead enters the holdout evaluation. One-way "
    "fees plus slippage are charged on each position change. Walk-forward folds expand the "
    "training window and test on later bars. Results are in-sample research, not a live edge."
)


def _load_bars(
    providers: Any, symbol: str, asset_class: str, timeframe: str
) -> tuple[list[dict[str, Any]], str]:
    cls = str(asset_class or "").strip().lower()
    tf = str(timeframe or "1d").strip().lower()
    if cls == "crypto":
        if tf not in {"15m", "1h", "4h", "1d"}:
            raise ValueError("timeframe must be 15m, 1h, 4h, or 1d")
        bars = providers.crypto_candles(symbol, tf)
    elif cls in {"stock", "etf"}:
        if tf == "4h":
            tf = "1d"
        if tf not in {"15m", "1h", "1d"}:
            raise ValueError("timeframe must be 15m, 1h, or 1d for stocks/ETFs")
        bars = providers.stock_candles(symbol, tf)
    else:
        raise ValueError("asset_class must be crypto, stock, or etf")
    clean = [
        b for b in (bars or [])
        if isinstance(b, dict) and b.get("ts") is not None and b.get("close") is not None
    ]
    clean.sort(key=lambda b: int(b["ts"]))
    return clean[-800:], tf


def _feature_frame(bars: list[dict[str, Any]]) -> pd.DataFrame:
    df = pd.DataFrame({
        "ts": [int(b["ts"]) for b in bars],
        "close": [float(b["close"]) for b in bars],
    })
    df = df.drop_duplicates(subset="ts", keep="last").reset_index(drop=True)
    close = df["close"]
    ret1 = close.pct_change()
    sma10 = close.rolling(10, min_periods=10).mean()
    sma20 = close.rolling(20, min_periods=20).mean()
    vol10 = ret1.rolling(10, min_periods=10).std()
    vol60 = ret1.rolling(60, min_periods=30).std()
    gain = ret1.clip(lower=0).rolling(14, min_periods=14).mean()
    loss = (-ret1.clip(upper=0)).rolling(14, min_periods=14).mean()
    rs = gain / loss.where(loss.abs() > 1e-12)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    df["ret_1"] = ret1
    df["ret_5"] = close.pct_change(5)
    df["ret_10"] = close.pct_change(10)
    df["trend_fast"] = close / sma10 - 1.0
    df["trend_slow"] = close / sma20 - 1.0
    df["vol_ratio"] = (vol10 / vol60.where(vol60.abs() > 1e-12)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    df["rsi_pos"] = rsi.fillna(50.0) / 100.0 - 0.5
    df["vol_10"] = vol10
    df["vol_60"] = vol60
    df["sma10"] = sma10
    df["next_ret"] = close.shift(-1) / close - 1.0
    return df.replace([np.inf, -np.inf], np.nan)


def research_features_from_close(close: pd.Series) -> pd.DataFrame:
    """Causal feature frame used by the paper signal template (close only)."""
    close = pd.to_numeric(close, errors="coerce").astype(float)
    ret1 = close.pct_change()
    sma10 = close.rolling(10, min_periods=10).mean()
    sma20 = close.rolling(20, min_periods=20).mean()
    vol10 = ret1.rolling(10, min_periods=10).std()
    vol60 = ret1.rolling(60, min_periods=30).std()
    gain = ret1.clip(lower=0).rolling(14, min_periods=14).mean()
    loss = (-ret1.clip(upper=0)).rolling(14, min_periods=14).mean()
    rs = gain / loss.where(loss.abs() > 1e-12)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    out = pd.DataFrame(index=close.index)
    out["ret_1"] = ret1
    out["ret_5"] = close.pct_change(5)
    out["ret_10"] = close.pct_change(10)
    out["trend_fast"] = close / sma10 - 1.0
    out["trend_slow"] = close / sma20 - 1.0
    out["vol_ratio"] = (vol10 / vol60.where(vol60.abs() > 1e-12)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    out["rsi_pos"] = rsi.fillna(50.0) / 100.0 - 0.5
    out["_vol_10"] = vol10
    out["_vol_60"] = vol60
    out["_sma10"] = sma10
    return out.replace([np.inf, -np.inf], np.nan)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    out = np.empty_like(z, dtype=float)
    pos = z >= 0
    out[pos] = 1.0 / (1.0 + np.exp(-z[pos]))
    ez = np.exp(z[~pos])
    out[~pos] = ez / (1.0 + ez)
    return out


def _max_drawdown(returns: np.ndarray) -> float:
    equity = np.cumprod(1.0 + returns)
    peak = np.maximum.accumulate(np.concatenate(([1.0], equity)))[1:]
    dd = 1.0 - equity / peak
    return float(dd.max()) if len(dd) else 0.0


def _sharpe(returns: np.ndarray) -> float:
    arr = np.asarray(returns, dtype=float)
    if len(arr) < 2:
        return 0.0
    std = float(arr.std(ddof=1))
    if std <= 1e-12:
        return 0.0
    value = float(arr.mean() / std * math.sqrt(252.0))
    return round(value, 4) if math.isfinite(value) else 0.0


def _strategy_metrics(
    proba: np.ndarray,
    next_ret: np.ndarray,
    fee_bps: float,
    slippage_bps: float,
    threshold: float = PROBABILITY_THRESHOLD,
) -> dict[str, Any]:
    pos = (np.asarray(proba) >= threshold).astype(float)
    prev = np.concatenate(([0.0], pos[:-1]))
    changes = np.abs(pos - prev)
    fee_cost = changes * (fee_bps / 10_000.0)
    slip_cost = changes * (slippage_bps / 10_000.0)
    strat = pos * np.asarray(next_ret) - fee_cost - slip_cost
    trades = int(np.sum((pos == 1.0) & (prev == 0.0)))
    return {
        "strategy_return": round(float(np.prod(1.0 + strat) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(strat), 6),
        "trades": trades,
        "long_bars": int(pos.sum()),
        "sharpe": _sharpe(strat),
        "fees_paid_pct": round(float(fee_cost.sum()), 6),
        "slippage_paid_pct": round(float(slip_cost.sum()), 6),
    }


def _fit_logistic(x: np.ndarray, y: np.ndarray, *, l2: float = 0.01, lr: float = 0.2, iters: int = 400) -> tuple[np.ndarray, float]:
    n, d = x.shape
    w = np.zeros(d)
    b = 0.0
    for _ in range(iters):
        p = _sigmoid(x @ w + b)
        err = p - y
        w -= lr * (x.T @ err / n + l2 * w)
        b -= lr * float(err.mean())
    return w, b


def _fit_mlp(
    x: np.ndarray, y: np.ndarray, *, hidden: int = 6, l2: float = 1e-3, lr: float = 0.08, iters: int = 400, seed: int = 7
) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    n, d = x.shape
    w1 = rng.normal(0.0, 1.0 / math.sqrt(d), size=(d, hidden))
    b1 = np.zeros(hidden)
    w2 = rng.normal(0.0, 1.0 / math.sqrt(hidden), size=hidden)
    b2 = 0.0
    for _ in range(iters):
        h = np.tanh(x @ w1 + b1)
        p = _sigmoid(h @ w2 + b2)
        d2 = p - y
        gw2 = h.T @ d2 / n + l2 * w2
        gb2 = float(d2.mean())
        dh = (d2[:, None] * w2[None, :]) * (1.0 - h * h)
        gw1 = x.T @ dh / n + l2 * w1
        gb1 = dh.mean(axis=0)
        w2 -= lr * gw2
        b2 -= lr * gb2
        w1 -= lr * gw1
        b1 -= lr * gb1
    return {"w1": w1, "b1": b1, "w2": w2, "b2": np.array([b2])}


def _stump_fit(x_col: np.ndarray, residual: np.ndarray) -> dict[str, float]:
    """Best one-feature regression stump for residuals (threshold + two leaf means)."""
    order = np.argsort(x_col)
    xs = x_col[order]
    rs = residual[order]
    n = len(xs)
    best: dict[str, float] | None = None
    best_sse = float("inf")
    csum = np.cumsum(rs)
    total = float(csum[-1]) if n else 0.0
    for i in range(1, n):
        if xs[i] == xs[i - 1]:
            continue
        left_sum = float(csum[i - 1])
        left_n = i
        right_sum = total - left_sum
        right_n = n - i
        sse = -(left_sum * left_sum) / left_n - (right_sum * right_sum) / right_n
        if sse < best_sse:
            best_sse = sse
            best = {
                "threshold": float((xs[i] + xs[i - 1]) / 2.0),
                "left": left_sum / left_n,
                "right": right_sum / right_n,
            }
    if best is None:
        mean = total / n if n else 0.0
        return {"threshold": float("inf"), "left": mean, "right": mean}
    return best


def _fit_boosted_stumps(
    x: np.ndarray, y: np.ndarray, *, rounds: int = 24, lr: float = 0.2, seed: int = 7
) -> list[dict[str, Any]]:
    n, d = x.shape
    pos_rate = float(np.clip(y.mean(), 1e-4, 1.0 - 1e-4))
    raw = np.full(n, math.log(pos_rate / (1.0 - pos_rate)))
    stumps: list[dict[str, Any]] = []
    feats = list(range(d))
    for _ in range(rounds):
        residual = y - _sigmoid(raw)
        best_stump: dict[str, Any] | None = None
        best_gain = float("inf")
        for j in feats:
            stump = _stump_fit(x[:, j], residual)
            pred = np.where(x[:, j] <= stump["threshold"], stump["left"], stump["right"])
            gain = float(np.sum((residual - pred) ** 2))
            if gain < best_gain:
                best_gain = gain
                best_stump = {"feature": int(j), **stump}
        if best_stump is None:
            break
        pred = np.where(
            x[:, best_stump["feature"]] <= best_stump["threshold"], best_stump["left"], best_stump["right"]
        )
        raw = raw + lr * pred
        stumps.append(best_stump)
    return stumps


def _fit_model(name: str, x_train_raw: np.ndarray, y_train: np.ndarray) -> dict[str, Any]:
    """Fit one model on raw features; returns a JSON-safe artifact with scaler."""
    mean = x_train_raw.mean(axis=0)
    std = x_train_raw.std(axis=0)
    std = np.where(std > 1e-9, std, 1.0)
    xs = (x_train_raw - mean) / std
    artifact: dict[str, Any] = {"kind": name, "mean": mean.tolist(), "std": std.tolist()}
    if name == "constant_baseline":
        artifact["rate"] = float(np.clip(y_train.mean(), 1e-4, 1.0 - 1e-4))
    elif name == "logistic_regression":
        w, b = _fit_logistic(xs, y_train)
        artifact["weights"] = w.tolist()
        artifact["intercept"] = float(b)
    elif name == "mlp_1hidden":
        mlp = _fit_mlp(xs, y_train)
        artifact["w1"] = mlp["w1"].tolist()
        artifact["b1"] = mlp["b1"].tolist()
        artifact["w2"] = mlp["w2"].tolist()
        artifact["b2"] = float(mlp["b2"][0])
    elif name == "boosted_stumps":
        stumps = _fit_boosted_stumps(xs, y_train)
        artifact["stumps"] = stumps
        artifact["base_rate"] = float(np.clip(y_train.mean(), 1e-4, 1.0 - 1e-4))
        artifact["lr"] = 0.2
    else:
        raise ValueError(f"unknown model: {name}")
    return artifact


def predict_from_artifact(artifact: dict[str, Any], x_raw: np.ndarray) -> np.ndarray:
    """Predict probabilities from a fitted artifact (shared with the paper signal template)."""
    x = np.asarray(x_raw, dtype=float)
    if x.ndim == 1:
        x = x.reshape(1, -1)
    mean = np.asarray(artifact.get("mean") or [], dtype=float)
    std = np.asarray(artifact.get("std") or [], dtype=float)
    if mean.size == x.shape[1]:
        x = (x - mean) / np.where(std > 1e-9, std, 1.0)
    kind = str(artifact.get("kind") or "")
    if kind == "constant_baseline":
        return np.full(len(x), float(artifact.get("rate") or 0.5))
    if kind == "logistic_regression":
        w = np.asarray(artifact.get("weights") or [], dtype=float)
        b = float(artifact.get("intercept") or 0.0)
        return _sigmoid(x @ w + b)
    if kind == "mlp_1hidden":
        w1 = np.asarray(artifact.get("w1") or [], dtype=float)
        b1 = np.asarray(artifact.get("b1") or [], dtype=float)
        w2 = np.asarray(artifact.get("w2") or [], dtype=float)
        b2 = float(artifact.get("b2") or 0.0)
        return _sigmoid(np.tanh(x @ w1 + b1) @ w2 + b2)
    if kind == "boosted_stumps":
        base_rate = float(np.clip(float(artifact.get("base_rate") or 0.5), 1e-4, 1.0 - 1e-4))
        raw = np.full(len(x), math.log(base_rate / (1.0 - base_rate)))
        lr = float(artifact.get("lr") or 0.2)
        for stump in artifact.get("stumps") or []:
            col = x[:, int(stump["feature"])]
            raw = raw + lr * np.where(
                col <= float(stump["threshold"]), float(stump["left"]), float(stump["right"])
            )
        return _sigmoid(raw)
    raise ValueError(f"unknown model artifact kind: {kind!r}")


def _init_rl() -> tuple[np.ndarray, float, float, int]:
    n_states = 8 * 2
    q = np.zeros((n_states, 2))
    return q, 0.15, 0.9, 60


def _train_rl(q: np.ndarray, alpha: float, gamma: float, base_state: np.ndarray, next_ret: np.ndarray,
              train_end: int, cost: float, epochs: int) -> None:
    rng = np.random.default_rng(7)
    for epoch in range(epochs):
        epsilon = max(0.02, 0.25 * (1.0 - epoch / epochs))
        pos = 0
        for i in range(max(0, train_end)):
            s = int(base_state[i]) * 2 + pos
            if rng.random() < epsilon:
                action = int(rng.integers(0, 2))
            else:
                action = int(np.argmax(q[s]))
            reward = action * float(next_ret[i]) - cost * abs(action - pos)
            next_state = int(base_state[i + 1]) * 2 + action
            target = reward + gamma * float(np.max(q[next_state]))
            q[s, action] += alpha * (target - q[s, action])
            pos = action


def _eval_rl(q: np.ndarray, base_state: np.ndarray, next_ret: np.ndarray, start: int, end: int, cost: float) -> dict[str, Any]:
    pos = 0
    rewards: list[float] = []
    actions: list[int] = []
    for i in range(start, end):
        s = int(base_state[i]) * 2 + pos
        action = int(np.argmax(q[s]))
        rewards.append(action * float(next_ret[i]) - cost * abs(action - pos))
        actions.append(action)
        pos = action
    strat = np.asarray(rewards, dtype=float)
    benchmark = np.asarray(next_ret[start:end], dtype=float)
    trades = int(sum(1 for i, a in enumerate(actions) if a == 1 and (actions[i - 1] if i > 0 else 0) == 0))
    long_actions = [i for i, a in enumerate(actions) if a == 1]
    hits = [1 for i in long_actions if benchmark[i] - cost > 0]
    return {
        "strategy_return": round(float(np.prod(1.0 + strat) - 1.0), 6),
        "buy_hold_return": round(float(np.prod(1.0 + benchmark) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(strat), 6),
        "trades": trades,
        "long_bars": len(long_actions),
        "hit_rate": round(len(hits) / len(long_actions), 4) if long_actions else None,
        "final_position": "long" if pos == 1 else "flat",
        "sharpe": _sharpe(strat),
    }


def _run_rl(
    base_state: np.ndarray, next_ret: np.ndarray, split: int, cost: float, *, seed: int = 7
) -> dict[str, Any]:
    """Tabular Q-learning: state = (trend, momentum, calm, current position), actions flat/long."""
    n = len(next_ret)
    n_states = 8 * 2
    q, alpha, gamma, epochs = _init_rl()
    train_end = split - 1  # keep next-bar label and next state inside the training window
    _train_rl(q, alpha, gamma, base_state, next_ret, train_end, cost, epochs)
    holdout = _eval_rl(q, base_state, next_ret, split, n, cost)
    state_rows = []
    labels = ("trend_down", "trend_up")
    for base in range(8):
        trend = (base >> 2) & 1
        mom = (base >> 1) & 1
        calm = base & 1
        for p in (0, 1):
            idx = base * 2 + p
            state_rows.append({
                "state": f"{labels[trend]}|{'mom_up' if mom else 'mom_down'}|{'calm' if calm else 'volatile'}|{'long' if p else 'flat'}",
                "q_flat": round(float(q[idx, 0]), 6), "q_long": round(float(q[idx, 1]), 6),
                "action": "long" if q[idx, 1] > q[idx, 0] else "flat",
            })
    return {
        "agent": "tabular_q_learning",
        "states": n_states,
        "actions": ["flat", "long"],
        "epochs": epochs,
        "alpha": alpha, "gamma": gamma, "cost_bps": round(cost * 10_000.0, 4),
        "holdout_bars": int(n - split),
        **holdout,
        "q_table": state_rows,
    }


def _walk_forward_folds(n_rows: int, *, max_folds: int = WALK_FORWARD_FOLDS) -> list[tuple[int, int, int]]:
    """Expanding-window folds: (train_end, test_start, test_end). Train end == test start."""
    if n_rows < WALK_FORWARD_MIN_TRAIN + WALK_FORWARD_MIN_TEST:
        return []
    initial_train = max(WALK_FORWARD_MIN_TRAIN, int(n_rows * 0.4))
    remaining = n_rows - initial_train
    if remaining < WALK_FORWARD_MIN_TEST:
        return []
    folds = min(max_folds, remaining // WALK_FORWARD_MIN_TEST)
    if folds < 1:
        return []
    size = remaining // folds
    out: list[tuple[int, int, int]] = []
    start = initial_train
    for i in range(folds):
        end = start + size if i < folds - 1 else n_rows
        if end - start >= WALK_FORWARD_MIN_TEST:
            out.append((start, start, end))
        start = end
    return out


def _walk_forward_model(
    name: str,
    x_all: np.ndarray,
    next_ret: np.ndarray,
    y_all: np.ndarray,
    folds: list[tuple[int, int, int]],
    *,
    fee_bps: float,
    slippage_bps: float,
) -> dict[str, Any]:
    if not folds:
        return {"folds": [], "n_folds": 0, "strategy_return": 0.0, "buy_hold_return": 0.0,
                "max_drawdown": 0.0, "trades": 0, "accuracy": None, "sharpe": 0.0}
    fold_rows: list[dict[str, Any]] = []
    all_strat_returns: list[np.ndarray] = []
    all_bench: list[np.ndarray] = []
    total_correct = 0
    total_count = 0
    trades = 0
    for train_end, test_start, test_end in folds:
        # Purge the last training row: its next-bar label uses the first test close.
        fit_end = max(1, int(train_end) - 1)
        artifact = _fit_model(name, x_all[:fit_end], y_all[:fit_end])
        proba = predict_from_artifact(artifact, x_all[test_start:test_end])
        metrics = _strategy_metrics(proba, next_ret[test_start:test_end], fee_bps, slippage_bps)
        fold_rows.append({
            "fold": len(fold_rows) + 1,
            "train_rows": int(fit_end),
            "test_rows": int(test_end - test_start),
            "strategy_return": metrics["strategy_return"],
            "buy_hold_return": round(float(np.prod(1.0 + next_ret[test_start:test_end]) - 1.0), 6),
            "max_drawdown": metrics["max_drawdown"],
            "trades": metrics["trades"],
        })
        total_correct += int(np.sum((proba >= 0.5) == (next_ret[test_start:test_end] > 0)))
        total_count += int(test_end - test_start)
        trades += int(metrics["trades"])
        pos = (proba >= PROBABILITY_THRESHOLD).astype(float)
        prev = np.concatenate(([0.0], pos[:-1]))
        changes = np.abs(pos - prev)
        strat = pos * next_ret[test_start:test_end] - changes * ((fee_bps + slippage_bps) / 10_000.0)
        all_strat_returns.append(strat)
        all_bench.append(next_ret[test_start:test_end])
    stitched = np.concatenate(all_strat_returns) if all_strat_returns else np.array([])
    bench = np.concatenate(all_bench) if all_bench else np.array([])
    return {
        "folds": fold_rows,
        "n_folds": len(fold_rows),
        "strategy_return": round(float(np.prod(1.0 + stitched) - 1.0), 6),
        "buy_hold_return": round(float(np.prod(1.0 + bench) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(stitched), 6),
        "trades": int(trades),
        "accuracy": round(total_correct / total_count, 4) if total_count else None,
        "sharpe": _sharpe(stitched),
        "fee_bps": fee_bps,
        "slippage_bps": slippage_bps,
        "rule": "Expanding training window; each fold tests only on later bars; one-way fees+slippage on position changes.",
    }


def _walk_forward_rl(
    base_state: np.ndarray,
    next_ret: np.ndarray,
    folds: list[tuple[int, int, int]],
    cost: float,
) -> dict[str, Any]:
    if not folds:
        return {"folds": [], "n_folds": 0, "strategy_return": 0.0, "buy_hold_return": 0.0,
                "max_drawdown": 0.0, "trades": 0, "sharpe": 0.0}
    fold_rows: list[dict[str, Any]] = []
    stitched: list[np.ndarray] = []
    bench_parts: list[np.ndarray] = []
    trades = 0
    for train_end, test_start, test_end in folds:
        q, alpha, gamma, epochs = _init_rl()
        sub_base = base_state[:test_end]
        sub_ret = next_ret[:test_end]
        _train_rl(q, alpha, gamma, sub_base, sub_ret, train_end - 1, cost, epochs)
        result = _eval_rl(q, sub_base, sub_ret, test_start, test_end, cost)
        fold_rows.append({
            "fold": len(fold_rows) + 1,
            "train_rows": int(train_end),
            "test_rows": int(test_end - test_start),
            "strategy_return": result["strategy_return"],
            "buy_hold_return": result["buy_hold_return"],
            "max_drawdown": result["max_drawdown"],
            "trades": result["trades"],
        })
        trades += int(result["trades"])
        pos = 0
        rewards: list[float] = []
        for i in range(test_start, test_end):
            s = int(sub_base[i]) * 2 + pos
            action = int(np.argmax(q[s]))
            rewards.append(action * float(sub_ret[i]) - cost * abs(action - pos))
            pos = action
        stitched.append(np.asarray(rewards, dtype=float))
        bench_parts.append(sub_ret[test_start:test_end])
    all_returns = np.concatenate(stitched) if stitched else np.array([])
    bench = np.concatenate(bench_parts) if bench_parts else np.array([])
    return {
        "folds": fold_rows,
        "n_folds": len(fold_rows),
        "strategy_return": round(float(np.prod(1.0 + all_returns) - 1.0), 6),
        "buy_hold_return": round(float(np.prod(1.0 + bench) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(all_returns), 6),
        "trades": int(trades),
        "sharpe": _sharpe(all_returns),
        "rule": "Expanding training window; each fold refits Q-learning on past bars only; one-way fees+slippage on position changes.",
    }


def _gates(name: str, metrics: dict[str, Any], wf: dict[str, Any]) -> list[dict[str, Any]]:
    gates = [
        {
            "key": "learned_model",
            "label": "Learned model (not constant baseline)",
            "passed": name != "constant_baseline",
            "value": name,
            "threshold": "not constant_baseline",
        },
        {
            "key": "holdout_positive",
            "label": "Holdout return positive after fees and slippage",
            "passed": float(metrics.get("strategy_return") or 0.0) > 0.0,
            "value": float(metrics.get("strategy_return") or 0.0),
            "threshold": "> 0",
        },
        {
            "key": "holdout_trades",
            "label": "Holdout has at least one trade",
            "passed": int(metrics.get("trades") or 0) >= 1,
            "value": int(metrics.get("trades") or 0),
            "threshold": ">= 1",
        },
        {
            "key": "holdout_drawdown",
            "label": "Holdout max drawdown at or below 25%",
            "passed": float(metrics.get("max_drawdown") or 0.0) <= 0.25 + 1e-9,
            "value": float(metrics.get("max_drawdown") or 0.0),
            "threshold": "<= 0.25",
        },
        {
            "key": "walk_forward_positive",
            "label": "Walk-forward return positive after fees and slippage",
            "passed": int(wf.get("n_folds") or 0) >= 1 and float(wf.get("strategy_return") or 0.0) > 0.0,
            "value": float(wf.get("strategy_return") or 0.0),
            "threshold": "> 0 across >= 1 fold",
        },
        {
            "key": "walk_forward_trades",
            "label": "Walk-forward has at least one trade",
            "passed": int(wf.get("trades") or 0) >= 1,
            "value": int(wf.get("trades") or 0),
            "threshold": ">= 1",
        },
    ]
    return gates


def run_research_lab(
    providers: Any,
    symbol: str,
    asset_class: str = "crypto",
    timeframe: str = "1d",
    *,
    cost_bps: float | None = None,
    fee_bps: float | None = None,
    slippage_bps: float | None = None,
    threshold: float = PROBABILITY_THRESHOLD,
) -> dict[str, Any]:
    sym = str(symbol or "").strip()
    if not sym:
        raise ValueError("symbol is required")
    cls = str(asset_class or "").strip().lower()
    if cls == "crypto":
        sym = normalize_crypto_symbol(sym.upper())
        if sym not in CRYPTO_BY_SYMBOL:
            raise ValueError(f"unsupported crypto symbol: {symbol}")
    elif cls in {"stock", "etf"}:
        sym = sym.upper()
        if not STOCK_SYMBOL_RE.fullmatch(sym):
            raise ValueError(f"invalid US ticker: {symbol!r}")
    else:
        raise ValueError("asset_class must be crypto, stock, or etf")
    if cost_bps is not None:
        fee_value = float(cost_bps)
        slip_value = 0.0
    else:
        fee_value = float(DEFAULT_FEE_BPS if fee_bps is None else fee_bps)
        slip_value = float(DEFAULT_SLIPPAGE_BPS if slippage_bps is None else slippage_bps)
    for label, value in (("fee_bps", fee_value), ("slippage_bps", slip_value)):
        if not math.isfinite(value) or value < 0 or value > 500:
            raise ValueError(f"{label} must be between 0 and 500")
    cost = fee_value + slip_value
    prob_threshold = float(threshold)
    if not math.isfinite(prob_threshold) or prob_threshold <= 0.3 or prob_threshold >= 0.9:
        raise ValueError("threshold must be between 0.3 and 0.9")

    bars, tf = _load_bars(providers, sym, cls, timeframe)
    if len(bars) < MIN_BARS:
        raise ValueError(f"not enough bars for the research lab (need at least {MIN_BARS}, got {len(bars)})")
    frame = _feature_frame(bars)
    data = frame.dropna(subset=list(FEATURE_COLS) + [LABEL_COLUMN, "sma10", "vol_10", "vol_60"]).reset_index(drop=True)
    if len(data) < MIN_ROWS:
        raise ValueError(f"not enough cleaned rows for the research lab (need at least {MIN_ROWS}, got {len(data)})")
    split = int(len(data) * TRAIN_FRACTION)
    if split < 20 or len(data) - split < 10:
        raise ValueError("not enough history for a 70/30 train/holdout split")
    x_all = data.loc[:, list(FEATURE_COLS)].to_numpy(dtype=float)
    next_ret = data[LABEL_COLUMN].to_numpy(dtype=float)
    y_all = (next_ret > 0).astype(float)
    # Purge the last training row: its next-bar label uses the first holdout close.
    train_fit_end = max(1, split - 1)
    x_train_raw, x_test_raw = x_all[:train_fit_end], x_all[split:]
    y_train = y_all[:train_fit_end]
    y_test = y_all[split:]
    test_ret = next_ret[split:]
    buy_hold = float(np.prod(1.0 + test_ret) - 1.0)

    folds = _walk_forward_folds(len(data))
    models: list[dict[str, Any]] = []
    descriptions = {
        "constant_baseline": "Train positive-rate probability; no features.",
        "logistic_regression": "L2 logistic regression, causal features, next-bar direction.",
        "mlp_1hidden": "Small 1-hidden-layer tanh MLP (numpy), same features.",
        "boosted_stumps": "Gradient-boosted decision stumps on residual logistic loss.",
    }
    for name in MODEL_NAMES:
        artifact = _fit_model(name, x_train_raw, y_train)
        proba = predict_from_artifact(artifact, x_test_raw)
        metrics = _strategy_metrics(proba, test_ret, fee_value, slip_value, prob_threshold)
        wf = _walk_forward_model(name, x_all, next_ret, y_all, folds, fee_bps=fee_value, slippage_bps=slip_value)
        gates = _gates(name, metrics, wf)
        models.append({
            "name": name,
            "description": descriptions[name],
            "accuracy": round(float(np.mean((proba >= 0.5) == (y_test == 1.0))), 4),
            **metrics,
            "buy_hold_return": round(buy_hold, 6),
            "walk_forward": wf,
            "gates": gates,
            "eligible_for_promotion": all(g["passed"] for g in gates),
            "artifact": artifact,
        })

    base_state = (
        (data["close"].to_numpy(dtype=float) > data["sma10"].to_numpy(dtype=float)).astype(int) * 4
        + (data["ret_5"].to_numpy(dtype=float) > 0).astype(int) * 2
        + (data["vol_10"].to_numpy(dtype=float) <= data["vol_60"].to_numpy(dtype=float)).astype(int)
    )
    rl = _run_rl(base_state, next_ret, split, cost)
    rl_wf = _walk_forward_rl(base_state, next_ret, folds, cost)
    rl_gates = _gates(RL_NAME, rl, rl_wf)
    rl.update({
        "name": RL_NAME,
        "description": "Tabular Q-learning over trend, momentum, volatility, and position state.",
        "buy_hold_return": rl.get("buy_hold_return", round(buy_hold, 6)),
        "fee_bps": fee_value,
        "slippage_bps": slip_value,
        "walk_forward": rl_wf,
        "gates": rl_gates,
        "eligible_for_promotion": all(g["passed"] for g in rl_gates),
    })
    data_start_ts = int(data["ts"].iloc[0]) if len(data) else None
    data_end_ts = int(data["ts"].iloc[-1]) if len(data) else None
    holdout_start_ts = int(data["ts"].iloc[split]) if split < len(data) else None
    promotable = [
        {"name": m["name"], "eligible": bool(m["eligible_for_promotion"]),
         "gates_passed": sum(1 for g in m["gates"] if g["passed"]), "gates_total": len(m["gates"])}
        for m in [*models, rl]
    ]
    return {
        "symbol": sym, "asset_class": cls, "timeframe": tf,
        "bars": len(bars), "rows_used": int(len(data)), "train_rows": int(split), "test_rows": int(len(data) - split),
        "data_start_ts": data_start_ts, "data_end_ts": data_end_ts,         "holdout_start_ts": holdout_start_ts,
        "train_fraction": TRAIN_FRACTION,
        "purged_train_rows": int(split - train_fit_end),
        "cost_bps": round(cost, 4), "fee_bps": fee_value, "slippage_bps": slip_value,
        "probability_threshold": prob_threshold,
        "walk_forward": {
            "enabled": True, "folds_configured": WALK_FORWARD_FOLDS,
            "n_folds": len(folds), "min_train_rows": WALK_FORWARD_MIN_TRAIN,
            "min_test_rows": WALK_FORWARD_MIN_TEST,
            "fee_bps": fee_value, "slippage_bps": slip_value,
            "rule": "Expanding training window; each fold tests only on later bars; fees and slippage are charged on each position change.",
        },
        "gates_version": GATES_VERSION,
        "features": list(FEATURE_COLS),
        "models": models, "rl": rl, "promotable": promotable,
        "note": NOTE,
        "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


__all__ = [
    "DEFAULT_COST_BPS",
    "DEFAULT_FEE_BPS",
    "DEFAULT_SLIPPAGE_BPS",
    "FEATURE_COLS",
    "GATES_VERSION",
    "MODEL_NAMES",
    "NOTE",
    "PROBABILITY_THRESHOLD",
    "RL_NAME",
    "predict_from_artifact",
    "research_features_from_close",
    "run_research_lab",
]
