"""RSS and Atom feeds, including Google News RSS searches."""

from __future__ import annotations

import calendar
import hashlib
import time
from datetime import UTC, datetime
from typing import Any

import feedparser

from radar.db.models import Source
from radar.enums import SourceKind
from radar.sources.base import FeedEntry, FetchContext, FetchResult
from radar.sources.text import html_fragment_to_text
from radar.sources.web.fetcher import FetchError, FetchErrorKind

FEED_ACCEPT = "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/xml;q=0.8"


class FeedAdapter:
    kinds = frozenset({SourceKind.FEED, SourceKind.NEWS})

    async def fetch(self, source: Source, ctx: FetchContext) -> FetchResult:
        response = await ctx.fetcher.get(
            source.url, etag=source.etag, last_modified=source.last_modified, accept=FEED_ACCEPT
        )
        result = FetchResult(
            final_url=response.url,
            etag=response.headers.get("etag") or source.etag,
            last_modified=response.headers.get("last-modified") or source.last_modified,
        )
        if response.not_modified:
            result.not_modified = True
            return result
        result.entries = parse_feed(response.body)
        return result


def parse_feed(body: bytes) -> list[FeedEntry]:
    """Entries of an RSS or Atom document, newest first as the feed lists them.

    Raises FetchError(INVALID) when the body is not a feed (for example an HTML page).
    """
    parsed: Any = feedparser.parse(body)
    is_feed = bool(parsed.get("version")) or bool(parsed.entries)
    if not is_feed:
        raise FetchError(FetchErrorKind.INVALID, "not an RSS or Atom feed")

    entries: list[FeedEntry] = []
    seen: set[str] = set()
    for item in parsed.entries:
        url = str(item.get("link") or "").strip()
        title = html_fragment_to_text(str(item.get("title") or ""))
        published = _entry_time(item)
        guid = str(item.get("id") or url or "").strip()
        if not guid:
            basis = f"{title}|{published.isoformat() if published else ''}"
            guid = "sha256:" + hashlib.sha256(basis.encode()).hexdigest()
        if guid in seen:
            continue
        seen.add(guid)
        entries.append(
            FeedEntry(
                guid=guid,
                url=url,
                title=title,
                published_at=published,
                text=_entry_text(item),
                publisher=_publisher(item),
            )
        )
    return entries


def _entry_time(item: Any) -> datetime | None:
    struct: time.struct_time | None = item.get("published_parsed") or item.get("updated_parsed")
    if struct is None:
        return None
    # feedparser normalizes to UTC; timegm reads the struct as UTC.
    return datetime.fromtimestamp(calendar.timegm(struct), tz=UTC)


def _entry_text(item: Any) -> str:
    """The longest of the item's content blocks and summary, as plain text."""
    candidates = [str(c.get("value") or "") for c in item.get("content") or []]
    candidates.append(str(item.get("summary") or ""))
    texts = [html_fragment_to_text(c) for c in candidates if c]
    return max(texts, key=len, default="")


def _publisher(item: Any) -> str | None:
    """The publisher of a Google News item (its <source> element), when present."""
    source = item.get("source")
    if isinstance(source, dict):
        title = source.get("title")
        return str(title) if title else None
    return None
