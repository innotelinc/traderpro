"""Read-only dashboard tests: health, JSON status, HTML, latest report, method allowlist."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from dataclasses import replace

import pytest

from crypto_desk.config import Settings
from crypto_desk.reports.daily import generate_daily_report
from crypto_desk.strategies.generator import generate_and_register
from crypto_desk.strategies.specs import ML_TEMPLATE
from crypto_desk.utils import json_dumps, new_id, utc_now_ms
from crypto_desk.validation.validator import VALIDATION_COLUMNS
from crypto_desk.web import create_server


def _get(url: str, method: str = "GET"):
    request = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.headers.get("Content-Type", ""), response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8")


@pytest.fixture()
def running_server(tmp_path, db):
    settings = replace(
        Settings(), data_dir=tmp_path / "data", report_dir=tmp_path / "reports",
        symbols=("BTC/USDT",), paper_account_id="paper-web",
    )
    settings.ensure_dirs()
    server = create_server(settings, host="127.0.0.1", port=0, db=db, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, settings, db
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_healthz_and_empty_status_and_html(running_server):
    base, settings, db = running_server
    code, ctype, body = _get(f"{base}/healthz")
    assert code == 200 and "application/json" in ctype
    payload = json.loads(body)
    assert payload["status"] == "ok" and payload["service"] == "traderpro"

    code, _, body = _get(f"{base}/api/status")
    assert code == 200
    status = json.loads(body)
    assert status["mode"] == "research_and_paper_only"
    assert "Paper trading is the default" in status["safety"] and "locked" in status["safety"]
    assert status["terminal"]["ui"] == "/"
    assert status["data"]["candles"] == 0
    assert status["validations"] == {"total": 0, "passed": 0, "latest": []}
    assert status["paper"]["exists"] is False
    assert status["latest_report"] is None

    code, ctype, body = _get(f"{base}/")
    assert code == 200 and "text/html" in ctype
    assert "TraderPro Terminal" in body
    assert "/static/terminal-base.js" in body and "/static/app.js" in body

    code, ctype, body = _get(f"{base}/classic")
    assert code == 200 and "text/html" in ctype
    assert "TraderPro crypto research desk" in body
    assert "Paper trading is the default" in body
    assert "No holdout validations recorded yet" in body
    assert "No daily report has been generated yet" in body

    code, ctype, body = _get(f"{base}/static/terminal-base.js")
    assert code == 200 and "javascript" in ctype and "window.TP" in body
    code, ctype, body = _get(f"{base}/static/app.css")
    assert code == 200 and "text/css" in ctype and "--bg" in body

    code, _, body = _get(f"{base}/report")
    assert code == 404 and "no report available" in body
    code, _, body = _get(f"{base}/does-not-exist")
    assert code == 404 and "not found" in body


def test_dashboard_404_and_methods_read_only(running_server):
    base, _, _ = running_server
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        code, _, body = _get(f"{base}/api/status", method=method)
        assert code == 405, method
        assert "read-only" in body


def test_status_and_report_reflect_stored_rule_and_ml_validations(running_server):
    base, settings, db = running_server
    report = generate_daily_report(settings, db)
    assert report["n_sections"] == 8
    code, ctype, body = _get(f"{base}/report")
    assert code == 200 and "text/markdown" in ctype
    assert body == report["markdown"]
    assert "Latest holdout validation per symbol and strategy family" in body

    rule_gen = generate_and_register(settings, db, templates=["ma_cross"], seed=1, max_candidates=1)
    ml_gen = generate_and_register(settings, db, templates=[ML_TEMPLATE], seed=1, max_candidates=1)
    rule_sid = rule_gen["strategy_ids"][0]
    ml_sid = ml_gen["strategy_ids"][0]
    db.execute(
        "UPDATE strategies SET status = 'validated' WHERE strategy_id IN (?, ?)",
        [rule_sid, ml_sid],
    )
    now = utc_now_ms()
    for sid, passed, extra_metrics in (
        (rule_sid, True, {}),
        (ml_sid, False, {"ml_model_id": "ml_test_artifact"}),
    ):
        db.insert_rows(
            "validations", VALIDATION_COLUMNS,
            [{
                "validation_id": new_id("val"), "experiment_id": new_id("exp"),
                "strategy_id": sid, "symbol": "BTC/USDT", "exchange": "okx", "timeframe": "1h",
                "split_ts": 1, "train_start_ts": 1, "train_end_ts": 2, "holdout_start_ts": 3,
                "holdout_end_ts": 4, "n_candidates": 1, "passed": passed,
                "gates_json": json_dumps([]),
                "metrics_json": json_dumps({"holdout": {"total_return": 0.05, "sharpe": 1.2, "max_drawdown": 0.03, "trades_closed": 4, "benchmark_return": 0.01}, **extra_metrics}),
                "selection_json": "{}", "created_at": now + (1 if passed else 0),
            }],
        )
    code, _, body = _get(f"{base}/api/status")
    status = json.loads(body)
    assert status["validations"]["total"] == 2 and status["validations"]["passed"] == 1
    latest = status["validations"]["latest"]
    assert [(v["symbol"], v["family"], v["passed"]) for v in latest] == [
        ("BTC/USDT", "ml", False), ("BTC/USDT", "rule", True)
    ]
    assert latest[0]["ml_model_id"] == "ml_test_artifact"
    assert status["latest_report"]["report_date"] == report["report_date"]

    code, _, html_body = _get(f"{base}/classic")
    assert code == 200
    assert rule_sid in html_body and ml_sid in html_body
    assert "PASS" in html_body and "FAIL" in html_body
    assert "Family" in html_body
    assert "<td>RULE</td>" in html_body and "<td>ML</td>" in html_body
    assert "<pre class=\"report\">" in html_body


def test_terminal_summary_and_live_status(running_server):
    base, _, _ = running_server
    code, _, body = _get(f"{base}/api/terminal/summary")
    assert code == 200
    summary = json.loads(body)
    for key in (
        "mode", "write_access", "paper", "ticket", "latest_scan", "automation",
        "risk", "live", "connections", "watchlist", "validations", "news", "sniper",
    ):
        assert key in summary, key
    assert summary["mode"] == "paper_default_live_gated"
    assert summary["write_access"]["allowed"] is True
    assert summary["live"]["armed"] is False
    assert summary["live"]["submit_unlocked"] is False
    assert summary["automation"]["total"] >= 4
    assert len(summary["watchlist"]) >= 1

    code, _, body = _get(f"{base}/api/terminal/live/status")
    assert code == 200
    live = json.loads(body)["live"]
    assert live["armed"] is False and live["submit_unlocked"] is False
    assert live["unlock_method"] == "checkbox"
    assert "arm_phrase" not in live

    code, _, body = _get(f"{base}/api/terminal/research")
    assert code == 200
    research = json.loads(body)
    assert "migrations" in research and len(research["migrations"]) == 14
