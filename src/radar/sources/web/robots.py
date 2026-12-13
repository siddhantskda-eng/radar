"""robots.txt rules per host, cached for 24 hours (RFC 9309 semantics)."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

ROBOTS_TTL_SECONDS = 24 * 3600
UNREACHABLE_TTL_SECONDS = 3600

# Returns (HTTP status, body text) for a robots.txt URL; status 0 means the request failed.
RobotsFetch = Callable[[str], Awaitable[tuple[int, str]]]


@dataclass
class _Entry:
    parser: RobotFileParser | None  # None means "disallow everything" for now
    allow_all: bool
    expires_at: float


class RobotsCache:
    """Answers "may RadarBot fetch this URL?".

    Per RFC 9309: a 4xx robots.txt (usually 404) means no rules, so everything is allowed;
    a 5xx or a network failure means the site is unreachable, so nothing is allowed until
    the next check (after one hour).
    """

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._entries: dict[str, _Entry] = {}
        self._clock = clock

    async def allowed(self, url: str, agent: str, fetch: RobotsFetch) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}".lower()
        entry = self._entries.get(origin)
        if entry is None or entry.expires_at <= self._clock():
            entry = await self._load(origin, fetch)
            self._entries[origin] = entry
        if entry.allow_all:
            return True
        if entry.parser is None:
            return False
        return entry.parser.can_fetch(agent, url)

    async def _load(self, origin: str, fetch: RobotsFetch) -> _Entry:
        now = self._clock()
        status, body = await fetch(f"{origin}/robots.txt")
        if 200 <= status < 300:
            parser = RobotFileParser()
            parser.parse(body.splitlines())
            return _Entry(parser, allow_all=False, expires_at=now + ROBOTS_TTL_SECONDS)
        if 400 <= status < 500:
            return _Entry(None, allow_all=True, expires_at=now + ROBOTS_TTL_SECONDS)
        return _Entry(None, allow_all=False, expires_at=now + UNREACHABLE_TTL_SECONDS)


def agent_token(user_agent: str) -> str:
    """The product token robots.txt groups match against: "RadarBot/1.0 (+…)" -> "RadarBot"."""
    return user_agent.split("/", 1)[0].split(" ", 1)[0] or "*"
