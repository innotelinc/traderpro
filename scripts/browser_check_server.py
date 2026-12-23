"""Offline check server for scripts/browser_check.mjs.

Starts the real terminal server with deterministic fake providers, a temporary DuckDB file,
and a local-only admin token. Prints one JSON line with the base URL and test token.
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
from crypto_desk.web import create_server  # noqa: E402
from terminal_fakes import FakeProviders  # noqa: E402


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
