"""Safety invariants: public data only, no credentials, no real order code paths."""

from __future__ import annotations

import ast
from pathlib import Path

from crypto_desk.safety import FORBIDDEN_OPERATIONS, PUBLIC_METHODS, PublicMarketClient

SRC = Path(__file__).resolve().parents[1] / "src" / "crypto_desk"


def _python_files():
    return sorted(SRC.rglob("*.py"))


def test_ccxt_is_imported_only_in_safety_boundary():
    importers = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                if any(alias.name == "ccxt" or alias.name.startswith("ccxt.") for alias in node.names):
                    importers.append(path.name)
            elif isinstance(node, ast.ImportFrom):
                if node.module and (node.module == "ccxt" or node.module.startswith("ccxt.")):
                    importers.append(path.name)
    assert importers == ["safety.py"]


def test_no_private_or_order_calls_anywhere_in_source():
    violations = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in FORBIDDEN_OPERATIONS:
                    violations.append(f"{path.relative_to(SRC)}:{node.lineno}:{node.func.attr}")
    assert violations == []


def test_public_client_never_holds_credentials(monkeypatch):
    monkeypatch.setenv("OKX_API_KEY", "should-not-be-read")
    monkeypatch.setenv("OKX_SECRET", "should-not-be-read")
    client = PublicMarketClient("okx")
    try:
        assert client.credential_state() == {
            "apiKey": False,
            "secret": False,
            "password": False,
            "uid": False,
        }
        assert not hasattr(client, "create_order")
        assert not hasattr(client, "fetch_balance")
        assert not hasattr(client, "withdraw")
        for name in PUBLIC_METHODS:
            assert callable(getattr(client, name))
        assert "public_only=True" in repr(client)
    finally:
        client.close()


def test_public_client_rejects_unknown_exchange():
    try:
        PublicMarketClient("not_an_exchange")
    except ValueError as exc:
        assert "Unknown CCXT exchange" in str(exc)
    else:
        raise AssertionError("unknown exchange should fail")
