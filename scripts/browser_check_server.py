"""Offline check server for scripts/browser_check.mjs.

Starts the real terminal server with deterministic fake providers, a temporary DuckDB file,
a local-only admin token, and a fake unlocked live gateway for the Live view. Prints one JSON
line with the base URL and test token.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
import threading
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from crypto_desk.config import Settings  # noqa: E402
from crypto_desk.db import Database  # noqa: E402
from crypto_desk.terminal import live as live_mod  # noqa: E402
from crypto_desk.web import create_server  # noqa: E402
from terminal_fakes import FakeProviders  # noqa: E402


class CheckLiveGateway:
    """Offline unlocked Public.com gateway with a $20 live account snapshot for UI checks."""

    broker = "public"
    environment = "live"

    def readiness(self) -> dict:
        return {
            "broker": "public",
            "broker_label": "Public.com",
            "configured": True,
            "environment": "live",
            "valid_environment": True,
            "gate_ok": True,
            "submit_unlocked": True,
            "real_money": True,
            "live_ready": True,
            "armed": False,
            "arm_ttl_seconds": live_mod.ARM_TTL_SECONDS,
            "arm_phrase": live_mod.LIVE_ARM_PHRASE,
            "mode_label": "Public.com live (real money)",
            "reasons": [],
            "max_order_notional": 5000.0,
            "env_vars": [
                "PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID (optional)", "DESK_LIVE_TRADING=I_UNDERSTAND_REAL_ORDERS",
            ],
            "order_policy": (
                "Public.com live brokerage uses real money. Limit DAY orders only (stock/ETF, single-leg OCC option, "
                "crypto), max 5,000 USD notional per order. Arm the session and confirm every real-money order. "
                "Automation rules cannot send live orders."
            ),
            "verified_with_credentials": False,
        }

    def max_order_notional(self) -> float:
        return 5000.0

    def account_snapshot(self) -> dict:
        return {
            "ok": True,
            "broker": "public",
            "broker_label": "Public.com",
            "environment": "live",
            "real_money": True,
            "status": "active",
            "currency": "USD",
            "account_type": "BROKERAGE",
            "buying_power": 20.0,
            "cash": 20.0,
            "equity": 20.0,
            "cash_only_buying_power": 20.0,
            "options_buying_power": 20.0,
            "options_trading_level": "LEVEL_3",
            "brokerage_account_type": "CASH",
            "trade_permissions": "BUY_AND_SELL",
            "positions": [],
            "positions_value": 0.0,
            "open_orders": 1,
            "open_order_rows": [{
                "order_id": "browser-check-open-1", "client_order_id": "browser-check-client-1",
                "symbol": "AAPL", "asset_class": "stock", "side": "buy", "order_type": "limit",
                "status": "new", "quantity": 1.0, "limit_price": 190.0,
                "created_at": "2026-12-23T12:00:00Z",
            }],
            "fills": [{
                "fill_id": "browser-check-fill-1", "order_id": "browser-check-order-2",
                "symbol": "MSFT", "asset_class": "stock", "side": "buy", "quantity": 1.0,
                "price": 400.0, "status": "filled", "ts": "2026-12-23T11:00:05Z",
            }],
        }

    def test_connection(self) -> dict:
        return self.account_snapshot()


def main() -> int:
    temp_root = Path(os.environ.get("BROWSER_CHECK_TMP") or (ROOT / ".browser-check-tmp")).resolve()
    temp_root.mkdir(parents=True, exist_ok=True)
    token = os.environ.get("BROWSER_CHECK_TOKEN") or secrets.token_urlsafe(18)
    settings = replace(
        Settings(),
        data_dir=temp_root / "data",
        report_dir=temp_root / "reports",
        symbols=("BTC/USDT",),
        paper_account_id="browser-check-paper",
        admin_token=token,
    )
    settings.ensure_dirs()
    db = Database(temp_root / "browser-check.duckdb")
    server = create_server(
        settings,
        host="127.0.0.1",
        port=0,
        db=db,
        quiet=True,
        providers=FakeProviders(),
        admin_token=token,
        gateway=CheckLiveGateway(),
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    print(json.dumps({"url": base, "token": token}), flush=True)
    try:
        # Stay alive while the parent keeps stdin open; exit when stdin closes.
        for _ in sys.stdin:
            pass
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        try:
            server.shutdown()
            server.server_close()
        finally:
            thread.join(timeout=3)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
