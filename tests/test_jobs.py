"""Job boards: Greenhouse and Lever parsing, baseline, new and closed roles summarized into
one change per competitor per run, and adding a board by hand."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import Change, JobRole, Run
from radar.enums import FetchMethod, RunTrigger, SourceKind, SourceLabel, SourceStatus
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from radar.sources.ats import Board, board_from_url
from radar.sources.inspect import SourceRejected, inspect_url
from radar.sources.jobs import parse_roles
from tests.fakeweb import FakeWeb, article

GH_BOARD = "https://job-boards.greenhouse.io/acme"
GH_API = "https://boards-api.greenhouse.io/v1/boards/acme/departments"
LEVER_API = "https://api.lever.co/v0/postings/acme?mode=json"


def gh_job(i: int, title: str, location: str) -> dict[str, Any]:
    return {"id": i, "title": title, "location": {"name": location},
            "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{i}"}  # fmt: skip


def greenhouse(**teams: list[dict[str, Any]]) -> dict[str, Any]:
    return {"departments": [{"name": name.replace("_", " "), "jobs": jobs}
                            for name, jobs in teams.items()]}  # fmt: skip


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def test_parse_greenhouse_and_lever() -> None:
    gh = board_from_url(GH_BOARD)
    assert gh is not None
    data = greenhouse(Engineering=[gh_job(1, "Backend  Engineer", "Berlin, Germany")],
                      No_Department=[gh_job(2, "Office Manager", "London")])  # fmt: skip
    roles = parse_roles(gh, data)
    assert [(r.external_id, r.title, r.team, r.location) for r in roles] == [
        ("1", "Backend Engineer", "Engineering", "Berlin, Germany"),
        ("2", "Office Manager", None, "London"),
    ]
    lever = board_from_url("https://jobs.lever.co/acme")
    assert lever is not None and lever.api_url == LEVER_API
    postings = [{"id": "a-1", "text": "Designer", "hostedUrl": "https://jobs.lever.co/acme/a-1",
                 "categories": {"team": "Design", "location": "Remote"}}]  # fmt: skip
    [role] = parse_roles(lever, postings)
    assert (role.external_id, role.title, role.team, role.location) == (
        "a-1",
        "Designer",
        "Design",
        "Remote",
    )


def jobs_source(engine: Engine) -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        src = repo.add_source(s, competitor_id=c.id, url=GH_BOARD, kind=SourceKind.JOBS,
                              method=FetchMethod.API, label=SourceLabel.JOB_BOARD,
                              status=SourceStatus.APPROVED)  # fmt: skip
        assert src.id is not None
        return src.id


def run(engine: Engine, settings: Settings, web: FakeWeb) -> Run:
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False, force=True,
        stages=[stage_named("fetch"), stage_named("detect")],
        fetcher_factory=web.factory(), llm_factory=lambda *_: None,
    )  # fmt: skip
    with Session(engine) as s:
        r = s.get(Run, run_id)
        assert r is not None
        return r


def changes(engine: Engine) -> list[Change]:
    with Session(engine) as s:
        return list(s.exec(select(Change).order_by(Change.id)).all())  # type: ignore[arg-type]


def test_baseline_then_new_and_closed_roles(engine: Engine, settings: Settings) -> None:
    jobs_source(engine)
    web = FakeWeb()
    web.add(GH_API, httpx.Response(200, json=greenhouse(
        Engineering=[gh_job(1, "Backend Engineer", "Berlin, Germany")],
        Sales=[gh_job(2, "Account Executive", "London, United Kingdom")])))  # fmt: skip
    run(engine, settings, web)
    assert changes(engine) == []  # the first fetch is the baseline
    with Session(engine) as s:
        assert all(r.is_baseline for r in s.exec(select(JobRole)).all())

    web.add(GH_API, httpx.Response(200, json=greenhouse(
        Engineering=[gh_job(1, "Backend Engineer", "Berlin, Germany"),
                     gh_job(3, "Payments Engineer", "Berlin, Germany"),
                     gh_job(4, "Data Engineer", "Singapore"),
                     gh_job(5, "SRE", "Remote")])))  # fmt: skip
    run(engine, settings, web)
    [change] = changes(engine)
    assert change.added_text.splitlines() == [
        "New roles (3):",
        "- Payments Engineer (Engineering, Berlin, Germany)",
        "- Data Engineer (Engineering, Singapore)",
        "- SRE (Engineering, Remote)",
        "Hiring spike: 3 new roles in Engineering",
        "First role in a new country: Singapore",
    ]
    assert change.removed_text.splitlines() == [
        "Closed roles (1):",
        "- Account Executive (Sales, London, United Kingdom)",
    ]
    with Session(engine) as s:
        roles = {r.external_id: r for r in s.exec(select(JobRole)).all()}
    assert roles["3"].change_id == change.id and roles["2"].closed_change_id == change.id
    assert roles["2"].closed_at is not None

    run(engine, settings, web)  # nothing new
    assert len(changes(engine)) == 1


def test_role_opened_and_closed_between_reports_is_not_mentioned(
    engine: Engine, settings: Settings
) -> None:
    jobs_source(engine)
    web = FakeWeb()
    base = [gh_job(1, "Backend Engineer", "Berlin, Germany")]
    web.add(GH_API, httpx.Response(200, json=greenhouse(Engineering=base)))
    run(engine, settings, web)
    with Session(engine) as s:  # a new role appears and closes before detect reports it
        s.add(
            JobRole(source_id=1, external_id="9", title="Temp", closed_at=s.get(Run, 1).started_at)
        )  # type: ignore[union-attr]
        s.commit()
    run(engine, settings, web)
    assert changes(engine) == []


# --- adding a board by hand ----------------------------------------------------------------


def inspect(web: FakeWeb, url: str, label: SourceLabel) -> Any:
    async def go() -> Any:
        async with web.fetcher() as fetcher:
            return await inspect_url(fetcher, url, label)

    return asyncio.run(go())


def test_inspect_board_url_and_careers_page() -> None:
    web = FakeWeb()
    web.add(GH_API, httpx.Response(200, json=greenhouse(Engineering=[])))
    direct = inspect(web, "https://boards.greenhouse.io/acme/jobs/1", SourceLabel.OTHER)
    assert (direct.url, direct.kind, direct.method) == (GH_BOARD, SourceKind.JOBS, FetchMethod.API)

    web.html("https://acme.io/careers",
             article("Careers").replace("<main>", "<a href='https://boards.greenhouse.io/acme'>"
                                                  "Open roles</a><main>"))  # fmt: skip
    via_page = inspect(web, "https://acme.io/careers", SourceLabel.JOB_BOARD)
    assert via_page.url == GH_BOARD and "Found the Greenhouse job board" in via_page.note

    web.html("https://acme.io/jobs", article("Jobs"))
    with pytest.raises(SourceRejected, match="Greenhouse and Lever"):
        inspect(web, "https://acme.io/jobs", SourceLabel.JOB_BOARD)
    with pytest.raises(SourceRejected, match="did not answer"):
        inspect(web, "https://jobs.lever.co/acme", SourceLabel.JOB_BOARD)


def test_board_api_urls() -> None:
    eu = Board(ats=board_from_url(GH_BOARD).ats, slug="acme", eu=True)  # type: ignore[union-attr]
    assert eu.api_url == "https://boards-api.eu.greenhouse.io/v1/boards/acme/departments"
    assert eu.url == "https://job-boards.eu.greenhouse.io/acme"
