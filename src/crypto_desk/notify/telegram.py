"""Telegram notifier. Messages are queued in DuckDB; with no credentials they stay dry-run.

Only TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are read from the environment. The token is
never stored in the database, printed, or included in error strings.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable

from ..db import Database
from ..utils import json_dumps, new_id, utc_now_ms

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LEN = 4000

Transport = Callable[[str, dict[str, Any], float], tuple[int, dict[str, Any]]]
NOTIFICATION_COLUMNS = [
    "notification_id", "created_at", "channel", "event_type", "message", "status", "error", "meta_json",
]


def truncate_message(text: str, limit: int = MAX_MESSAGE_LEN) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    marker = "\n...[truncated]"
    return text[: max(0, limit - len(marker))].rstrip() + marker


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": "crypto-research-desk/0.1"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed Telegram API host
        raw = response.read(1_000_000).decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            parsed = {"ok": False, "description": "non-JSON response"}
        return int(response.status), parsed if isinstance(parsed, dict) else {"ok": False}


class TelegramNotifier:
    """Send short messages to one Telegram chat, or record them locally in dry-run mode."""

    def __init__(
        self,
        db: Database,
        *,
        token: str | None = None,
        chat_id: str | None = None,
        timeout: float = 10.0,
        transport: Transport | None = None,
    ) -> None:
        self.db = db
        self.token = (token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
        self.timeout = float(timeout)
        self._transport = transport or _post_json

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _record(
        self, notification_id: str, created_at: int, channel: str, event_type: str,
        message: str, status: str, error: str | None, meta: Any,
    ) -> None:
        self.db.insert_rows(
            "notifications",
            NOTIFICATION_COLUMNS,
            [
                {
                    "notification_id": notification_id,
                    "created_at": created_at,
                    "channel": channel,
                    "event_type": event_type,
                    "message": message,
                    "status": status,
                    "error": error,
                    "meta_json": json_dumps(meta or {}),
                }
            ],
        )

    def send(self, *, event_type: str, message: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        notification_id = new_id("ntf")
        created_at = utc_now_ms()
        text = truncate_message(message, MAX_MESSAGE_LEN)
        result: dict[str, Any] = {
            "notification_id": notification_id,
            "event_type": event_type,
            "channel": "dry_run",
            "status": "dry_run",
            "error": None,
        }
        if not self.configured:
            # No credentials: keep the message in the local outbox. This is the default.
            self._record(notification_id, created_at, "dry_run", event_type, text, "dry_run", None, meta)
            return result

        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "disable_web_page_preview": True,
        }
        url = f"{TELEGRAM_API_BASE}/bot{self.token}/sendMessage"
        channel = "telegram"
        status = "failed"
        error: str | None = None
        try:
            http_status, body = self._transport(url, payload, self.timeout)
            if 200 <= int(http_status) < 300 and bool(body.get("ok")):
                status = "sent"
            elif 200 <= int(http_status) < 300:
                status = "failed"
                desc = str(body.get("description") or "API returned ok=false")
                error = f"Telegram API error: {desc[:200]}"
            else:
                error = f"Telegram API HTTP {int(http_status)}"
        except urllib.error.HTTPError as exc:
            error = f"Telegram API HTTP {int(exc.code)}"
        except urllib.error.URLError as exc:
            error = f"Telegram network error: {type(exc.reason).__name__ if exc.reason else 'URLError'}"
        except Exception as exc:  # noqa: BLE001 - never leak the request URL/token in errors
            error = f"Telegram request failed: {type(exc).__name__}"

        self._record(notification_id, created_at, channel, event_type, text, status, error, meta)
        result.update({"channel": channel, "status": status, "error": error})
        return result


def format_report_notification(
    report_date: str, report_text: str, report_path: str, *, limit: int = MAX_MESSAGE_LEN
) -> str:
    """Build a bounded Telegram message for a daily report."""
    header = f"Daily crypto research report: {report_date}\nResearch and paper trading only. No real orders.\n\n"
    footer = f"\n\nFull report saved at: {report_path}"
    budget = limit - len(header) - len(footer)
    body = report_text
    if len(body) > budget:
        marker = "\n...[truncated; open the saved report for all sections]"
        body = body[: max(0, budget - len(marker))].rstrip() + marker
    return header + body + footer


class TelegramNotifierFast:
    """Wrapper used only by the continuous paper loop."""

    def __init__(self, db: Database, *, token: str | None = None, chat_id: str | None = None, timeout: float = 10.0, transport: Transport | None = None) -> None:
        self._notifier = TelegramNotifier(db, token=token, chat_id=chat_id, timeout=timeout, transport=transport)

    @property
    def configured(self) -> bool:
        return self._notifier.configured

    def send(self, *, event_type: str, message: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._notifier.send(event_type=event_type, message=message, meta=meta)

