"""HTML pages (changelogs without feeds, pricing, homepages, partner lists): main text only.

Pricing pages are fetched the same way; their structured extraction happens in detect.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from radar.db.models import Source
from radar.enums import SourceKind
from radar.sources.base import FetchContext, FetchResult
from radar.sources.text import extract_main_text
from radar.sources.web.fetcher import FetchError, FetchErrorKind

PAGE_ACCEPT = "text/html, application/xhtml+xml;q=0.9, */*;q=0.5"
NEEDS_JS = (
    "no readable text on the page; it may need JavaScript. "
    "Add the host to fetch.js_hosts in config.yaml"
)


class PageAdapter:
    kinds = frozenset({SourceKind.PAGE, SourceKind.PRICING})

    async def fetch(self, source: Source, ctx: FetchContext) -> FetchResult:
        host = (urlsplit(source.url).hostname or "").lower()
        if host in ctx.js_hosts:
            raise FetchError(
                FetchErrorKind.INVALID,
                "JavaScript rendering (fetch.js_hosts) is not available yet in this version",
            )
        response = await ctx.fetcher.get(
            source.url, etag=source.etag, last_modified=source.last_modified, accept=PAGE_ACCEPT
        )
        result = FetchResult(
            final_url=response.url,
            etag=response.headers.get("etag") or source.etag,
            last_modified=response.headers.get("last-modified") or source.last_modified,
        )
        if response.not_modified:
            result.not_modified = True
            return result
        content_type = response.content_type
        if (
            content_type
            and "html" not in content_type
            and content_type not in ("text/plain", "application/octet-stream")
        ):
            raise FetchError(FetchErrorKind.INVALID, f"expected an HTML page, got {content_type}")
        text = extract_main_text(response.text(), url=response.url)
        if not text:
            raise FetchError(FetchErrorKind.INVALID, NEEDS_JS)
        result.text = text
        return result
