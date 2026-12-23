"""Long-only spot strategy templates and their causal signal generators."""

from __future__ import annotations

import math
from collections import OrderedDict
from typing import Any

import numpy as np
import pandas as pd

from .specs import StrategySpec


# Grid used by the automated generator. Fixed parameters are kept in every spec so the
# full definition is explicit and reproducible.
TEMPLATE_GRIDS: dict[str, OrderedDict[str, list[Any]]] = {
    "ma_cross": OrderedDict(
        {
            "fast": [10, 20, 30],
            "slow": [50, 100],
            "vol_cap": [None, 0.9],
        }
    ),
    "donchian_breakout": OrderedDict(
        {
            "entry_window": [24, 48, 72],
            "exit_window": [12, 24],
            "trend_window": [100, 200],
        }
    ),
    "rsi_mean_reversion": OrderedDict(
        {
            "rsi_period": [7, 14],
            "entry_rsi": [25, 35],
            "trend_window": [100, 200],
        }
    ),
    "volume_breakout": OrderedDict(
        {
            "volume_window": [24, 72],
            "z_threshold": [2.0, 3.0],
            "hold_bars": [24, 72],
        }
    ),
    "funding_contrarian": OrderedDict(
        {
            "funding_window": [72, 168],
            "z_threshold": [1.0, 2.0],
            "hold_bars": [24, 72],
        }
    ),
    "sentiment_momentum": OrderedDict(
        {
            "sentiment_threshold": [0.1, 0.25],
            "trend_window": [100, 200],
        }
    ),
}

TEMPLATE_FIXED: dict[str, dict[str, Any]] = {
    "ma_cross": {},
    "donchian_breakout": {"atr_stop": 3.0},
    "rsi_mean_reversion": {"exit_rsi": 60.0},
    "volume_breakout": {"momentum_window": 4, "trend_window": 200},
    "funding_contrarian": {},
    "sentiment_momentum": {},
}


def describe_template(spec: StrategySpec) -> str:
    p = spec.params
    if spec.template == "ma_cross":
        text = f"Long while SMA({p['fast']}) > SMA({p['slow']})."
        if p.get("vol_cap") is not None:
            text += f" Only hold when trailing 30-day annualized volatility <= {p['vol_cap']:.0%}."
        return text
    if spec.template == "donchian_breakout":
        return (
            f"Buy a close above the prior {p['entry_window']}-bar high while above "
            f"SMA({p['trend_window']}). Exit on a close below the prior {p['exit_window']}-bar low "
            f"or a trailing {p['atr_stop']} x ATR(14) stop."
        )
    if spec.template == "rsi_mean_reversion":
        return (
            f"Buy when RSI({p['rsi_period']}) < {p['entry_rsi']} and close > SMA({p['trend_window']}). "
            f"Exit when RSI > {p['exit_rsi']} or close falls below SMA({p['trend_window']})."
        )
    if spec.template == "volume_breakout":
        return (
            f"Buy when volume z-score over a {p['volume_window']}-bar prior baseline > {p['z_threshold']}, "
            f"{p['momentum_window']}-bar return > 0, and close > SMA({p['trend_window']}). "
            f"Exit after {p['hold_bars']} bars or below SMA({p['trend_window']})."
        )
    if spec.template == "funding_contrarian":
        return (
            f"Buy when the funding z-score against a prior {p['funding_window']}-bar baseline is below "
            f"-{p['z_threshold']} (crowded shorts). Exit when funding z turns positive or after {p['hold_bars']} bars."
        )
    if spec.template == "sentiment_momentum":
        return (
            f"Buy when hourly news sentiment > {p['sentiment_threshold']} and close > SMA({p['trend_window']}). "
            f"Exit when sentiment turns negative or close falls below SMA({p['trend_window']})."
        )
    if spec.template == "research_lab":
        wf = p.get("walk_forward") or {}
        return (
            f"Promoted Research Lab model {p.get('model')} on {p.get('symbol')} ({p.get('timeframe')}). "
            f"Causal features with a {float(p.get('threshold', 0.55)):.2f} probability threshold; "
            f"fees {float(p.get('fee_bps', 10.0)):g} bps and slippage {float(p.get('slippage_bps', 5.0)):g} bps. "
            f"Holdout return {float((p.get('holdout') or {}).get('strategy_return', 0.0)):.2%}, "
            f"walk-forward return {float(wf.get('strategy_return', 0.0)):.2%}."
        )
    if spec.template == "ml_logistic":
        hurdle = float(p.get("cost_hurdle_bps", 50.0))
        hold = int(p.get("hold_bars", p["horizon"]))
        return (
            f"Cost-aware L2 logistic regression on causal features predicts whether the next "
            f"{p['horizon']}-bar return exceeds a {hurdle:g} bps round-trip cost hurdle; long when "
            f"predicted probability >= {p['prob_threshold']}, then hold {hold} bars to match the label "
            f"horizon. Training screen uses walk-forward refits every {p.get('refit_every_bars', 48)} "
            "bars; holdout and paper use one model fitted on the training window only."
        )
    raise ValueError(f"Unknown strategy template: {spec.template!r}")


def _col(df: pd.DataFrame, name: str) -> np.ndarray:
    if name not in df.columns:
        raise ValueError(f"Missing feature column {name!r}; build features before generating signals")
    return pd.to_numeric(df[name], errors="coerce").to_numpy(dtype=float)


def _ok(*values: float) -> bool:
    return all(math.isfinite(v) for v in values)


def generate_signals(df: pd.DataFrame, spec: StrategySpec) -> pd.Series:
    """Return a 0/1 long target for each bar, decided at that bar's close.

    The backtester executes the target at the NEXT bar's open. The state machine never
    reads rows after bar i, and entries/exits use only causal feature columns.
    """
    n = len(df)
    target = np.zeros(n, dtype=float)
    if n == 0:
        return pd.Series(target, index=df.index, name="target", dtype=float)
    p = spec.params
    t = spec.template
    if t == "ml_logistic":
        raise ValueError(
            "ML templates need a model fitted on a training window; use "
            "crypto_desk.strategies.ml.train_signals or holdout_signals instead"
        )
    close = _col(df, "close")
    pos = 0
    held = 0
    peak = float("nan")

    if t == "ma_cross":
        fast = _col(df, f"sma_{int(p['fast'])}")
        slow = _col(df, f"sma_{int(p['slow'])}")
        rv = _col(df, "rv_720")
        cap = p.get("vol_cap")
        for i in range(n):
            if not _ok(fast[i], slow[i]):
                pos = 0
            else:
                regime = fast[i] > slow[i]
                if cap is not None:
                    regime = regime and _ok(rv[i]) and rv[i] <= float(cap)
                pos = 1 if regime else 0
            target[i] = pos

    elif t == "donchian_breakout":
        high = _col(df, f"donchian_high_{int(p['entry_window'])}")
        low = _col(df, f"donchian_low_{int(p['exit_window'])}")
        trend = _col(df, f"sma_{int(p['trend_window'])}")
        atr = _col(df, "atr_14")
        stop_mult = float(p["atr_stop"])
        for i in range(n):
            if pos == 0:
                if _ok(close[i], high[i], trend[i]) and close[i] > high[i] and close[i] > trend[i]:
                    pos = 1
                    held = 0
                    peak = close[i]
            else:
                held += 1
                if _ok(close[i]):
                    peak = max(peak, close[i]) if _ok(peak) else close[i]
                low_break = _ok(close[i], low[i]) and close[i] < low[i]
                trailing_stop = (
                    _ok(close[i], atr[i], peak) and close[i] < peak - stop_mult * atr[i]
                )
                if low_break or trailing_stop:
                    pos = 0
                    held = 0
                    peak = float("nan")
            target[i] = pos

    elif t == "rsi_mean_reversion":
        rsi = _col(df, f"rsi_{int(p['rsi_period'])}")
        trend = _col(df, f"sma_{int(p['trend_window'])}")
        entry_level = float(p["entry_rsi"])
        exit_level = float(p["exit_rsi"])
        for i in range(n):
            if pos == 0:
                if _ok(rsi[i], close[i], trend[i]) and rsi[i] < entry_level and close[i] > trend[i]:
                    pos = 1
                    held = 0
            else:
                held += 1
                overbought = _ok(rsi[i]) and rsi[i] > exit_level
                trend_break = _ok(close[i], trend[i]) and close[i] < trend[i]
                if overbought or trend_break:
                    pos = 0
                    held = 0
            target[i] = pos

    elif t == "volume_breakout":
        vz = _col(df, f"volume_z_{int(p['volume_window'])}")
        mom = _col(df, f"mom_{int(p['momentum_window'])}")
        trend = _col(df, f"sma_{int(p['trend_window'])}")
        threshold = float(p["z_threshold"])
        max_hold = int(p["hold_bars"])
        for i in range(n):
            if pos == 0:
                if (
                    _ok(vz[i], mom[i], close[i], trend[i])
                    and vz[i] > threshold
                    and mom[i] > 0
                    and close[i] > trend[i]
                ):
                    pos = 1
                    held = 0
            else:
                held += 1
                trend_break = _ok(close[i], trend[i]) and close[i] < trend[i]
                if held >= max_hold or trend_break:
                    pos = 0
                    held = 0
            target[i] = pos

    elif t == "funding_contrarian":
        fz = _col(df, f"funding_z_{int(p['funding_window'])}")
        threshold = float(p["z_threshold"])
        max_hold = int(p["hold_bars"])
        for i in range(n):
            if pos == 0:
                if _ok(fz[i]) and fz[i] < -threshold:
                    pos = 1
                    held = 0
            else:
                held += 1
                normalized = _ok(fz[i]) and fz[i] > 0
                if held >= max_hold or normalized:
                    pos = 0
                    held = 0
            target[i] = pos

    elif t == "sentiment_momentum":
        sentiment = _col(df, "news_sentiment")
        trend = _col(df, f"sma_{int(p['trend_window'])}")
        threshold = float(p["sentiment_threshold"])
        for i in range(n):
            if pos == 0:
                if _ok(sentiment[i], close[i], trend[i]) and sentiment[i] > threshold and close[i] > trend[i]:
                    pos = 1
                    held = 0
            else:
                held += 1
                trend_break = _ok(close[i], trend[i]) and close[i] < trend[i]
                negative_news = _ok(sentiment[i]) and sentiment[i] < 0
                if trend_break or negative_news:
                    pos = 0
                    held = 0
            target[i] = pos

    elif t == "research_lab":
        from ..terminal.research_lab import (
            FEATURE_COLS,
            predict_from_artifact,
            research_features_from_close,
        )

        frames = research_features_from_close(pd.Series(close, index=df.index))
        model_name = str(p.get("model") or "")
        threshold = float(p.get("threshold", 0.55))
        warmup_cols = ["ret_1", "ret_5", "ret_10", "trend_fast", "trend_slow", "_sma10", "_vol_10", "_vol_60"]
        valid = frames.loc[:, warmup_cols].notna().all(axis=1).to_numpy()
        if model_name == "tabular_q_learning":
            q_table = p.get("q_table") or []
            action_long: dict[int, int] = {}
            for idx, row in enumerate(q_table):
                # Match the lab's np.argmax: a tie stays flat.
                action_long[idx] = 1 if float(row.get("q_long", 0.0)) > float(row.get("q_flat", 0.0)) else 0
            trend = (close > frames["_sma10"].to_numpy(dtype=float)).astype(int) * 4
            mom = (frames["ret_5"].fillna(0.0).to_numpy(dtype=float) > 0).astype(int) * 2
            vol10 = frames["_vol_10"].to_numpy(dtype=float)
            vol60 = frames["_vol_60"].to_numpy(dtype=float)
            calm = np.where(np.isfinite(vol10) & np.isfinite(vol60), (vol10 <= vol60).astype(int), 1)
            base_state = trend + mom + calm
            pos = 0
            for i in range(n):
                if not bool(valid[i]):
                    target[i] = 0.0
                    continue
                idx = int(base_state[i]) * 2 + pos
                pos = int(action_long.get(idx, 0))
                target[i] = pos
        else:
            artifact = p.get("artifact") or {}
            if not isinstance(artifact, dict) or not artifact:
                raise ValueError("research_lab strategy is missing its model artifact")
            x = frames.loc[:, list(FEATURE_COLS)].copy()
            x["ret_5"] = x["ret_5"].fillna(0.0)
            x["ret_10"] = x["ret_10"].fillna(0.0)
            x["ret_1"] = x["ret_1"].fillna(0.0)
            x["trend_fast"] = x["trend_fast"].fillna(0.0)
            x["trend_slow"] = x["trend_slow"].fillna(0.0)
            x["vol_ratio"] = x["vol_ratio"].fillna(1.0)
            x["rsi_pos"] = x["rsi_pos"].fillna(0.0)
            proba = predict_from_artifact(artifact, x.to_numpy(dtype=float))
            target = ((np.asarray(proba) >= threshold) & valid).astype(float)

    else:
        raise ValueError(f"Unknown strategy template: {t!r}")

    return pd.Series(target, index=df.index, name="target", dtype=float)
