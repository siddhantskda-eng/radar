"""Public applicant-tracking-system (ATS) job boards: Greenhouse and Lever.

Boards are found in code from links on a competitor's site (never proposed by the model),
by host pattern, with the board's slug taken from the URL. A source stores the board's
public URL; the jobs adapter derives the JSON API URL from it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, urlsplit


class Ats(StrEnum):
    GREENHOUSE = "greenhouse"
    LEVER = "lever"


@dataclass(frozen=True)
class Board:
    ats: Ats
    slug: str
    eu: bool = False

    @property
    def url(self) -> str:
        """The public board URL, stored as the source URL."""
        if self.ats is Ats.GREENHOUSE:
            host = "job-boards.eu.greenhouse.io" if self.eu else "job-boards.greenhouse.io"
            return f"https://{host}/{self.slug}"
        host = "jobs.eu.lever.co" if self.eu else "jobs.lever.co"
        return f"https://{host}/{self.slug}"

    @property
    def api_url(self) -> str:
        if self.ats is Ats.GREENHOUSE:
            host = "boards-api.eu.greenhouse.io" if self.eu else "boards-api.greenhouse.io"
            # Departments carry each job with its team, in one request.
            return f"https://{host}/v1/boards/{self.slug}/departments"
        host = "api.eu.lever.co" if self.eu else "api.lever.co"
        return f"https://{host}/v0/postings/{self.slug}?mode=json"

    @property
    def label(self) -> str:
        return f"{'Greenhouse' if self.ats is Ats.GREENHOUSE else 'Lever'} job board"


GREENHOUSE_HOSTS = {
    "boards.greenhouse.io": False,
    "job-boards.greenhouse.io": False,
    "boards.eu.greenhouse.io": True,
    "job-boards.eu.greenhouse.io": True,
    "boards-api.greenhouse.io": False,
    "boards-api.eu.greenhouse.io": True,
}
LEVER_HOSTS = {
    "jobs.lever.co": False,
    "jobs.eu.lever.co": True,
    "api.lever.co": False,
    "api.eu.lever.co": True,
}
ATS_HOSTS = frozenset(GREENHOUSE_HOSTS) | frozenset(LEVER_HOSTS)
_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_NOT_SLUGS = {"embed", "v0", "v1", "postings", "boards", "jobs", "js", "static"}


def board_from_url(url: str) -> Board | None:
    """The Greenhouse or Lever board a URL points into, if any."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    segments = [s for s in parts.path.split("/") if s]
    slug: str | None = None
    if host in GREENHOUSE_HOSTS:
        query = parse_qs(parts.query)
        if "for" in query:  # embedded board: /embed/job_board?for=<slug>
            slug = query["for"][0]
        elif host.startswith("boards-api") and segments[:2] == ["v1", "boards"]:
            slug = segments[2] if len(segments) >= 3 else None
        elif segments:
            slug = segments[0]
        ats, eu = Ats.GREENHOUSE, GREENHOUSE_HOSTS[host]
    elif host in LEVER_HOSTS:
        if host.startswith("api.") and segments[:2] == ["v0", "postings"]:
            slug = segments[2] if len(segments) >= 3 else None
        elif segments:
            slug = segments[0]
        ats, eu = Ats.LEVER, LEVER_HOSTS[host]
    else:
        return None
    if not slug or slug.lower() in _NOT_SLUGS or not _SLUG.match(slug):
        return None
    return Board(ats=ats, slug=slug.lower(), eu=eu)


def is_ats_host(host: str) -> bool:
    return host.lower() in ATS_HOSTS
