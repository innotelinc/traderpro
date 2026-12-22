"""Shared time, ID, and JSON helpers."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import numpy as np

_TF_RE = re.compile(r"^(\d+)([mhdw])$")
_TF_MS = {"m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}


def utc_now_ms() -> int:
    return int(time.time() * 1000)


def timeframe_to_ms(timeframe: str) -> int:
    match = _TF_RE.match(timeframe.strip().lower())
    if not match:
        raise ValueError(f"Unsupported timeframe: {timeframe!r} (use e.g. 15m, 1h, 4h, 1d)")
    amount, unit = int(match.group(1)), match.group(2)
    if amount <= 0:
        raise ValueError("Timeframe must be positive")
    return amount * _TF_MS[unit]


def periods_per_year(timeframe: str) -> float:
    return 365.0 * 24.0 * 3_600_000.0 / timeframe_to_ms(timeframe)


def iso_utc(ts_ms: int | float | None, timespec: str = "minutes") -> str:
    if ts_ms is None or (isinstance(ts_ms, float) and math.isnan(ts_ms)):
        return "n/a"
    dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
    return dt.isoformat(timespec=timespec).replace("+00:00", "Z")


def date_utc(ts_ms: int | None = None) -> str:
    if ts_ms is None:
        ts_ms = utc_now_ms()
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        value = float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return value
    if isinstance(value, (np.ndarray,)):
        return [_clean(v) for v in value.tolist()]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, set):
        return sorted(_clean(v) for v in value)
    return value


def json_dumps(value: Any) -> str:
    return json.dumps(_clean(value), sort_keys=True, ensure_ascii=False, allow_nan=False)


def stable_hash(value: Any, length: int = 16) -> str:
    payload = value if isinstance(value, str) else json_dumps(value)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:length]


def funding_symbol_for(spot_symbol: str) -> str:
    """Map an OKX-like spot symbol to its linear swap, e.g. BTC/USDT -> BTC/USDT:USDT."""
    base, quote = spot_symbol.split("/")
    return f"{base}/{quote}:{quote}"


def parse_utc_ms(value: str) -> int:
    """Parse an ISO-8601 date/time or YYYY-MM-DD into UTC epoch milliseconds."""
    text = value.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    else:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)
