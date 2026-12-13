"""A tiny fake web for tests: register responses by URL, record requests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from radar.settings import Settings
from radar.sources.web.fetcher import Fetcher

Handler = Callable[[httpx.Request], httpx.Response]


async def no_sleep(_: float) -> None:
    return None


@dataclass
class FakeWeb:
    routes: dict[str, Handler | list[httpx.Response] | httpx.Response] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    default_robots: str = "User-agent: *\nAllow: /\n"

    def add(self, url: str, response: Handler | list[httpx.Response] | httpx.Response) -> None:
        """A response, a list served in order (last one repeats), or a handler function."""
        self.routes[url] = response

    def html(self, url: str, body: str, status: int = 200, **headers: str) -> None:
        self.add(
            url, httpx.Response(status, text=body, headers={"content-type": "text/html", **headers})
        )

    def xml(self, url: str, body: str) -> None:
        self.add(
            url, httpx.Response(200, text=body, headers={"content-type": "application/rss+xml"})
        )

    def requested(self, url: str) -> int:
        return sum(str(r.url) == url for r in self.requests)

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        route = self.routes.get(url)
        if route is None and url.endswith("/robots.txt"):
            return httpx.Response(200, text=self.default_robots)
        if route is None:
            return httpx.Response(404, text="not found")
        if isinstance(route, list):
            return route.pop(0) if len(route) > 1 else route[0]
        if isinstance(route, httpx.Response):
            return route
        return route(request)

    def fetcher(self, *, rps: float = 1000.0, **kwargs: object) -> Fetcher:
        return Fetcher(
            user_agent="RadarBot/1.0 (+https://example.org/radar)",
            per_host_rps=rps,
            transport=httpx.MockTransport(self.handler),
            sleep=no_sleep,
            backoff_base=0.0,
            **kwargs,  # type: ignore[arg-type]
        )

    def factory(self) -> Callable[[Settings], Fetcher]:
        return lambda _settings: self.fetcher()


def rss(items: list[tuple[str, str, str, str]], *, title: str = "Acme blog") -> str:
    """RSS 2.0 with items (guid, link, title, pubDate RFC 822)."""
    body = "".join(
        f"<item><guid>{g}</guid><link>{link}</link><title>{t}</title>"
        f"<pubDate>{d}</pubDate><description>Short.</description></item>"
        for g, link, t, d in items
    )
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<title>{title}</title><link>https://acme.io</link>{body}</channel></rss>"
    )


def article(title: str, paragraphs: int = 6) -> str:
    """An HTML page with navigation, footer and a main article trafilatura can extract."""
    body = "".join(
        f"<p>{title}: paragraph {i} explains the change in enough words to count as content "
        f"for the extractor, with details about plans, limits and integrations.</p>"
        for i in range(paragraphs)
    )
    return (
        f"<html><head><title>{title}</title></head><body>"
        "<nav><a href='/'>Home</a> <a href='/pricing'>Pricing</a> <a href='/blog'>Blog</a></nav>"
        f"<main><article><h1>{title}</h1>{body}</article></main>"
        "<footer>© 2026 Acme Inc. All rights reserved. Cookie settings.</footer>"
        "</body></html>"
    )
