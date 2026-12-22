"""News/sentiment tests: lexicon behavior, feed parsing, causal buckets, idempotency."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from crypto_desk.config import Settings
from crypto_desk.news.feeds import Article, parse_feed, strip_html
from crypto_desk.news.service import HOUR_MS, ingest_news, news_summary, recent_news
from crypto_desk.news.sentiment import analyze_sentiment


def test_sentiment_positive_negative_neutral_and_traceable_terms():
    pos = analyze_sentiment("Bitcoin surges as ETF approval brings record inflows")
    assert pos.label == "positive" and pos.score > 0.6
    assert pos.pos_terms >= 3 and pos.neg_terms == 0
    assert any(term.startswith("surges:+") for term in pos.matched_terms)

    neg = analyze_sentiment("Exchange hack and fraud fears trigger selloff")
    assert neg.label == "negative" and neg.score < -0.9
    assert neg.neg_terms >= 3

    neutral = analyze_sentiment("Bitcoin trades sideways ahead of the meeting")
    assert neutral.label == "neutral" and neutral.score == 0.0
    assert neutral.pos_terms == 0 and neutral.neg_terms == 0


def test_sentiment_negation_and_title_weight():
    plain = analyze_sentiment("Bitcoin rallies")
    negated = analyze_sentiment("Bitcoin does not rally")
    assert plain.score > 0.6 and negated.score < -0.6
    assert plain.score == pytest.approx(0.716298, abs=1e-6)
    # Headline has weight 2, summary weight 1.
    mixed = analyze_sentiment("Bitcoin rallies", "Analysts warn of a hack")
    assert mixed.score > 0
    assert mixed.pos_terms == 1 and mixed.neg_terms == 1
    # Negation scope is local to the sentence and the two preceding tokens.
    local = analyze_sentiment("Bitcoin does not rally after upgrade")
    assert local.pos_terms == 1 and local.neg_terms == 1


def test_strip_html_and_parse_rss_with_duplicate_and_entities():
    published = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    expected_ms = int(published.timestamp() * 1000)
    rss = f"""<?xml version="1.0"?>
    <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel><title>Test</title>
        <item>
          <title>Bitcoin &amp; Ether surge</title>
          <link>https://example.com/a</link>
          <description><![CDATA[<p>ETF <b>approval</b> boosts demand.</p>]]></description>
          <pubDate>Mon, 21 Dec 2026 12:00:00 GMT</pubDate>
        </item>
        <item>
          <title>Bitcoin &amp; Ether surge</title>
          <link>https://example.com/a</link>
          <description>duplicate</description>
        </item>
        <item>
          <title>Missing link item</title>
          <description>no url</description>
        </item>
        <item>
          <title>Second &amp; article</title>
          <link>https://example.com/b</link>
          <content:encoded><![CDATA[<div>Longer <i>content</i> here.</div>]]></content:encoded>
          <dc:date xmlns:dc="http://purl.org/dc/elements/1.1/">2026-12-21T13:30:00Z</dc:date>
        </item>
      </channel>
    </rss>"""
    articles = parse_feed(rss, source="testfeed", fetched_at=1_800_000_000_000)
    assert len(articles) == 2
    first, second = articles
    assert first.title == "Bitcoin & Ether surge"
    assert first.url == "https://example.com/a"
    assert first.summary == "ETF approval boosts demand."
    assert first.published_at == expected_ms
    assert first.fetched_at == 1_800_000_000_000
    assert second.summary == "Longer content here."
    assert second.published_at == int(datetime(2026, 12, 21, 13, 30, tzinfo=timezone.utc).timestamp() * 1000)


def test_parse_atom_and_bad_xml():
    atom = """<feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <title>Solana upgrade goes live</title>
        <link rel="alternate" href="https://example.com/atom1"/>
        <summary>Developers report a successful launch.</summary>
        <updated>2026-12-21T14:00:00Z</updated>
      </entry></feed>"""
    articles = parse_feed(atom, source="atomfeed", fetched_at=123)
    assert len(articles) == 1
    a = articles[0]
    assert a.url == "https://example.com/atom1"
    assert a.title == "Solana upgrade goes live"
    assert a.fetched_at == 123 and a.published_at > 1_700_000_000_000
    with pytest.raises(ValueError, match="Invalid feed XML"):
        parse_feed(b"<rss><broken>", source="bad", fetched_at=123)
    assert strip_html(" a <b>bold</b>   move &amp; more ") == "a bold move & more"


def test_news_ingestion_is_idempotent_causal_and_keeps_first_fetch_time(db):
    t0 = 1_797_900_000_000  # anchored on a whole hour boundary
    t0 = (t0 // HOUR_MS) * HOUR_MS
    calls = {"n": 0}

    def loader(source: str, url: str, fetched_at: int):
        if source == "feed_a":
            return [
                Article(
                    source="feed_a",
                    title="Bitcoin surges on ETF approval",
                    url="https://a/1",
                    summary="Strong inflows continue.",
                    published_at=fetched_at - 48 * HOUR_MS,  # old event, fetched now
                    fetched_at=fetched_at,
                )
            ]
        if source == "feed_b":
            raise OSError("feed unavailable")
        calls["n"] += 1
        items = [
            Article("feed_c", "Exchange hack triggers selloff", "https://c/1", "Fraud fears.", fetched_at - HOUR_MS, fetched_at),
            Article("feed_c", "Bitcoin trades sideways", "https://c/2", "No clear direction.", fetched_at, fetched_at),
        ]
        if calls["n"] == 2:
            items.append(
                Article("feed_c", "New article later", "https://c/3", "Optimism grows.", fetched_at, fetched_at)
            )
        return items

    settings = Settings(
        news_feeds=(("feed_a", "https://a/rss"), ("feed_b", "https://b/rss"), ("feed_c", "https://c/rss"))
    )
    first = ingest_news(settings, db, now_ms=t0, loader=loader)
    assert first["new_articles"] == 3
    assert first["buckets"] == 1
    assert len(first["errors"]) == 1 and first["errors"][0]["source"] == "feed_b"
    assert int(db.scalar("SELECT COUNT(*) FROM news_articles")) == 3

    row = db.query("SELECT * FROM news_articles WHERE article_id = (SELECT article_id FROM news_articles WHERE url = 'https://a/1')").iloc[0]
    assert row["fetched_at"] == t0
    assert row["published_at"] == t0 - 48 * HOUR_MS
    bucket = db.query("SELECT * FROM sentiment_buckets").iloc[0]
    # Old article was unusable until fetched: bucket is t0, not two days ago.
    assert int(bucket["bucket_ts"]) == t0
    assert int(bucket["bucket_end_ts"]) == t0 + HOUR_MS
    assert int(bucket["n_articles"]) == 3
    assert 0 < int(bucket["positive"]) + int(bucket["negative"]) + int(bucket["neutral"]) == 3

    second = ingest_news(settings, db, now_ms=t0 + 2 * HOUR_MS, loader=loader)
    assert second["new_articles"] == 1
    assert int(db.scalar("SELECT COUNT(*) FROM news_articles")) == 4
    # Existing rows keep their original fetched_at; the new late article gets its own bucket.
    assert int(db.scalar("SELECT fetched_at FROM news_articles WHERE url = 'https://a/1'")) == t0
    buckets = db.query("SELECT * FROM sentiment_buckets ORDER BY bucket_ts").to_dict(orient="records")
    assert len(buckets) == 2
    assert buckets[0]["bucket_ts"] == t0 and buckets[0]["n_articles"] == 3
    assert buckets[1]["bucket_ts"] == t0 + 2 * HOUR_MS and buckets[1]["n_articles"] == 1

    # Published-time window spans the old event (48h before t0) through the new article.
    summary = news_summary(db, since_ms=t0 - 72 * HOUR_MS, until_ms=t0 + 3 * HOUR_MS)
    assert summary["n_articles"] == 4
    assert summary["positive"] + summary["negative"] + summary["neutral"] == 4
    assert len(recent_news(db, limit=2)) == 2

    runs = db.query("SELECT source, status, rows FROM ingestion_runs WHERE component = 'news' ORDER BY started_at")
    assert set(runs["status"]) == {"ok", "error"}
