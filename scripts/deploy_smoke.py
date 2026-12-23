#!/usr/bin/env python3
"""Read-only post-deploy smoke gate for TraderPro Terminal.

Checks health, status, terminal summary, portfolio with live reconciliation, read-only live
overview, research promotions, and the new static UI markers. It only sends GET requests and
never prints credentials, tokens, or account identifiers.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from typing import Any


def _get(base_url: str, path: str, timeout: float) -> tuple[int, bytes, str]:
    url = base_url.rstrip("/") + path
    request = urllib.request.Request(url, headers={"Accept": "application/json, text/html;q=0.9", "User-Agent": "traderpro-deploy-smoke/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - operator supplied URL
            return int(response.status), response.read(3_000_000), str(response.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as exc:
        body = exc.read(500) if exc.fp is not None else b""
        raise RuntimeError(f"GET {path} returned HTTP {int(exc.code)}: {body.decode('utf-8', errors='replace')[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"GET {path} failed: {type(exc.reason).__name__ if exc.reason else 'URLError'}") from exc


def _json(base_url: str, path: str, timeout: float) -> dict[str, Any]:
    status, raw, content_type = _get(base_url, path, timeout)
    if status != 200:
        raise RuntimeError(f"GET {path} returned HTTP {status}")
    if "json" not in content_type.lower() and not raw.lstrip().startswith(b"{"):
        raise RuntimeError(f"GET {path} did not return JSON (content-type {content_type or 'unknown'})")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"GET {path} returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"GET {path} did not return a JSON object")
    return data


def _pass(name: str, detail: str = "") -> None:
    print(f"PASS {name}{' (' + detail + ')' if detail else ''}")


def run_smoke(base_url: str, timeout: float) -> None:
    health = _json(base_url, "/healthz", timeout)
    if str(health.get("status") or "").lower() != "ok":
        raise RuntimeError(f"/healthz status is not ok: {health.get('status')!r}")
    _pass("healthz", f"service={health.get('service', 'unknown')}")

    status = _json(base_url, "/api/status", timeout)
    if status.get("mode") != "research_and_paper_only":
        raise RuntimeError(f"/api/status mode changed: {status.get('mode')!r}")
    if not status.get("safety"):
        raise RuntimeError("/api/status is missing the safety boundary text")
    _pass("api status", "research_and_paper_only")

    summary = _json(base_url, "/api/terminal/summary", timeout)
    for key in ("write_access", "sniper"):
        if key not in summary:
            raise RuntimeError(f"/api/terminal/summary missing {key}")
    _pass("terminal summary", "write_access and sniper present")

    portfolio = _json(base_url, "/api/terminal/portfolio", timeout)
    for key in ("paper", "ticket", "live_reconciliation"):
        if key not in portfolio:
            raise RuntimeError(f"/api/terminal/portfolio missing {key}")
    recon = portfolio.get("live_reconciliation") or {}
    if recon.get("read_only") is not True:
        raise RuntimeError("/api/terminal/portfolio live_reconciliation is not read-only")
    _pass("portfolio", f"read-only reconciliation status={recon.get('status', 'unknown')}")

    overview = _json(base_url, "/api/terminal/live/overview", timeout)
    for key in ("live", "reconciliation", "analysis"):
        if key not in overview:
            raise RuntimeError(f"/api/terminal/live/overview missing {key}")
    live_recon = overview.get("reconciliation") or {}
    if live_recon.get("read_only") is not True:
        raise RuntimeError("/api/terminal/live/overview reconciliation is not read-only")
    if "account" not in overview or "account_error" not in overview:
        raise RuntimeError("/api/terminal/live/overview missing account state")
    _pass("live overview", f"reconciliation status={live_recon.get('status', 'unknown')} warnings={len(live_recon.get('warnings') or [])}")

    direct_recon = _json(base_url, "/api/terminal/live/reconciliation", timeout)
    if direct_recon.get("read_only") is not True or not isinstance(direct_recon.get("warnings"), list):
        raise RuntimeError("/api/terminal/live/reconciliation does not return a read-only warning view")
    _pass("live reconciliation", f"status={direct_recon.get('status', 'unknown')}")

    research = _json(base_url, "/api/terminal/research", timeout)
    if not isinstance(research.get("research_promotions"), list):
        raise RuntimeError("/api/terminal/research missing research_promotions list")
    _pass("research", f"promotions={len(research.get('research_promotions') or [])}")

    status_code, raw, _content_type = _get(base_url, "/", timeout)
    if status_code != 200:
        raise RuntimeError(f"GET / returned HTTP {status_code}")
    html = raw.decode("utf-8", errors="replace")
    markers = ("lab-fee", "lab-slip", "live-recon-card", "live-option-contracts", "pf-live-recon-card")
    missing = [marker for marker in markers if marker not in html]
    if missing:
        raise RuntimeError("terminal HTML missing new UI markers: " + ", ".join(missing))
    _pass("terminal HTML", "new lab, reconciliation, and option affordability markers present")
    print("Deploy smoke passed (read-only GET checks only; no live orders were sent).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only TraderPro post-deploy smoke gate")
    parser.add_argument("--base-url", default="https://trader.innotel.tech", help="Base URL to check")
    parser.add_argument("--timeout", type=float, default=45.0, help="Per-request timeout in seconds")
    args = parser.parse_args(argv)
    try:
        run_smoke(args.base_url, args.timeout)
    except Exception as exc:  # noqa: BLE001 - gate must fail with a short readable message
        print(f"FAIL {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
