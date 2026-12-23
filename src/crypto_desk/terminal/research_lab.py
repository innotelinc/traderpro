"""Research lab: tabular Q-learning agent and small prediction model zoo on public candles.

Adapted ideas from TradeMaster (RL research evaluation) and Stock-Prediction-Models (a
collection of prediction models). Everything here is research-only and uses causal features
computed from closed bars up to time t; holdout returns are never used for fitting. Costs
are charged whenever the simulated position changes (one-way cost_bps per change).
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
DEFAULT_COST_BPS = 10.0
TRAIN_FRACTION = 0.7
FEATURE_COLS = ("ret_1", "ret_5", "ret_10", "trend_fast", "trend_slow", "vol_ratio", "rsi_pos")
LABEL_COLUMN = "next_ret"
NOTE = (
    "Research simulation on public candles only. Causal features use closed bars up to t and "
    "the label is the next-bar return, so no look-ahead enters the holdout evaluation. One-way "
    "cost is charged on each position change. Results are in-sample research, not a live edge."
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


def _strategy_metrics(
    proba: np.ndarray, next_ret: np.ndarray, cost_bps: float, threshold: float = 0.55
) -> dict[str, Any]:
    pos = (np.asarray(proba) >= threshold).astype(float)
    prev = np.concatenate(([0.0], pos[:-1]))
    cost = (np.abs(pos - prev) * (cost_bps / 10_000.0))
    strat = pos * np.asarray(next_ret) - cost
    trades = int(np.sum((pos == 1.0) & (prev == 0.0)))
    return {
        "strategy_return": round(float(np.prod(1.0 + strat) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(strat), 6),
        "trades": trades,
        "long_bars": int(pos.sum()),
    }


def _standardize(x_train: np.ndarray, x_test: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    mean = x_train.mean(axis=0)
    std = x_train.std(axis=0)
    std = np.where(std > 1e-9, std, 1.0)
    return (x_train - mean) / std, (x_test - mean) / std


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


def _predict_mlp(m: dict[str, np.ndarray], x: np.ndarray) -> np.ndarray:
    return _sigmoid(np.tanh(x @ m["w1"] + m["b1"]) @ m["w2"] + float(m["b2"][0]))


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


def _predict_boosted_stumps(x: np.ndarray, y_train: np.ndarray, stumps: list[dict[str, Any]], lr: float = 0.2) -> np.ndarray:
    pos_rate = float(np.clip(y_train.mean(), 1e-4, 1.0 - 1e-4))
    raw = np.full(len(x), math.log(pos_rate / (1.0 - pos_rate)))
    for stump in stumps:
        col = x[:, int(stump["feature"])]
        raw = raw + lr * np.where(col <= float(stump["threshold"]), float(stump["left"]), float(stump["right"]))
    return _sigmoid(raw)


def _run_rl(
    base_state: np.ndarray, next_ret: np.ndarray, split: int, cost_bps: float, *, seed: int = 7
) -> dict[str, Any]:
    """Tabular Q-learning: state = (trend, momentum, calm, current position), actions flat/long."""
    n = len(next_ret)
    n_states = 8 * 2
    q = np.zeros((n_states, 2))
    alpha, gamma = 0.15, 0.9
    rng = np.random.default_rng(seed)
    cost = cost_bps / 10_000.0
    epochs = 60
    train_end = split - 1  # keep next-bar label and next state inside the training window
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
    pos = 0
    rewards: list[float] = []
    actions: list[int] = []
    for i in range(split, n):
        s = int(base_state[i]) * 2 + pos
        action = int(np.argmax(q[s]))
        rewards.append(action * float(next_ret[i]) - cost * abs(action - pos))
        actions.append(action)
        pos = action
    strat = np.asarray(rewards, dtype=float)
    benchmark = np.asarray(next_ret[split:], dtype=float)
    trades = int(sum(1 for i, a in enumerate(actions) if a == 1 and (actions[i - 1] if i > 0 else 0) == 0))
    long_actions = [i for i, a in enumerate(actions) if a == 1]
    hits = [1 for i in long_actions if benchmark[i] - cost > 0]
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
                "action": "long" if q[idx, 1] >= q[idx, 0] else "flat",
            })
    return {
        "agent": "tabular_q_learning",
        "states": n_states,
        "actions": ["flat", "long"],
        "epochs": epochs,
        "alpha": alpha, "gamma": gamma, "cost_bps": cost_bps,
        "holdout_bars": int(n - split),
        "strategy_return": round(float(np.prod(1.0 + strat) - 1.0), 6),
        "buy_hold_return": round(float(np.prod(1.0 + benchmark) - 1.0), 6),
        "max_drawdown": round(_max_drawdown(strat), 6),
        "trades": trades,
        "long_bars": len(long_actions),
        "hit_rate": round(len(hits) / len(long_actions), 4) if long_actions else None,
        "final_position": "long" if pos == 1 else "flat",
        "q_table": state_rows,
    }


def run_research_lab(
    providers: Any,
    symbol: str,
    asset_class: str = "crypto",
    timeframe: str = "1d",
    *,
    cost_bps: float = DEFAULT_COST_BPS,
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
    cost = float(cost_bps)
    if not math.isfinite(cost) or cost < 0 or cost > 500:
        raise ValueError("cost_bps must be between 0 and 500")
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
    x_train_raw, x_test_raw = x_all[:split], x_all[split:]
    y_train = (next_ret[:split] > 0).astype(float)
    y_test = (next_ret[split:] > 0).astype(float)
    x_train, x_test = _standardize(x_train_raw, x_test_raw)
    test_ret = next_ret[split:]
    buy_hold = float(np.prod(1.0 + test_ret) - 1.0)

    models: list[dict[str, Any]] = []

    const_rate = float(np.clip(y_train.mean(), 1e-4, 1.0 - 1e-4))
    const_proba = np.full(len(y_test), const_rate)
    models.append({
        "name": "constant_baseline", "description": "Train positive-rate probability; no features.",
        "accuracy": round(float(np.mean((const_proba >= 0.5) == (y_test == 1.0))), 4),
        **_strategy_metrics(const_proba, test_ret, cost),
    })

    w_log, b_log = _fit_logistic(x_train, y_train)
    log_proba = _sigmoid(x_test @ w_log + b_log)
    models.append({
        "name": "logistic_regression", "description": "L2 logistic regression, causal features, next-bar direction.",
        "accuracy": round(float(np.mean((log_proba >= 0.5) == (y_test == 1.0))), 4),
        **_strategy_metrics(log_proba, test_ret, cost),
    })

    mlp = _fit_mlp(x_train, y_train)
    mlp_proba = _predict_mlp(mlp, x_test)
    models.append({
        "name": "mlp_1hidden", "description": "Small 1-hidden-layer tanh MLP (numpy), same features.",
        "accuracy": round(float(np.mean((mlp_proba >= 0.5) == (y_test == 1.0))), 4),
        **_strategy_metrics(mlp_proba, test_ret, cost),
    })

    stumps = _fit_boosted_stumps(x_train, y_train)
    boost_proba = _predict_boosted_stumps(x_test, y_train, stumps)
    models.append({
        "name": "boosted_stumps", "description": "Gradient-boosted decision stumps on residual logistic loss.",
        "accuracy": round(float(np.mean((boost_proba >= 0.5) == (y_test == 1.0))), 4),
        **_strategy_metrics(boost_proba, test_ret, cost),
    })
    for row in models:
        row["buy_hold_return"] = round(buy_hold, 6)

    base_state = (
        (data["close"].to_numpy(dtype=float) > data["sma10"].to_numpy(dtype=float)).astype(int) * 4
        + (data["ret_5"].to_numpy(dtype=float) > 0).astype(int) * 2
        + (data["vol_10"].to_numpy(dtype=float) <= data["vol_60"].to_numpy(dtype=float)).astype(int)
    )
    rl = _run_rl(base_state, next_ret, split, cost)
    return {
        "symbol": sym, "asset_class": cls, "timeframe": tf,
        "bars": len(bars), "rows_used": int(len(data)), "train_rows": int(split), "test_rows": int(len(data) - split),
        "train_fraction": TRAIN_FRACTION, "cost_bps": cost, "features": list(FEATURE_COLS),
        "models": models, "rl": rl, "note": NOTE,
        "as_of": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


__all__ = ["DEFAULT_COST_BPS", "NOTE", "run_research_lab"]
