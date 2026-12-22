"""Telegram notifier tests: dry-run outbox, payload, failures, truncation, no secret leaks."""

from __future__ import annotations

import json

from crypto_desk.notify.telegram import (
    MAX_MESSAGE_LEN,
    TelegramNotifier,
    format_report_notification,
    truncate_message,
)


def test_unconfigured_notifier_is_dry_run_and_persists_outbox(db, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    notifier = TelegramNotifier(db)
    assert notifier.configured is False
    result = notifier.send(event_type="unit_test", message="hello desk", meta={"k": "v"})
    assert result["channel"] == "dry_run" and result["status"] == "dry_run" and result["error"] is None
    row = db.query("SELECT * FROM notifications").iloc[0]
    assert row["notification_id"] == result["notification_id"]
    assert row["event_type"] == "unit_test" and row["message"] == "hello desk"
    assert row["channel"] == "dry_run" and row["status"] == "dry_run"
    assert json.loads(row["meta_json"]) == {"k": "v"}


def test_configured_notifier_sends_payload_and_never_stores_token(db):
    calls = []

    def transport(url, payload, timeout):
        calls.append({"url": url, "payload": payload, "timeout": timeout})
        return 200, {"ok": True, "result": {"message_id": 42}}

    token = "123456:SUPER-SECRET-TOKEN"
    notifier = TelegramNotifier(db, token=token, chat_id="98765", timeout=7.5, transport=transport)
    result = notifier.send(event_type="paper_fill", message="BUY 1 BTC @ 100", meta={"x": 1})
    assert result["channel"] == "telegram" and result["status"] == "sent" and result["error"] is None
    assert len(calls) == 1
    assert calls[0]["url"] == f"https://api.telegram.org/bot{token}/sendMessage"
    assert calls[0]["payload"] == {"chat_id": "98765", "text": "BUY 1 BTC @ 100", "disable_web_page_preview": True}
    assert calls[0]["timeout"] == 7.5
    row = db.query("SELECT * FROM notifications").iloc[0]
    assert row["channel"] == "telegram" and row["status"] == "sent" and row["error"] is None
    # The token must not appear anywhere in stored notification fields.
    for value in row.to_dict().values():
        assert token not in str(value)
    assert token not in json.dumps(result)


def test_failed_delivery_is_recorded_without_leaking_secret(db):
    token = "999:SECRET-TOKEN-VALUE"

    def transport_500(url, payload, timeout):
        return 500, {"ok": False, "description": "internal"}

    failed = TelegramNotifier(db, token=token, chat_id="1", transport=transport_500).send(
        event_type="test", message="will fail"
    )
    assert failed["channel"] == "telegram" and failed["status"] == "failed"
    assert "500" in (failed["error"] or "")
    assert token not in json.dumps(failed)

    def transport_boom(url, payload, timeout):
        raise OSError(f"connection reset while posting {url}")

    boom = TelegramNotifier(db, token=token, chat_id="1", transport=transport_boom).send(
        event_type="test", message="will raise"
    )
    assert boom["status"] == "failed" and boom["error"] == "Telegram request failed: OSError"
    assert token not in json.dumps(boom)

    json_error = TelegramNotifier(
        db, token=token, chat_id="1", transport=lambda u, p, t: (200, {"ok": False, "description": "chat not found"})
    ).send(event_type="test", message="api error")
    assert json_error["status"] == "failed" and "chat not found" in json_error["error"]
    rows = db.query("SELECT * FROM notifications ORDER BY created_at").to_dict(orient="records")
    assert [r["status"] for r in rows] == ["failed", "failed", "failed"]
    for row in rows:
        assert token not in json.dumps(row)


def test_env_credentials_are_read_only_from_telegram_variables(db, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "env-chat")
    calls = []
    notifier = TelegramNotifier(db, transport=lambda url, payload, timeout: (calls.append((url, payload)) or (200, {"ok": True})))
    assert notifier.configured is True
    res = notifier.send(event_type="test", message="env message")
    assert res["status"] == "sent"
    assert calls[0][1]["chat_id"] == "env-chat"


def test_truncation_and_daily_report_message():
    long = "x" * 5000
    short = truncate_message(long, 4000)
    assert len(short) == 4000 and short.endswith("...[truncated]")
    assert truncate_message("ok") == "ok"

    report = "## Section\n" + ("line of report\n" * 600)
    msg = format_report_notification("2026-12-22", report, "reports/daily_2026-12-22.md")
    assert len(msg) <= MAX_MESSAGE_LEN
    assert "Daily crypto research report: 2026-12-22" in msg
    assert "No real orders" in msg
    assert "reports/daily_2026-12-22.md" in msg
    assert "truncated" in msg
    small = format_report_notification("2026-12-22", "short report", "reports/x.md")
    assert small.endswith("reports/x.md") and "short report" in small
