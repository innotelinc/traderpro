"""Public RSS/Atom parsing with only the standard library."""

from __future__ import annotations

import html
import re
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
USER_AGENT = "crypto-research-desk/0.1 (personal research; public RSS reader)"


@dataclass(frozen=True)
class Article:
    source: str
    title: str
    url: str
    summary: str
    published_at: int
    fetched_at: int


def strip_html(text: str | None, limit: int = 1200) -> str:
    if not text:
        return ""
    cleaned = html.unescape(html.unescape(_TAG_RE.sub(" ", text)))
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    return cleaned[:limit]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _parse_date(text: str | None, fallback_ms: int) -> int:
    if not text:
        return fallback_ms
    raw = text.strip()
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return fallback_ms
    if dt is None:
        return fallback_ms
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def parse_feed(payload: bytes | str, *, source: str, fetched_at: int) -> list[Article]:
    """Parse an RSS 2.0 or Atom document into articles. Bad XML raises ValueError."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid feed XML from {source}: {exc}") from exc
    items = [el for el in root.iter() if _local(el.tag) in {"item", "entry"}]
    articles: list[Article] = []
    seen: set[str] = set()
    for item in items:
        fields: dict[str, str] = {}
        link_attr = ""
        for child in list(item):
            name = _local(child.tag)
            if name == "link" and child.attrib.get("href"):
                link_attr = child.attrib.get("href", "")
            text = "".join(child.itertext()).strip()
            if name not in fields and text:
                fields[name] = text
            elif name == "link" and link_attr and "link" not in fields:
                fields[name] = link_attr
        if link_attr and ("link" not in fields or not fields["link"]):
            fields["link"] = link_attr
        title = strip_html(fields.get("title"), 500)
        url = (fields.get("link") or "").strip()
        if not title or not url:
            continue
        key = url or title.lower()
        if key in seen:
            continue
        seen.add(key)
        raw_summary = fields.get("description") or fields.get("summary") or fields.get("encoded") or fields.get("content") or ""
        summary = strip_html(raw_summary, 1200)
        raw_date = fields.get("pubdate") or fields.get("published") or fields.get("updated") or fields.get("date")
        published_at = _parse_date(raw_date, fetched_at)
        articles.append(
            Article(
                source=source,
                title=title,
                url=url[:2000],
                summary=summary,
                published_at=published_at,
                fetched_at=fetched_at,
            )
        )
    return articles


def fetch_feed(url: str, *, source: str, fetched_at: int, timeout: float = 20.0) -> list[Article]:
    """Download one public feed and parse it. No cookies, logins, or API keys are used."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed public feed URLs
        payload = response.read(5_000_000 + 1)
    if len(payload) > 5_000_000:
        raise ValueError(f"Feed too large: {url}")
    return parse_feed(payload, source=source, fetched_at=fetched_at)
