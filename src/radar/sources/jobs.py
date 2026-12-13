"""Greenhouse and Lever public job-board APIs (JSON, no key). Each fetch returns every
open role; the fetch stage records new roles and closes the ones that disappeared."""

from __future__ import annotations

import json
from typing import Any

from radar.db.models import Source
from radar.enums import SourceKind
from radar.sources.ats import Ats, Board, board_from_url
from radar.sources.base import FetchContext, FetchResult, JobPosting
from radar.sources.web.fetcher import FetchError, FetchErrorKind

JSON_ACCEPT = "application/json"
MAX_ROLES = 2000


class JobsAdapter:
    kinds = frozenset({SourceKind.JOBS})

    async def fetch(self, source: Source, ctx: FetchContext) -> FetchResult:
        board = board_from_url(source.url)
        if board is None:
            raise FetchError(
                FetchErrorKind.INVALID, "not a Greenhouse or Lever job board URL: " + source.url
            )
        response = await ctx.fetcher.get(board.api_url, accept=JSON_ACCEPT)
        try:
            data = json.loads(response.body)
        except ValueError as exc:
            raise FetchError(FetchErrorKind.INVALID, "the job board did not return JSON") from exc
        return FetchResult(final_url=source.url, roles=parse_roles(board, data))


def parse_roles(board: Board, data: Any) -> list[JobPosting]:
    """Open roles from a Greenhouse departments response or a Lever postings list."""
    roles = _greenhouse(data) if board.ats is Ats.GREENHOUSE else _lever(data)
    seen: set[str] = set()
    unique = []
    for role in roles:
        if role.external_id not in seen and role.title:
            seen.add(role.external_id)
            unique.append(role)
    return unique[:MAX_ROLES]


def _text(value: Any) -> str | None:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


def _greenhouse(data: Any) -> list[JobPosting]:
    if not isinstance(data, dict) or not isinstance(data.get("departments"), list):
        raise FetchError(FetchErrorKind.INVALID, "unexpected Greenhouse response")
    roles: list[JobPosting] = []
    for dept in data["departments"]:
        team = _text(dept.get("name"))
        if team == "No Department":
            team = None
        for job in dept.get("jobs") or []:
            location = job.get("location") or {}
            roles.append(
                JobPosting(
                    external_id=str(job.get("id")),
                    title=_text(job.get("title")) or "",
                    location=_text(location.get("name")) if isinstance(location, dict) else None,
                    team=team,
                    url=_text(job.get("absolute_url")),
                )
            )
    return roles


def _lever(data: Any) -> list[JobPosting]:
    if not isinstance(data, list):
        raise FetchError(FetchErrorKind.INVALID, "unexpected Lever response")
    roles: list[JobPosting] = []
    for posting in data:
        if not isinstance(posting, dict):
            continue
        categories = posting.get("categories") or {}
        roles.append(
            JobPosting(
                external_id=str(posting.get("id")),
                title=_text(posting.get("text")) or "",
                location=_text(categories.get("location")),
                team=_text(categories.get("team") or categories.get("department")),
                url=_text(posting.get("hostedUrl")),
            )
        )
    return roles
