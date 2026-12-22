"""CLI smoke tests and daily-pipeline orchestration tests (offline)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from crypto_desk.cli import main
from crypto_desk.config import Settings
from crypto_desk.db import Database
from crypto_desk.pipeline import daily_research_pipeline, next_run_utc_ms
from crypto_desk.utils import parse_utc_ms


def test_next_run_utc_ms_rolls_to_next_day():
    now = parse_utc_ms("2026-12-22T05:30:00Z")
    assert next_run_utc_ms(now, "06:00") == parse_utc_ms("2026-12-22T06:00:00Z")
    exact = parse_utc_ms("2026-12-22T06:00:00Z")
    assert next_run_utc_ms(exact, "06:00") == parse_utc_ms("2026-12-23T06:00:00Z")
    assert next_run_utc_ms(parse_utc_ms("2026-12-22T23:59:00Z"), "00:00") == parse_utc_ms("2026-12-23T00:00:00Z")
    for bad in ["25:00", "6", "ab:cd", "12:60"]:
        try:
            next_run_utc_ms(now, bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad}")


def test_cli_offline_commands(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    report_dir = tmp_path / "reports"
    monkeypatch.setenv("DESK_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DESK_REPORT_DIR", str(report_dir))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    assert main(["init"]) == 0
    out = capsys.readouterr().out
    assert "Database ready" in out and "Paper account" in out and "No API keys" in out
    assert (data_dir / "desk.duckdb").exists()

    assert main(["strategies", "generate", "--templates", "ma_cross", "--max-candidates", "2"]) == 0
    out = capsys.readouterr().out
    assert "Candidates generated: 2" in out
    assert main(["strategies", "list", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "ma_cross" in out and "more (use --limit)" in out

    assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "Strategies: candidate=2" in out
    assert "Experiments: generation=1" in out
    assert "Paper account:" in out and "halted=False" in out

    assert main(["anomalies", "list"]) == 0
    assert "No anomalies stored" in capsys.readouterr().out
    assert main(["news", "list"]) == 0
    assert "No news articles stored" in capsys.readouterr().out
    assert main(["data", "quality"]) == 0
    assert "No data-quality checks" in capsys.readouterr().out

    assert main(["paper", "status"]) == 0
    out = capsys.readouterr().out
    assert "Paper account: paper-main" in out and "Positions: none" in out
    assert "Realized paper lots: 0" in out

    assert main(["notify", "test"]) == 0
    out = capsys.readouterr().out
    assert "channel=dry_run status=dry_run" in out
    assert "TELEGRAM_BOT_TOKEN" in out

    assert main(["report", "daily", "--notify"]) == 0
    out = capsys.readouterr().out
    assert "Daily report:" in out and "Notification: channel=dry_run status=dry_run" in out
    reports = list(report_dir.glob("daily_*.md"))
    assert len(reports) == 1
    assert "No real orders" in reports[0].read_text(encoding="utf-8")

    assert main(["backtest", "run", "--strategy-id", "does_not_exist"]) == 1
    err = capsys.readouterr().err
    assert "ERROR: KeyError" in err


def test_cli_daily_skips_network_and_still_reports(tmp_path, monkeypatch, capsys):
    data_dir = tmp_path / "data"
    report_dir = tmp_path / "reports"
    monkeypatch.setenv("DESK_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DESK_REPORT_DIR", str(report_dir))
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert main(["daily", "--skip-fetch", "--skip-news", "--skip-paper", "--max-candidates", "2"]) == 0
    out = capsys.readouterr().out
    assert "DAILY RUN SUMMARY" in out
    assert "No strategy passed training eligibility" in out
    assert "Telegram: channel=dry_run status=dry_run" in out
    assert list(report_dir.glob("daily_*.md"))
    db = Database(data_dir / "desk.duckdb")
    try:
        assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'generation'")) == 1
        assert int(db.scalar("SELECT COUNT(*) FROM experiments WHERE kind = 'research_run'")) == 1
        assert int(db.scalar("SELECT COUNT(*) FROM notifications WHERE event_type = 'daily_report' AND status = 'dry_run'")) == 1
        assert int(db.scalar("SELECT COUNT(*) FROM report_runs")) == 1
    finally:
        db.close()


class _FakeNotifier:
    def __init__(self):
        self.calls = []

    def send(self, *, event_type, message, meta=None):
        self.calls.append({"event_type": event_type, "message": message, "meta": meta})
        return {"status": "dry_run", "channel": "dry_run", "event_type": event_type}


def test_daily_pipeline_order_and_partial_failure_handling(tmp_path, monkeypatch):
    import crypto_desk.pipeline as pipeline

    calls = []
    settings = Settings(data_dir=tmp_path / "data", report_dir=tmp_path / "reports", symbols=("BTC/USDT",))
    db = Database(tmp_path / "pipeline.duckdb")

    def fake_fetch(settings_, db_, **kwargs):
        calls.append("fetch")
        return {"candles": {"BTC/USDT": 5}, "funding": {"BTC/USDT:USDT": 3}, "tickers": {"BTC/USDT": {}}, "errors": []}

    def fake_anomalies(settings_, db_, **kwargs):
        calls.append("anomalies")
        return {"total": 2, "volume": {"BTC/USDT": 1}, "funding": {"BTC/USDT:USDT": 1}, "skipped": []}

    def fake_news(settings_, db_, **kwargs):
        calls.append("news")
        raise RuntimeError("all feeds down")

    def fake_research(settings_, db_, **kwargs):
        calls.append("research")
        kwargs["progress"]("fake research progress")
        return {"summary": {"n_candidates": 0, "n_validations": 0, "n_passed": 0, "symbols_skipped": 1}, "validations": [], "errors": [], "generation": {}}

    class FakeTrader:
        def __init__(self, settings_, db_, **kwargs):
            calls.append("paper_init")

        def step(self, **kwargs):
            calls.append("paper")
            return {"status": "ok", "equity": 10000.0, "fills": [], "halted": False, "positions": {}, "errors": [], "ts": 0, "account_id": "paper-main"}

        def close(self):
            calls.append("paper_close")

    monkeypatch.setattr(pipeline, "fetch_market_snapshot", fake_fetch)
    monkeypatch.setattr(pipeline, "detect_all", fake_anomalies)
    monkeypatch.setattr(pipeline, "ingest_news", fake_news)
    monkeypatch.setattr(pipeline, "run_research", fake_research)
    monkeypatch.setattr(pipeline, "PaperTrader", FakeTrader)

    notifier = _FakeNotifier()
    summary = daily_research_pipeline(settings, db, notifier=notifier, progress=lambda m: calls.append("log"))
    assert calls[0] == "log"
    assert [c for c in calls if c != "log"] == ["fetch", "anomalies", "news", "research", "paper_init", "paper", "paper_close"]
    assert "paper_close" in calls
    assert summary["fetch"]["candles"]["BTC/USDT"] == 5
    assert summary["anomalies"]["total"] == 2
    assert any(e["step"] == "news" and "all feeds down" in e["error"] for e in summary["errors"])
    assert summary["research"]["summary"]["n_validations"] == 0
    assert Path(summary["report"]["path"]).exists()
    assert len(notifier.calls) == 1
    assert notifier.calls[0]["event_type"] == "daily_report"
    assert "No real orders" in notifier.calls[0]["message"]
    assert summary["notification"]["status"] == "dry_run"

    # Skipping data steps must not call the network functions, but still writes a report.
    calls.clear()
    notifier.calls.clear()
    summary2 = daily_research_pipeline(
        settings, db, notifier=notifier, skip_fetch=True, skip_news=True, skip_paper=True, progress=lambda m: None
    )
    assert "fetch" not in calls and "news" not in calls and "paper" not in calls
    assert summary2["fetch"] == {"skipped": True}
    assert summary2["news"] == {"skipped": True}
    assert summary2["paper"] == {"skipped": True}
    assert len(notifier.calls) == 1 and Path(summary2["report"]["path"]).exists()
    db.close()
