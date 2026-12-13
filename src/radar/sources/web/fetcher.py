"""The one HTTP client every source adapter (and later the discovery agent) uses.

Rules from ARCHITECTURE.md, "Shared fetcher":
- robots.txt checked per host (cached 24 h) on every hop, including redirects;
- at most `per_host_rps` requests per second per host, `concurrency` in flight overall;
- 20 s timeout, 2 MB body limit;
- identified user agent; never sends cookies or credentials;
- ETag / Last-Modified honoured (304 = not modified);
- 401, 403 and CAPTCHA / bot-challenge pages are reported as BLOCKED, never evaded;
- 429, 5xx and timeouts are retried 3 times with jittered backoff;
- `probe` checks a URL with HEAD (GET when the server answers 403, 405 or 501), for source
  discovery; it reports a status instead of raising.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import urljoin, urlsplit

import httpx

from radar.sources.web.robots import RobotsCache, agent_token

MAX_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 20.0
MAX_REDIRECTS = 5
MAX_RETRY_AFTER_SECONDS = 60.0
CHALLENGE_MAX_BODY = 20_000
CHALLENGE_MARKERS = (
    "cf-chl-",
    "challenge-platform",
    "attention required! | cloudflare",
    "just a moment...",
    "px-captcha",
    "captcha-delivery.com",  # DataDome
    "g-recaptcha",
    "h-captcha",
    "hcaptcha.com",
    "please verify you are a human",
)

Sleep = Callable[[float], Awaitable[None]]


class FetchErrorKind(StrEnum):
    BLOCKED = "blocked"  # 401, 403, CAPTCHA or bot challenge
    DISALLOWED = "disallowed"  # robots.txt
    GONE = "gone"  # 404, 410
    TRANSIENT = "transient"  # 429, 5xx, timeout, network, after retries
    TOO_LARGE = "too_large"
    INVALID = "invalid"  # other 4xx, bad URL, wrong content


class FetchError(Exception):
    def __init__(self, kind: FetchErrorKind, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status


@dataclass(frozen=True)
class FetchResponse:
    url: str  # final URL after redirects
    status: int
    headers: httpx.Headers
    body: bytes

    @property
    def not_modified(self) -> bool:
        return self.status == 304

    @property
    def content_type(self) -> str:
        value: str = self.headers.get("content-type", "")
        return value.split(";", 1)[0].strip().lower()

    def text(self) -> str:
        charset = "utf-8"
        for part in self.headers.get("content-type", "").split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.lower() == "charset" and value:
                charset = value.strip("\"'")
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class ProbeResult:
    url: str  # final URL after redirects
    status: int | None  # None: not fetched (robots.txt, network error, bad URL)
    content_type: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


HEAD_REJECTED = (403, 405, 501)


class _NoCookies(DefaultCookiePolicy):
    """Refuses to store or send any cookie."""

    def set_ok(self, cookie: object, request: object) -> bool:
        return False

    def return_ok(self, cookie: object, request: object) -> bool:
        return False


class HostRateLimiter:
    """Spaces requests to the same host at least 1/rps seconds apart."""

    def __init__(
        self,
        rps: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._interval = 1.0 / rps
        self._clock = clock
        self._sleep = sleep
        self._locks: dict[str, asyncio.Lock] = {}
        self._last: dict[str, float] = {}

    async def wait(self, host: str) -> None:
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with lock:
            last = self._last.get(host)
            if last is not None:
                delay = self._interval - (self._clock() - last)
                if delay > 0:
                    await self._sleep(delay)
            self._last[host] = self._clock()


def looks_like_challenge(status: int, body: bytes) -> bool:
    """True for CAPTCHA and bot-challenge pages (Cloudflare, DataDome, PerimeterX, reCAPTCHA)."""
    if status not in (200, 403, 429, 503) or len(body) > CHALLENGE_MAX_BODY:
        return False
    sample = body[:CHALLENGE_MAX_BODY].decode("utf-8", errors="ignore").lower()
    return any(marker in sample for marker in CHALLENGE_MARKERS)


def default_transport() -> httpx.AsyncBaseTransport | None:
    """None: httpx's own network transport. Tests replace this to block the network."""
    return None


class Fetcher:
    def __init__(
        self,
        *,
        user_agent: str,
        per_host_rps: float = 1.0,
        concurrency: int = 8,
        timeout: float = TIMEOUT_SECONDS,
        max_bytes: int = MAX_BYTES,
        retries: int = 3,
        backoff_base: float = 1.0,
        robots: RobotsCache | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.user_agent = user_agent
        self._agent = agent_token(user_agent)
        self._max_bytes = max_bytes
        self._retries = retries
        self._backoff_base = backoff_base
        self._sleep = sleep
        self._robots = robots or RobotsCache()
        self._limiter = HostRateLimiter(per_host_rps, sleep=sleep)
        self._slots = asyncio.Semaphore(concurrency)
        self._client = httpx.AsyncClient(
            transport=transport or default_transport(),
            timeout=timeout,
            follow_redirects=False,  # redirects are followed by hand to check robots per hop
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
            cookies=CookieJar(policy=_NoCookies()),
        )

    async def __aenter__(self) -> Fetcher:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def allowed(self, url: str) -> bool:
        """Whether robots.txt lets RadarBot fetch this URL."""
        _check_url(url)
        return await self._robots.allowed(url, self._agent, self._fetch_robots)

    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str | None = None,
    ) -> FetchResponse:
        """GET a URL politely. Raises `FetchError`; a 304 is returned, not raised."""
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        if accept:
            headers["Accept"] = accept

        current = url
        for _ in range(MAX_REDIRECTS + 1):
            _check_url(current)
            if not await self._robots.allowed(current, self._agent, self._fetch_robots):
                raise FetchError(FetchErrorKind.DISALLOWED, f"robots.txt disallows {current}")
            response = await self._request_with_retries(current, headers)
            if response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise FetchError(FetchErrorKind.INVALID, "redirect without a Location header")
                current = urljoin(current, location)
                continue
            return self._classify(response)
        raise FetchError(FetchErrorKind.INVALID, f"more than {MAX_REDIRECTS} redirects from {url}")

    async def probe(self, url: str) -> ProbeResult:
        """Status of a URL by HEAD, retried as GET when the server rejects HEAD. Redirects
        are followed with robots.txt checked on every hop. Never raises."""
        try:
            return await self._probe(url)
        except FetchError as exc:
            return ProbeResult(url=url, status=exc.status, error=str(exc))

    async def _probe(self, url: str) -> ProbeResult:
        current = url
        for method in ("HEAD", "GET"):
            current = url
            for _ in range(MAX_REDIRECTS + 1):
                _check_url(current)
                if not await self._robots.allowed(current, self._agent, self._fetch_robots):
                    return ProbeResult(url=current, status=None, error="robots.txt disallows it")
                try:
                    response = await self._request(current, {}, method=method)
                except httpx.HTTPError as exc:
                    return ProbeResult(url=current, status=None, error=exc.__class__.__name__)
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        break
                    current = urljoin(current, location)
                    continue
                if method == "HEAD" and response.status in HEAD_REJECTED:
                    break  # try again with GET
                if looks_like_challenge(response.status, response.body):
                    return ProbeResult(url=current, status=response.status, error="bot check")
                return ProbeResult(
                    url=current, status=response.status, content_type=response.content_type
                )
            else:
                return ProbeResult(url=current, status=None, error="too many redirects")
        return ProbeResult(url=current, status=None, error="HEAD and GET both refused")

    def _classify(self, response: FetchResponse) -> FetchResponse:
        status = response.status
        if status == 304:
            return response
        if looks_like_challenge(status, response.body):
            raise FetchError(
                FetchErrorKind.BLOCKED,
                "the site answered with a CAPTCHA or bot check",
                status=status,
            )
        if status in (401, 403):
            raise FetchError(
                FetchErrorKind.BLOCKED, f"access denied (HTTP {status})", status=status
            )
        if status in (404, 410):
            raise FetchError(FetchErrorKind.GONE, f"page not found (HTTP {status})", status=status)
        if 400 <= status < 500:
            raise FetchError(FetchErrorKind.INVALID, f"HTTP {status}", status=status)
        return response

    async def _request_with_retries(self, url: str, headers: dict[str, str]) -> FetchResponse:
        last_error = ""
        for attempt in range(self._retries + 1):
            try:
                response = await self._request(url, headers)
            except httpx.TimeoutException:
                last_error = "timed out"
            except httpx.TransportError as exc:
                last_error = f"network error ({exc.__class__.__name__})"
            else:
                if response.status != 429 and response.status < 500:
                    return response
                if looks_like_challenge(response.status, response.body):
                    return response  # a challenge page is not worth retrying
                last_error = f"HTTP {response.status}"
                retry_after = _retry_after_seconds(response.headers)
                if attempt < self._retries and retry_after is not None:
                    await self._sleep(min(retry_after, MAX_RETRY_AFTER_SECONDS))
                    continue
            if attempt < self._retries:
                delay = self._backoff_base * (2**attempt)
                await self._sleep(delay + random.uniform(0, delay / 2))
        raise FetchError(FetchErrorKind.TRANSIENT, f"{last_error} after {self._retries + 1} tries")

    async def _request(
        self, url: str, headers: dict[str, str], *, method: str = "GET"
    ) -> FetchResponse:
        host = urlsplit(url).netloc.lower()
        async with self._slots:
            await self._limiter.wait(host)
            async with self._client.stream(method, url, headers=headers) as response:
                declared = response.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > self._max_bytes:
                    raise FetchError(
                        FetchErrorKind.TOO_LARGE, f"larger than {self._max_bytes} bytes"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > self._max_bytes:
                        raise FetchError(
                            FetchErrorKind.TOO_LARGE, f"larger than {self._max_bytes} bytes"
                        )
                    chunks.append(chunk)
                return FetchResponse(
                    url=str(response.url),
                    status=response.status_code,
                    headers=response.headers,
                    body=b"".join(chunks),
                )

    async def _fetch_robots(self, robots_url: str) -> tuple[int, str]:
        try:
            response = await self._request(robots_url, {})
        except (httpx.HTTPError, FetchError):
            return 0, ""
        if response.status in (301, 302, 303, 307, 308):
            # Follow one redirect (e.g. http -> https, or to www).
            location = response.headers.get("location")
            if not location:
                return 0, ""
            try:
                response = await self._request(urljoin(robots_url, location), {})
            except (httpx.HTTPError, FetchError):
                return 0, ""
        return response.status, response.text() if response.status < 300 else ""


def _check_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise FetchError(FetchErrorKind.INVALID, f"not an http(s) URL: {url}")
    if parts.username or parts.password:
        raise FetchError(FetchErrorKind.INVALID, "URLs with credentials are not fetched")


def _retry_after_seconds(headers: httpx.Headers) -> float | None:
    value = headers.get("retry-after", "")
    return float(value) if value.isdigit() else None
