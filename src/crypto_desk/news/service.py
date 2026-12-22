"""News ingestion, sentiment scoring, hourly buckets, and provenance."""

from __future__ import annotations

from typing import Any, Callable

import pandas as pd

from ..config import Settings
from ..db import Database
from ..utils import stable_hash, utc_now_ms
from .feeds import Article, fetch_feed
from .sentiment import analyze_sentiment

HOUR_MS = 3_600_000
NEWS_COLUMNS = [
    "article_id", "source", "title", "url", "summary", "published_at", "fetched_at",
    "sentiment", "sentiment_label", "pos_terms", "neg_terms",
]
BUCKET_COLUMNS = [
    "bucket_ts", "bucket_end_ts", "n_articles", "mean_sentiment", "positive", "negative", "neutral", "updated_at",
]

FeedLoader = Callable[[str, str, int], list[Article]]


def _default_loader(source: str, url: str, fetched_at: int) -> list[Article]:
    return fetch_feed(url, source=source, fetched_at=fetched_at)


def article_id_for(article: Article) -> str:
    key = article.url or f"{article.source}|{article.title}|{article.published_at}"
    return "news_" + stable_hash(key, 24)


def rebuild_sentiment_buckets(db: Database, *, now_ms: int | None = None) -> int:
    """Aggregate articles into hourly buckets by the time they were actually usable.

    Usable time = max(published_at, first fetched_at). News fetched today about an older
    event is not placed into the past. `bucket_end_ts` is the earliest time at which the
    whole bucket is known, and is what causal features merge on.
    """
    now = int(now_ms if now_ms is not None else utc_now_ms())
    frame = db.query(
        "SELECT article_id, published_at, fetched_at, sentiment, sentiment_label FROM news_articles"
    )
    rows: list[dict[str, Any]] = []
    if not frame.empty:
        work = frame.copy()
        work["usable_at"] = work[["published_at", "fetched_at"]].max(axis=1).astype("int64")
        work["bucket_ts"] = (work["usable_at"] // HOUR_MS) * HOUR_MS
        for bucket_ts, group in work.groupby("bucket_ts", sort=True):
            labels = group["sentiment_label"].fillna("neutral")
            rows.append(
                {
                    "bucket_ts": int(bucket_ts),
                    "bucket_end_ts": int(bucket_ts) + HOUR_MS,
                    "n_articles": int(len(group)),
                    "mean_sentiment": float(group["sentiment"].astype(float).mean()),
                    "positive": int((labels == "positive").sum()),
                    "negative": int((labels == "negative").sum()),
                    "neutral": int((labels == "neutral").sum()),
                    "updated_at": now,
                }
            )
    with db.session() as con:
        con.execute("DELETE FROM sentiment_buckets")
        if rows:
            frame_out = pd.DataFrame(rows, columns=BUCKET_COLUMNS)
            con.register("_bucket_frame", frame_out)
            con.execute(
                f"INSERT INTO sentiment_buckets ({', '.join(BUCKET_COLUMNS)}) "
                f"SELECT {', '.join(BUCKET_COLUMNS)} FROM _bucket_frame"
            )
            con.unregister("_bucket_frame")
    return len(rows)


def ingest_news(
    settings: Settings,
    db: Database,
    *,
    feeds: tuple[tuple[str, str], ...] | None = None,
    now_ms: int | None = None,
    loader: FeedLoader | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Fetch public feeds, store new articles once, and rebuild sentiment buckets."""
    now = int(now_ms if now_ms is not None else utc_now_ms())
    feeds = tuple(feeds or settings.news_feeds)
    load: FeedLoader = loader or _default_loader
    summary: dict[str, Any] = {"feeds": {}, "new_articles": 0, "fetched_articles": 0, "errors": []}
    for source, url in feeds:
        started = utc_now_ms()
        before = int(db.scalar("SELECT COUNT(*) FROM news_articles"))
        try:
            articles = load(source, url, now)
            rows: list[dict[str, Any]] = []
            for article in articles:
                result = analyze_sentiment(article.title, article.summary)
                rows.append(
                    {
                        "article_id": article_id_for(article),
                        "source": article.source,
                        "title": article.title,
                        "url": article.url,
                        "summary": article.summary,
                        "published_at": int(article.published_at),
                        "fetched_at": int(article.fetched_at),
                        "sentiment": result.score,
                        "sentiment_label": result.label,
                        "pos_terms": result.pos_terms,
                        "neg_terms": result.neg_terms,
                    }
                )
            db.insert_ignore_rows("news_articles", NEWS_COLUMNS, rows)
            after = int(db.scalar("SELECT COUNT(*) FROM news_articles"))
            added = after - before
            summary["feeds"][source] = {"fetched": len(rows), "inserted": added, "url": url}
            summary["new_articles"] += added
            summary["fetched_articles"] += len(rows)
            db.log_ingestion(
                component="news",
                source=source,
                status="ok",
                started_at=started,
                rows=added,
                details={"url": url, "fetched": len(rows), "inserted": added},
            )
        except Exception as exc:  # noqa: BLE001 - one bad feed must not stop the rest
            err = f"{type(exc).__name__}: {exc}"
            summary["feeds"][source] = {"fetched": 0, "inserted": 0, "url": url, "error": err}
            summary["errors"].append({"source": source, "url": url, "error": err})
            db.log_ingestion(
                component="news", source=source, status="error", started_at=started, rows=0, error=err
            )
    summary["buckets"] = rebuild_sentiment_buckets(db, now_ms=now)
    return summary


def recent_news(db: Database, *, limit: int = 10, since_ms: int | None = None, until_ms: int | None = None) -> pd.DataFrame:
    clauses = []
    params: list[Any] = []
    if since_ms is not None:
        clauses.append("published_at >= ?")
        params.append(int(since_ms))
    if until_ms is not None:
        clauses.append("published_at <= ?")
        params.append(int(until_ms))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(int(limit))
    return db.query(
        f"SELECT * FROM news_articles{where} ORDER BY published_at DESC, article_id LIMIT ?", params
    )


def news_summary(db: Database, *, since_ms: int | None = None, until_ms: int | None = None) -> dict[str, Any]:
    clauses = []
    params: list[Any] = []
    if since_ms is not None:
        clauses.append("published_at >= ?")
        params.append(int(since_ms))
    if until_ms is not None:
        clauses.append("published_at <= ?")
        params.append(int(until_ms))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    row = db.query(
        f"""
        SELECT COUNT(*) AS n,
               AVG(sentiment) AS mean_sentiment,
               SUM(CASE WHEN sentiment_label = 'positive' THEN 1 ELSE 0 END) AS positive,
               SUM(CASE WHEN sentiment_label = 'negative' THEN 1 ELSE 0 END) AS negative,
               SUM(CASE WHEN sentiment_label = 'neutral'  THEN 1 ELSE 0 END) AS neutral
        FROM news_articles{where}
        """,
        params,
    ).iloc[0]
    def _count(value: Any) -> int:
        return 0 if value is None or pd.isna(value) else int(value)

    n = _count(row["n"])
    return {
        "n_articles": n,
        "mean_sentiment": float(row["mean_sentiment"]) if n and pd.notna(row["mean_sentiment"]) else None,
        "positive": _count(row["positive"]),
        "negative": _count(row["negative"]),
        "neutral": _count(row["neutral"]),
    }


__all__ = [
    "BUCKET_COLUMNS",
    "NEWS_COLUMNS",
    "article_id_for",
    "ingest_news",
    "news_summary",
    "rebuild_sentiment_buckets",
    "recent_news",
]
