"""Source adapter interface. One adapter per `SourceKind`; each is small and swappable."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from radar.db.models import Source
from radar.enums import SourceKind
from radar.sources.web.fetcher import Fetcher


@dataclass(frozen=True)
class FetchContext:
    fetcher: Fetcher
    js_hosts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class FeedEntry:
    guid: str
    url: str
    title: str
    published_at: datetime | None
    text: str  # plain text from the feed's summary or content
    publisher: str | None = None


@dataclass
class FetchResult:
    """What an adapter found. Exactly one of `text` or `entries` is used, by kind."""

    final_url: str
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None
    text: str | None = None  # page main text
    entries: list[FeedEntry] = field(default_factory=list)


class SourceAdapter(Protocol):
    kinds: frozenset[SourceKind]

    async def fetch(self, source: Source, ctx: FetchContext) -> FetchResult: ...
