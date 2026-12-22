"""Optional machine-learning signal generator: cost-aware L2 logistic regression.

Causality and leakage controls:
  * Features are built by `strategies.features` from data known at each bar close.
  * Training labels use only prices inside the fitting window: the label is 1 when the
    return from the next open to the close `horizon` bars later exceeds `cost_hurdle_bps`
    (a round-trip cost hurdle). Labels that would cross the fit boundary are excluded.
  * Signals hold for `horizon` bars after entry so the holding period matches the label
    horizon; this prevents hourly signal churn that pays round-trip costs against noise.
  * The training screen uses walk-forward refits on strictly earlier rows, so in-sample
    training metrics are not fitted on their own future.
  * The holdout uses one frozen model fitted on the training window only; paper trading
    loads that same stored artifact and never retrains on holdout or live rows.
"""

from __future__ import annotations

import json
import math
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms
from .specs import ML_TEMPLATE, StrategySpec, is_ml_template
from .templates import generate_signals as generate_rule_signals

CODE_VERSION = "0.2.0"
MODEL_TYPE = "logistic_cost_aware_v2"
LABEL_RULE = "close[i+horizon] > open[i+1] * (1 + cost_hurdle_bps / 10000)"

ML_TEMPLATE_GRIDS: dict[str, OrderedDict[str, list[Any]]] = {
    ML_TEMPLATE: OrderedDict(
        {
            "horizon": [12],
            "prob_threshold": [0.50],
        }
    ),
}
ML_TEMPLATE_FIXED: dict[str, dict[str, Any]] = {
    ML_TEMPLATE: {
        "l2": 10.0,
        "cost_hurdle_bps": 50.0,
        "min_train_bars": 300,
        "refit_every_bars": 48,
        "max_iter": 25,
        "feature_warmup_bars": 200,
    }
}
MIN_FIT_SAMPLES = 30

ML_FEATURES: tuple[str, ...] = (
    "ret_1", "mom_4", "mom_12", "rsi_7", "rsi_14",
    "rv_24", "rv_72", "rv_168",
    "volume_z_24", "volume_z_72",
    "funding_rate", "funding_z_72", "funding_z_168",
    "news_sentiment", "news_count",
    "trend_20_50", "trend_50_200", "trend_100", "trend_200",
    "atr_pct", "range_pos_24", "donchian_high_dist_24", "donchian_low_dist_24",
)

ML_MODEL_COLUMNS = [
    "model_id", "strategy_id", "symbol", "exchange", "timeframe", "model_type",
    "trained_start_ts", "trained_end_ts", "label_end_ts", "split_ts",
    "n_train_bars", "n_samples", "n_features", "positive_rate", "constant_probability",
    "feature_names_json", "weights_json", "scaler_json", "hyperparams_json",
    "dataset_hash", "code_version", "created_at",
]


def _num(df: pd.DataFrame, name: str) -> pd.Series:
    if name in df.columns:
        return pd.to_numeric(df[name], errors="coerce").astype(float)
    return pd.Series(np.nan, index=df.index, dtype=float)


def _ratio(a: pd.Series, b: pd.Series) -> pd.Series:
    out = a / b.where(b.abs() > 1e-12)
    return out.replace([np.inf, -np.inf], np.nan)


def _spec_hold_bars(spec: StrategySpec) -> int:
    """Holding period in bars; defaults to the label horizon."""
    return max(1, int(spec.params.get("hold_bars", spec.params.get("horizon", 1))))


def _spec_cost_hurdle_bps(spec: StrategySpec) -> float:
    default = float(ML_TEMPLATE_FIXED[ML_TEMPLATE]["cost_hurdle_bps"])
    return float(spec.params.get("cost_hurdle_bps", default))


def ml_feature_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Derive scale-free-ish causal ML features from an existing causal feature frame."""
    if df is None or df.empty:
        return pd.DataFrame(columns=list(ML_FEATURES))
    close = _num(df, "close")
    out = pd.DataFrame(index=df.index)
    out["ret_1"] = _num(df, "ret_1")
    out["mom_4"] = _num(df, "mom_4")
    out["mom_12"] = _num(df, "mom_12")
    out["rsi_7"] = _num(df, "rsi_7")
    out["rsi_14"] = _num(df, "rsi_14")
    out["rv_24"] = _num(df, "rv_24")
    out["rv_72"] = _num(df, "rv_72")
    out["rv_168"] = _num(df, "rv_168")
    out["volume_z_24"] = _num(df, "volume_z_24")
    out["volume_z_72"] = _num(df, "volume_z_72")
    out["funding_rate"] = _num(df, "funding_rate")
    out["funding_z_72"] = _num(df, "funding_z_72")
    out["funding_z_168"] = _num(df, "funding_z_168")
    out["news_sentiment"] = _num(df, "news_sentiment")
    out["news_count"] = _num(df, "news_count").fillna(0.0)
    sma20, sma50, sma100, sma200 = (_num(df, f"sma_{n}") for n in (20, 50, 100, 200))
    out["trend_20_50"] = _ratio(sma20, sma50) - 1.0
    out["trend_50_200"] = _ratio(sma50, sma200) - 1.0
    out["trend_100"] = _ratio(close, sma100) - 1.0
    out["trend_200"] = _ratio(close, sma200) - 1.0
    out["atr_pct"] = _ratio(_num(df, "atr_14"), close)
    d_high = _num(df, "donchian_high_24")
    d_low = _num(df, "donchian_low_24")
    out["range_pos_24"] = _ratio(close - d_low, d_high - d_low)
    out["donchian_high_dist_24"] = _ratio(close, d_high) - 1.0
    out["donchian_low_dist_24"] = _ratio(close, d_low) - 1.0
    return out.loc[:, list(ML_FEATURES)].replace([np.inf, -np.inf], np.nan)


def _sigmoid(z: np.ndarray) -> np.ndarray:
    out = np.empty_like(z, dtype=float)
    pos = z >= 0
    out[pos] = 1.0 / (1.0 + np.exp(-z[pos]))
    ez = np.exp(z[~pos])
    out[~pos] = ez / (1.0 + ez)
    return out


@dataclass(frozen=True)
class MLModel:
    model_type: str
    feature_names: tuple[str, ...]
    medians: tuple[float, ...]
    means: tuple[float, ...]
    stds: tuple[float, ...]
    weights: tuple[float, ...]  # intercept first, then one weight per feature
    constant_probability: float | None
    trained_start_ts: int
    trained_end_ts: int
    label_end_ts: int
    n_samples: int
    n_train_bars: int
    positive_rate: float
    hyperparams: dict[str, Any]

    def to_payload(self) -> dict[str, Any]:
        return {
            "model_type": self.model_type,
            "feature_names": list(self.feature_names),
            "medians": list(self.medians),
            "means": list(self.means),
            "stds": list(self.stds),
            "weights": list(self.weights),
            "constant_probability": self.constant_probability,
            "trained_start_ts": int(self.trained_start_ts),
            "trained_end_ts": int(self.trained_end_ts),
            "label_end_ts": int(self.label_end_ts),
            "n_samples": int(self.n_samples),
            "n_train_bars": int(self.n_train_bars),
            "positive_rate": float(self.positive_rate),
            "hyperparams": dict(self.hyperparams),
        }

    @classmethod
    def from_payload(cls, data: dict[str, Any]) -> "MLModel":
        return cls(
            model_type=str(data.get("model_type", MODEL_TYPE)),
            feature_names=tuple(str(x) for x in data["feature_names"]),
            medians=tuple(float(x) for x in data["medians"]),
            means=tuple(float(x) for x in data["means"]),
            stds=tuple(float(x) for x in data["stds"]),
            weights=tuple(float(x) for x in data["weights"]),
            constant_probability=(
                None if data.get("constant_probability") is None else float(data["constant_probability"])
            ),
            trained_start_ts=int(data["trained_start_ts"]),
            trained_end_ts=int(data["trained_end_ts"]),
            label_end_ts=int(data["label_end_ts"]),
            n_samples=int(data["n_samples"]),
            n_train_bars=int(data["n_train_bars"]),
            positive_rate=float(data["positive_rate"]),
            hyperparams=dict(data.get("hyperparams") or {}),
        )


def fit_ml_model(train_frame: pd.DataFrame, spec: StrategySpec) -> MLModel:
    """Fit one logistic model using only bars before the end of `train_frame`."""
    if not is_ml_template(spec.template):
        raise ValueError(f"Not an ML template: {spec.template!r}")
    if train_frame is None or len(train_frame) == 0:
        raise ValueError("Cannot fit ML model on an empty training frame")
    p = spec.params
    horizon = int(p["horizon"])
    threshold = float(p["prob_threshold"])
    l2 = float(p.get("l2", ML_TEMPLATE_FIXED[ML_TEMPLATE]["l2"]))
    max_iter = int(p.get("max_iter", 25))
    warmup = int(p.get("feature_warmup_bars", 200))
    cost_hurdle_bps = _spec_cost_hurdle_bps(spec)
    hold_bars = _spec_hold_bars(spec)
    if horizon < 1:
        raise ValueError("horizon must be >= 1")
    if not (0.0 < threshold < 1.0):
        raise ValueError("prob_threshold must be between 0 and 1")
    if l2 < 0:
        raise ValueError("l2 must be >= 0")
    if not (math.isfinite(cost_hurdle_bps) and cost_hurdle_bps >= 0.0):
        raise ValueError("cost_hurdle_bps must be finite and >= 0")

    n = len(train_frame)
    if "ts" not in train_frame.columns:
        raise ValueError("ML training frame must contain a ts column")
    ts = pd.to_numeric(train_frame["ts"], errors="coerce").to_numpy(dtype=float)
    open_ = _num(train_frame, "open").to_numpy(dtype=float)
    close = _num(train_frame, "close").to_numpy(dtype=float)
    if not (np.isfinite(ts).all() and np.isfinite(open_).all() and np.isfinite(close).all()):
        raise ValueError("ML training frame has invalid ts/open/close values")
    if (open_ <= 0).any() or (close <= 0).any():
        raise ValueError("ML training frame prices must be positive")
    ts_diffs = np.diff(ts)
    if ts_diffs.size == 0 or np.any(ts_diffs <= 0):
        raise ValueError("ML training timestamps must be strictly increasing")
    tf_ms = int(np.median(ts_diffs))

    idx = np.arange(n)
    labels = np.full(n, np.nan, dtype=float)
    valid_label = (idx + horizon < n) & (idx + 1 < n)
    future_close = np.full(n, np.nan, dtype=float)
    future_close[: max(0, n - horizon)] = close[horizon:]
    next_open = np.full(n, np.nan, dtype=float)
    next_open[: max(0, n - 1)] = open_[1:]
    with np.errstate(divide="ignore", invalid="ignore"):
        fwd = future_close / next_open - 1.0
    finite_fwd = np.isfinite(fwd)
    hurdle = cost_hurdle_bps / 10_000.0
    eligible = valid_label & finite_fwd
    labels[eligible] = (fwd[eligible] > hurdle).astype(float)

    X = ml_feature_frame(train_frame)
    # Core features guard against fitting on warm-up rows full of imputed values.
    core_ok = (
        X["ret_1"].notna().to_numpy()
        & X["rv_168"].notna().to_numpy()
        & X["trend_200"].notna().to_numpy()
    )
    sample_mask = (idx >= warmup) & np.isfinite(labels) & core_ok
    sample_idx = idx[sample_mask]
    if len(sample_idx) < MIN_FIT_SAMPLES:
        raise ValueError(
            f"Too few labeled training rows for ML fit: {len(sample_idx)} (need {MIN_FIT_SAMPLES})"
        )

    raw = X.to_numpy(dtype=float)[sample_idx]
    y = labels[sample_idx]
    k = raw.shape[1]
    medians = np.zeros(k, dtype=float)
    for j in range(k):
        col = raw[:, j]
        finite = col[np.isfinite(col)]
        medians[j] = float(np.median(finite)) if finite.size else 0.0
    imputed = np.where(np.isfinite(raw), raw, medians[None, :])
    means = imputed.mean(axis=0)
    stds = imputed.std(axis=0)
    stds = np.where(np.isfinite(stds) & (stds > 1e-8), stds, 1.0)
    z = np.clip((imputed - means[None, :]) / stds[None, :], -5.0, 5.0)

    positive_rate = float(y.mean())
    constant_probability: float | None = None
    weights = np.zeros(k + 1, dtype=float)
    if float(y.min()) == float(y.max()):
        constant_probability = positive_rate
    else:
        A = np.hstack([np.ones((len(y), 1)), z])
        penalty = np.ones(k + 1, dtype=float)
        penalty[0] = 0.0
        weights = np.zeros(k + 1, dtype=float)
        eye = np.eye(k + 1)
        for _ in range(max_iter):
            prob = _sigmoid(A @ weights)
            grad = A.T @ (prob - y) + l2 * penalty * weights
            var = np.clip(prob * (1.0 - prob), 1e-9, None)
            hess = (A * var[:, None]).T @ A + l2 * np.diag(penalty) + 1e-6 * eye
            try:
                step = np.linalg.solve(hess, grad)
            except np.linalg.LinAlgError:
                step = np.linalg.lstsq(hess, grad, rcond=None)[0]
            norm = float(np.linalg.norm(step))
            if norm > 5.0:
                step = step * (5.0 / norm)
            weights = weights - step
            if float(np.max(np.abs(step))) < 1e-8:
                break

    last_sample_index = int(sample_idx.max())
    last_label_index = last_sample_index + horizon
    hyperparams = {
        "horizon": horizon,
        "prob_threshold": threshold,
        "l2": l2,
        "cost_hurdle_bps": cost_hurdle_bps,
        "hold_bars": hold_bars,
        "max_iter": max_iter,
        "feature_warmup_bars": warmup,
        "min_train_bars": int(p.get("min_train_bars", 300)),
        "refit_every_bars": int(p.get("refit_every_bars", 48)),
        "min_fit_samples": MIN_FIT_SAMPLES,
        "label_rule": LABEL_RULE,
    }
    return MLModel(
        model_type=MODEL_TYPE,
        feature_names=tuple(str(c) for c in X.columns),
        medians=tuple(float(v) for v in medians),
        means=tuple(float(v) for v in means),
        stds=tuple(float(v) for v in stds),
        weights=tuple(float(v) for v in weights),
        constant_probability=constant_probability,
        trained_start_ts=int(ts[sample_idx.min()]),
        trained_end_ts=int(ts[last_sample_index]),
        label_end_ts=int(ts[last_label_index] + tf_ms),
        n_samples=int(len(sample_idx)),
        n_train_bars=int(n),
        positive_rate=positive_rate,
        hyperparams=hyperparams,
    )


def predict_ml_proba(frame: pd.DataFrame, model: MLModel) -> np.ndarray:
    """Predict long probabilities for each row using a frozen model (no fitting here)."""
    if frame is None or len(frame) == 0:
        return np.array([], dtype=float)
    all_features = ml_feature_frame(frame)
    n = len(frame)
    cols = []
    for name in model.feature_names:
        if name in all_features.columns:
            cols.append(all_features[name].to_numpy(dtype=float))
        else:
            cols.append(np.full(n, np.nan, dtype=float))
    if not cols:
        return np.full(n, 0.0 if model.constant_probability is None else float(model.constant_probability))
    raw = np.column_stack(cols)
    med = np.asarray(model.medians, dtype=float)
    raw = np.where(np.isfinite(raw), raw, med[None, :])
    means = np.asarray(model.means, dtype=float)
    stds = np.asarray(model.stds, dtype=float)
    z = np.clip((raw - means[None, :]) / stds[None, :], -5.0, 5.0)
    if model.constant_probability is not None:
        return np.full(n, float(np.clip(model.constant_probability, 0.0, 1.0)))
    w = np.asarray(model.weights, dtype=float)
    logit = w[0] + z @ w[1:]
    return np.clip(_sigmoid(logit), 0.0, 1.0)


def probabilities_to_target(proba: np.ndarray | pd.Series, threshold: float, hold_bars: int) -> np.ndarray:
    """Turn a probability series into a causal 0/1 target with a fixed holding period.

    When flat, the first bar with probability >= threshold starts a hold of `hold_bars`
    bars. New signals are ignored while a hold is active. This matches the label horizon
    and prevents hourly churn against transaction costs.
    """
    arr = np.asarray(proba, dtype=float)
    n = arr.size
    target = np.zeros(n, dtype=float)
    hold = max(1, int(hold_bars))
    i = 0
    while i < n:
        if math.isfinite(float(arr[i])) and float(arr[i]) >= float(threshold):
            end = min(n, i + hold)
            target[i:end] = 1.0
            i = end
        else:
            i += 1
    return target


def predict_ml_signals(
    frame: pd.DataFrame, model: MLModel, threshold: float, hold_bars: int | None = None
) -> pd.Series:
    proba = predict_ml_proba(frame, model)
    if hold_bars is None:
        hold_bars = int(model.hyperparams.get("hold_bars", model.hyperparams.get("horizon", 1)))
    target = probabilities_to_target(proba, threshold, hold_bars)
    return pd.Series(target, index=frame.index, name="target", dtype=float)


def _walk_forward_proba(train_frame: pd.DataFrame, spec: StrategySpec) -> np.ndarray:
    n = len(train_frame)
    proba = np.full(n, np.nan, dtype=float)
    if n == 0:
        return proba
    start = int(spec.params.get("min_train_bars", 300))
    step = max(1, int(spec.params.get("refit_every_bars", 48)))
    i = start
    while i < n:
        end = min(n, i + step)
        try:
            model = fit_ml_model(train_frame.iloc[:i], spec)
            proba[i:end] = predict_ml_proba(train_frame.iloc[i:end], model)
        except ValueError:
            proba[i:end] = np.nan
        i = end
    return proba


def train_signals(train_frame: pd.DataFrame, spec: StrategySpec) -> pd.Series:
    """Causal training-window signal: walk-forward ML refits, or the rule baseline."""
    if not is_ml_template(spec.template):
        return generate_rule_signals(train_frame, spec)
    n = len(train_frame)
    if n == 0:
        target = np.zeros(n, dtype=float)
        return pd.Series(target, index=train_frame.index, name="target", dtype=float)
    proba = _walk_forward_proba(train_frame, spec)
    target = probabilities_to_target(
        proba, float(spec.params["prob_threshold"]), _spec_hold_bars(spec)
    )
    return pd.Series(target, index=train_frame.index, name="target", dtype=float)


def holdout_signals(
    train_frame: pd.DataFrame, holdout_frame: pd.DataFrame, spec: StrategySpec
) -> tuple[pd.Series, MLModel | None]:
    """Fit once on train and score the holdout; rules use their causal template."""
    if not is_ml_template(spec.template):
        return generate_rule_signals(holdout_frame, spec), None
    model = fit_ml_model(train_frame, spec)
    first_holdout_ts = int(pd.to_numeric(holdout_frame["ts"], errors="coerce").iloc[0])
    if not (model.trained_end_ts < first_holdout_ts and model.label_end_ts <= first_holdout_ts):
        raise ValueError("ML model training labels reach into the holdout window")
    signal = predict_ml_signals(
        holdout_frame,
        model,
        float(spec.params["prob_threshold"]),
        hold_bars=_spec_hold_bars(spec),
    )
    return signal, model


def model_summary(model: MLModel) -> dict[str, Any]:
    w = list(model.weights)
    coefficients = {name: float(w[i + 1]) for i, name in enumerate(model.feature_names)} if len(w) > 1 else {}
    return {
        "model_type": model.model_type,
        "intercept": float(w[0]) if w else 0.0,
        "coefficients": coefficients,
        "constant_probability": model.constant_probability,
        "trained_start_ts": int(model.trained_start_ts),
        "trained_end_ts": int(model.trained_end_ts),
        "label_end_ts": int(model.label_end_ts),
        "n_train_bars": int(model.n_train_bars),
        "n_samples": int(model.n_samples),
        "n_features": len(model.feature_names),
        "positive_rate": float(model.positive_rate),
        "hyperparams": dict(model.hyperparams),
        "feature_names": list(model.feature_names),
    }


def save_ml_model(
    db: Database,
    *,
    model: MLModel,
    spec: StrategySpec,
    symbol: str,
    exchange: str,
    timeframe: str,
    split_ts: int,
    dataset_hash: str | None,
) -> str:
    if not (model.trained_end_ts < int(split_ts) and model.label_end_ts <= int(split_ts)):
        raise ValueError("Refusing to store an ML model whose training labels reach the holdout")
    model_id = new_id("ml")
    row = {
        "model_id": model_id,
        "strategy_id": spec.strategy_id,
        "symbol": symbol,
        "exchange": exchange,
        "timeframe": timeframe,
        "model_type": model.model_type,
        "trained_start_ts": int(model.trained_start_ts),
        "trained_end_ts": int(model.trained_end_ts),
        "label_end_ts": int(model.label_end_ts),
        "split_ts": int(split_ts),
        "n_train_bars": int(model.n_train_bars),
        "n_samples": int(model.n_samples),
        "n_features": len(model.feature_names),
        "positive_rate": float(model.positive_rate),
        "constant_probability": model.constant_probability,
        "feature_names_json": json_dumps(list(model.feature_names)),
        "weights_json": json_dumps(list(model.weights)),
        "scaler_json": json_dumps(
            {"medians": list(model.medians), "means": list(model.means), "stds": list(model.stds)}
        ),
        "hyperparams_json": json_dumps(model.hyperparams),
        "dataset_hash": dataset_hash,
        "code_version": CODE_VERSION,
        "created_at": utc_now_ms(),
    }
    db.insert_rows("ml_models", ML_MODEL_COLUMNS, [row])
    return model_id


def load_ml_model(db: Database, model_id: str) -> dict[str, Any]:
    frame = db.query("SELECT * FROM ml_models WHERE model_id = ?", [model_id])
    if frame.empty:
        raise KeyError(f"Unknown ML model_id: {model_id}")
    row = frame.iloc[0].to_dict()
    scaler = json.loads(row["scaler_json"] or "{}")
    constant_probability = row.get("constant_probability")
    if constant_probability is None or (isinstance(constant_probability, float) and math.isnan(constant_probability)):
        constant_probability = None
    payload = {
        "model_type": row["model_type"],
        "feature_names": json.loads(row["feature_names_json"] or "[]"),
        "medians": scaler.get("medians", []),
        "means": scaler.get("means", []),
        "stds": scaler.get("stds", []),
        "weights": json.loads(row["weights_json"] or "[]"),
        "constant_probability": constant_probability,
        "trained_start_ts": int(row["trained_start_ts"]),
        "trained_end_ts": int(row["trained_end_ts"]),
        "label_end_ts": int(row["label_end_ts"]),
        "n_samples": int(row["n_samples"]),
        "n_train_bars": int(row["n_train_bars"]),
        "positive_rate": float(row["positive_rate"]),
        "hyperparams": json.loads(row["hyperparams_json"] or "{}"),
    }
    row["constant_probability"] = constant_probability
    row["model"] = MLModel.from_payload(payload)
    return row


def ml_artifact_problem(
    artifact: dict[str, Any],
    *,
    spec: StrategySpec,
    symbol: str,
    exchange: str,
    timeframe: str,
    validation_split_ts: int | None = None,
) -> str | None:
    """Return why a frozen ML artifact is not usable, or None when it is valid."""
    if not isinstance(artifact, dict) or not isinstance(artifact.get("model"), MLModel):
        return "missing or malformed model payload"
    model = artifact["model"]
    if (
        artifact.get("strategy_id") != spec.strategy_id
        or artifact.get("symbol") != symbol
        or artifact.get("exchange") != exchange
        or artifact.get("timeframe") != timeframe
    ):
        return "artifact scope does not match strategy, symbol, exchange, or timeframe"
    if artifact.get("model_type") != MODEL_TYPE or model.model_type != MODEL_TYPE:
        return "unsupported ML model type"
    if artifact.get("code_version") != CODE_VERSION:
        return "ML artifact code version mismatch"
    k = len(ML_FEATURES)
    if tuple(model.feature_names) != ML_FEATURES or int(artifact.get("n_features") or 0) != k:
        return "ML feature schema mismatch"
    if (
        len(model.weights) != k + 1
        or len(model.medians) != k
        or len(model.means) != k
        or len(model.stds) != k
    ):
        return "ML artifact parameter shape mismatch"
    if any(
        not np.isfinite(np.asarray(values, dtype=float)).all()
        for values in (model.weights, model.medians, model.means, model.stds)
    ):
        return "ML artifact contains non-finite parameters"
    if np.any(np.asarray(model.stds, dtype=float) <= 0.0):
        return "ML artifact has non-positive feature scales"
    if model.constant_probability is not None and not (
        math.isfinite(model.constant_probability) and 0.0 <= model.constant_probability <= 1.0
    ):
        return "ML artifact constant probability is invalid"
    hyper = model.hyperparams
    if not isinstance(hyper, dict):
        return "ML artifact hyperparameters are malformed"
    try:
        horizon_ok = int(hyper.get("horizon")) == int(spec.params.get("horizon"))
        threshold_ok = math.isclose(
            float(hyper.get("prob_threshold")),
            float(spec.params.get("prob_threshold")),
            rel_tol=0.0,
            abs_tol=1e-12,
        )
        cost_ok = math.isclose(
            float(hyper.get("cost_hurdle_bps")),
            _spec_cost_hurdle_bps(spec),
            rel_tol=0.0,
            abs_tol=1e-9,
        )
        l2_ok = math.isclose(
            float(hyper.get("l2")),
            float(spec.params.get("l2", ML_TEMPLATE_FIXED[ML_TEMPLATE]["l2"])),
            rel_tol=0.0,
            abs_tol=1e-12,
        )
        hold_ok = int(hyper.get("hold_bars")) == _spec_hold_bars(spec)
        label_ok = hyper.get("label_rule") == LABEL_RULE
    except (TypeError, ValueError):
        return "ML artifact hyperparameters are malformed"
    if not (horizon_ok and threshold_ok and cost_ok and l2_ok and hold_ok and label_ok):
        return "ML artifact hyperparameters do not match the selected strategy"
    if not artifact.get("dataset_hash"):
        return "ML artifact has no training dataset hash"
    try:
        split_ts_int = int(artifact.get("split_ts"))
    except (TypeError, ValueError):
        return "ML artifact split timestamp is missing"
    if validation_split_ts is not None:
        try:
            validation_split_int = int(validation_split_ts)
        except (TypeError, ValueError):
            return "validation split timestamp is invalid"
        if split_ts_int != validation_split_int:
            return "ML artifact split does not match the validation"
    return None


def ml_model_id_from_validation(row: Any) -> str | None:
    """Extract the persisted ML model id from a validation row/dict."""
    if row is None:
        return None
    raw = row.get("metrics_json") if hasattr(row, "get") else None
    if raw is None:
        return None
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    model_id = data.get("ml_model_id")
    return str(model_id) if model_id else None


def latest_ml_model_id(
    db: Database, strategy_id: str, symbol: str, exchange: str, timeframe: str
) -> str | None:
    """Latest stored ML artifact for this strategy scope (used to manage open positions)."""
    rows = db.query(
        "SELECT metrics_json FROM validations WHERE strategy_id = ? AND symbol = ? "
        "AND exchange = ? AND timeframe = ? ORDER BY created_at DESC, validation_id DESC",
        [strategy_id, symbol, exchange, timeframe],
    )
    for row in rows.to_dict(orient="records"):
        model_id = ml_model_id_from_validation(row)
        if model_id:
            return model_id
    return None


__all__ = [
    "ML_FEATURES",
    "ML_MODEL_COLUMNS",
    "ML_TEMPLATE_FIXED",
    "ML_TEMPLATE_GRIDS",
    "MLModel",
    "fit_ml_model",
    "holdout_signals",
    "probabilities_to_target",
    "latest_ml_model_id",
    "load_ml_model",
    "ml_artifact_problem",
    "ml_feature_frame",
    "ml_model_id_from_validation",
    "model_summary",
    "predict_ml_proba",
    "predict_ml_signals",
    "save_ml_model",
    "train_signals",
]
