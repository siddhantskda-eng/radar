from __future__ import annotations

import asyncio

import httpx
import pytest

from radar.sources.web.fetcher import (
    FetchError,
    FetchErrorKind,
    HostRateLimiter,
    looks_like_challenge,
)
from radar.sources.web.robots import RobotsCache, agent_token
from tests.fakeweb import FakeWeb

URL = "https://acme.io/changelog"


def get(web: FakeWeb, url: str = URL, **kwargs: str) -> httpx.Response | FetchError:
    async def go() -> httpx.Response | FetchError:
        async with web.fetcher() as f:
            try:
                r = await f.get(url, **kwargs)
            except FetchError as exc:
                return exc
            return httpx.Response(r.status, content=r.body, headers=r.headers)

    return asyncio.run(go())


def test_ok_and_user_agent() -> None:
    web = FakeWeb()
    web.html(URL, "<p>hi</p>")
    result = get(web)
    assert isinstance(result, httpx.Response) and result.status_code == 200
    page_request = next(r for r in web.requests if str(r.url) == URL)
    assert page_request.headers["user-agent"].startswith("RadarBot/1.0")


def test_robots_disallow() -> None:
    web = FakeWeb()
    web.add(
        "https://acme.io/robots.txt",
        httpx.Response(200, text="User-agent: RadarBot\nDisallow: /changelog\n"),
    )
    web.html(URL, "<p>hi</p>")
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.DISALLOWED
    assert web.requested(URL) == 0


def test_robots_404_allows_and_5xx_disallows() -> None:
    web = FakeWeb()
    web.add("https://acme.io/robots.txt", httpx.Response(404))
    web.html(URL, "<p>hi</p>")
    assert isinstance(get(web), httpx.Response)

    web = FakeWeb()
    web.add("https://acme.io/robots.txt", httpx.Response(503))
    web.html(URL, "<p>hi</p>")
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.DISALLOWED


def test_robots_checked_on_redirect_target() -> None:
    web = FakeWeb()
    web.add(URL, httpx.Response(301, headers={"location": "https://other.io/private"}))
    web.add(
        "https://other.io/robots.txt",
        httpx.Response(200, text="User-agent: *\nDisallow: /private\n"),
    )
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.DISALLOWED


@pytest.mark.parametrize("status", [401, 403])
def test_access_denied_is_blocked(status: int) -> None:
    web = FakeWeb()
    web.html(URL, "denied", status=status)
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.BLOCKED


def test_challenge_page_is_blocked_and_not_retried() -> None:
    web = FakeWeb()
    web.html(URL, "<title>Just a moment...</title><div id='cf-chl-widget'></div>", status=503)
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.BLOCKED
    assert web.requested(URL) == 1


def test_transient_errors_are_retried() -> None:
    web = FakeWeb()
    web.add(URL, [httpx.Response(503), httpx.Response(429), httpx.Response(200, text="ok")])
    result = get(web)
    assert isinstance(result, httpx.Response) and result.status_code == 200
    assert web.requested(URL) == 3


def test_transient_gives_up_after_three_retries() -> None:
    web = FakeWeb()
    web.add(URL, httpx.Response(502))
    result = get(web)
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.TRANSIENT
    assert web.requested(URL) == 4


def test_not_found_is_gone() -> None:
    result = get(FakeWeb())
    assert isinstance(result, FetchError) and result.kind is FetchErrorKind.GONE


def test_conditional_get() -> None:
    web = FakeWeb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="new", headers={"etag": '"v2"'})

    web.add(URL, handler)
    result = get(web, etag='"v1"')
    assert isinstance(result, httpx.Response) and result.status_code == 304


def test_too_large() -> None:
    web = FakeWeb()
    web.add(URL, httpx.Response(200, content=b"x" * 5000))

    async def go() -> FetchError:
        async with web.fetcher(max_bytes=1000) as f:
            with pytest.raises(FetchError) as info:
                await f.get(URL)
            return info.value

    assert asyncio.run(go()).kind is FetchErrorKind.TOO_LARGE


def test_never_sends_cookies() -> None:
    web = FakeWeb()
    web.add(URL, httpx.Response(200, text="ok", headers={"set-cookie": "session=abc; Path=/"}))

    async def go() -> None:
        async with web.fetcher() as f:
            await f.get(URL)
            await f.get(URL)

    asyncio.run(go())
    assert all("cookie" not in r.headers for r in web.requests)


def test_rejects_non_http_and_credentials() -> None:
    assert isinstance(get(FakeWeb(), "file:///etc/passwd"), FetchError)
    assert isinstance(get(FakeWeb(), "https://user:pw@acme.io/"), FetchError)


def test_rate_limiter_spaces_requests_per_host() -> None:
    clock = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    limiter = HostRateLimiter(1.0, clock=lambda: clock[0], sleep=fake_sleep)

    async def go() -> None:
        await limiter.wait("acme.io")
        await limiter.wait("other.io")  # different host: no wait
        await limiter.wait("acme.io")

    asyncio.run(go())
    assert sleeps == [1.0]


def test_challenge_detection_ignores_big_pages() -> None:
    assert looks_like_challenge(403, b"<div class='g-recaptcha'>")
    assert not looks_like_challenge(200, b"<p>about captcha</p>" + b"x" * 30_000)
    assert not looks_like_challenge(404, b"captcha")


def test_robots_cache_expires() -> None:
    now = [0.0]
    calls: list[str] = []

    async def fetch(url: str) -> tuple[int, str]:
        calls.append(url)
        return 200, "User-agent: *\nAllow: /\n"

    cache = RobotsCache(clock=lambda: now[0])

    async def go() -> None:
        await cache.allowed("https://acme.io/a", "RadarBot", fetch)
        await cache.allowed("https://acme.io/b", "RadarBot", fetch)
        now[0] += 25 * 3600
        await cache.allowed("https://acme.io/c", "RadarBot", fetch)

    asyncio.run(go())
    assert len(calls) == 2


def test_agent_token() -> None:
    assert agent_token("RadarBot/1.0 (+https://x)") == "RadarBot"
