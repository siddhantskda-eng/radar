"""Source discovery: candidates in code, the agent and its guards, the rule fallback, and
the discover stage end to end. Everything runs against a small fake website."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select
from typer.testing import CliRunner

from radar import pipeline
from radar.cli import app
from radar.db import repo
from radar.db.models import LLMCall, Source
from radar.enums import FetchMethod, RunStatus, RunTrigger, SourceKind, SourceLabel, SourceStatus
from radar.llm.client import BudgetExceeded, ToolCall, Turn
from radar.llm.discovery_agent import discover
from radar.settings import Settings
from radar.sources import candidates as cand
from radar.sources.ats import Ats, board_from_url
from tests import fakellm
from tests.fakellm import FakeBackend, classification
from tests.fakeweb import FakeWeb, article, rss

GREENHOUSE_API = "https://boards-api.greenhouse.io/v1/boards/acme/departments"
CHANGELOG_FEED = "https://acme.io/changelog/rss.xml"
BLOG_FEED = "https://acme.io/blog/feed.xml"
NEWS = "https://news.google.com/rss/search?q=%22Acme%22+when%3A7d&hl=en-US&gl=US&ceid=US:en"


def page(title: str, links: str = "", head: str = "") -> str:
    body = article(title)
    return body.replace("<head>", f"<head>{head}").replace("<main>", f"<nav>{links}</nav><main>")


def feed_link(url: str) -> str:
    return f'<link rel="alternate" type="application/rss+xml" href="{url}">'


def site(web: FakeWeb | None = None) -> FakeWeb:
    web = web or FakeWeb()
    links = (
        "<a href='/changelog'>Changelog</a> <a href='/blog'>Blog</a>"
        " <a href='/pricing'>Pricing</a> <a href='/careers'>Careers</a>"
        " <a href='/about'>About us</a> <a href='https://twitter.com/acme'>Twitter</a>"
        " <a href='https://docs.acme.io/release-notes'>Release notes</a>"
        " <a href='/blog/2026/01/a-long-post-about-things'>A post</a>"
    )
    web.html("https://acme.io/", page("Acme", links, feed_link(BLOG_FEED)))
    web.html("https://acme.io/changelog", page("Changelog", head=feed_link(CHANGELOG_FEED)))
    web.html("https://acme.io/blog", page("Acme blog", head=feed_link(BLOG_FEED)))
    web.html("https://acme.io/pricing", page("Plans and pricing"))
    web.html("https://acme.io/newsroom", page("Newsroom"))
    web.html(
        "https://acme.io/careers",
        page("Careers", "<a href='https://boards.greenhouse.io/acme'>Open roles</a>"),
    )
    item = [("g1", "https://acme.io/x", "A post", "Mon, 07 Dec 2026 10:00:00 GMT")]
    web.xml(CHANGELOG_FEED, rss(item, title="Acme changelog"))
    web.xml(BLOG_FEED, rss(item, title="Acme blog"))
    web.add(
        "https://acme.io/sitemap.xml",
        httpx.Response(
            200,
            text="<urlset><url><loc>https://acme.io/newsroom</loc></url>"
            "<url><loc>https://acme.io/blog/some-post</loc></url>"
            "<url><loc>https://other.io/pricing</loc></url></urlset>",
            headers={"content-type": "application/xml"},
        ),
    )
    jobs = {"departments": [{"name": "Engineering", "jobs": [
        {"id": 1, "title": "Engineer", "location": {"name": "Berlin, Germany"},
         "absolute_url": "https://boards.greenhouse.io/acme/jobs/1"}]}]}  # fmt: skip
    web.add(GREENHOUSE_API, httpx.Response(200, json=jobs))
    return web


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def run_discover(web: FakeWeb, settings: Settings, llm: Any = None) -> Any:
    async def go() -> Any:
        async with web.fetcher() as fetcher:
            return await discover(fetcher, llm, name="Acme", domain="acme.io", settings=settings)

    return asyncio.run(go())


def urls(proposals: list[Any]) -> list[str]:
    return [p.url for p in proposals]


# --- ATS boards ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "ats", "slug", "board"),
    [
        ("https://boards.greenhouse.io/acme", Ats.GREENHOUSE, "acme",
         "https://job-boards.greenhouse.io/acme"),
        ("https://job-boards.eu.greenhouse.io/Acme/jobs/123", Ats.GREENHOUSE, "acme",
         "https://job-boards.eu.greenhouse.io/acme"),
        ("https://boards.greenhouse.io/embed/job_board?for=acme", Ats.GREENHOUSE, "acme",
         "https://job-boards.greenhouse.io/acme"),
        ("https://jobs.lever.co/acme/abc-123", Ats.LEVER, "acme", "https://jobs.lever.co/acme"),
        ("https://api.lever.co/v0/postings/acme?mode=json", Ats.LEVER, "acme",
         "https://jobs.lever.co/acme"),
    ],
)  # fmt: skip
def test_board_from_url(url: str, ats: Ats, slug: str, board: str) -> None:
    found = board_from_url(url)
    assert found is not None and (found.ats, found.slug, found.url) == (ats, slug, board)


@pytest.mark.parametrize(
    "url", ["https://acme.io/careers", "https://boards.greenhouse.io/", "https://jobs.lever.co"]
)
def test_not_a_board(url: str) -> None:
    assert board_from_url(url) is None


# --- candidates ----------------------------------------------------------------------------


def test_candidates_from_links_sitemap_paths_feeds_and_boards(settings: Settings) -> None:
    web = site()

    async def go() -> cand.Candidates:
        async with web.fetcher() as fetcher:
            return await cand.build(fetcher, "acme.io", settings)

    found = asyncio.run(go())
    pages = found.pages
    assert pages["https://acme.io/changelog"].label is SourceLabel.CHANGELOG
    assert "homepage link 'Changelog'" in pages["https://acme.io/changelog"].found_via
    assert pages["https://acme.io/newsroom"].found_via == ["sitemap"]
    assert pages["https://acme.io/partners"].found_via == ["common path"]
    assert pages["https://acme.io/partners"].status == 404
    assert pages["https://docs.acme.io/release-notes"].label is SourceLabel.CHANGELOG
    for skipped in ("https://twitter.com/acme", "https://acme.io/about",
                    "https://acme.io/blog/some-post", "https://other.io/pricing"):  # fmt: skip
        assert skipped not in pages
    assert set(found.feeds) == {CHANGELOG_FEED, BLOG_FEED}
    assert [(b.url, n) for b, n in found.boards] == [("https://job-boards.greenhouse.io/acme", 1)]
    assert "https://acme.io/pricing" in found.ok_urls
    assert "https://acme.io/partners" not in found.ok_urls
    described = found.describe()
    assert "https://acme.io/changelog [200] changelog" in described
    assert "do not propose them" in described


def test_probe_falls_back_to_get_when_head_is_refused() -> None:
    web = FakeWeb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(405)
        return httpx.Response(200, text="ok", headers={"content-type": "text/html"})

    web.add("https://acme.io/changelog", handler)
    web.default_robots = "User-agent: *\nDisallow: /private\n"

    async def go() -> tuple[Any, Any]:
        async with web.fetcher() as fetcher:
            return (
                await fetcher.probe("https://acme.io/changelog"),
                await fetcher.probe("https://acme.io/private/x"),
            )

    ok, disallowed = asyncio.run(go())
    assert ok.ok and ok.status == 200
    methods = [r.method for r in web.requests if str(r.url).endswith("/changelog")]
    assert methods == ["HEAD", "GET"]
    assert disallowed.status is None and "robots" in disallowed.error


# --- without a model -----------------------------------------------------------------------


def test_rule_fallback_prefers_section_feeds(settings: Settings) -> None:
    result = run_discover(site(), settings)
    assert not result.used_agent
    by_url = {p.url: p for p in result.proposals}
    assert urls(result.proposals) == [
        CHANGELOG_FEED,
        BLOG_FEED,
        "https://acme.io/newsroom",
        "https://acme.io/pricing",
        "https://job-boards.greenhouse.io/acme",
        NEWS,
    ]
    assert by_url[CHANGELOG_FEED].reason == "Found at /changelog; has an RSS feed"
    assert by_url[CHANGELOG_FEED].label is SourceLabel.CHANGELOG
    assert (by_url["https://acme.io/pricing"].kind, by_url["https://acme.io/pricing"].method) == (
        SourceKind.PRICING,
        FetchMethod.PAGE,
    )
    board = by_url["https://job-boards.greenhouse.io/acme"]
    assert (board.kind, board.method, board.label) == (
        SourceKind.JOBS,
        FetchMethod.API,
        SourceLabel.JOB_BOARD,
    )
    assert "1 open roles" in board.reason
    assert by_url[NEWS].kind is SourceKind.NEWS


def test_unreachable_site_still_gets_news(settings: Settings) -> None:
    result = run_discover(FakeWeb(), settings)
    assert urls(result.proposals) == [NEWS]
    assert any("Homepage not reachable" in n for n in result.notes)


# news.google.com's real robots.txt, trimmed: /rss/search is not allowed.
GOOGLE_NEWS_ROBOTS = (
    "User-agent: *\nDisallow: /\nAllow: /$\nAllow: /home$\nAllow: /topics/\n"
    "Allow: /publications/\nAllow: /stories/\n"
)


def test_news_search_not_proposed_when_robots_disallows(settings: Settings) -> None:
    web = FakeWeb()
    web.add("https://news.google.com/robots.txt", httpx.Response(200, text=GOOGLE_NEWS_ROBOTS))
    result = run_discover(web, settings)
    assert NEWS not in urls(result.proposals)
    assert "No Google News search: news.google.com's robots.txt does not allow it" in result.notes
    assert web.requested(NEWS) == 0  # never fetched, only its robots.txt


# --- the agent -----------------------------------------------------------------------------


def llm_for(backend: FakeBackend, engine: Engine, settings: Settings) -> Any:
    return fakellm.factory(backend)(settings, engine, None)  # type: ignore[arg-type]


def call(call_id: str, name: str, **args: Any) -> ToolCall:
    return ToolCall(call_id, name, json.dumps(args))


def submit(*sources: dict[str, Any]) -> Turn:
    return Turn([call("done", "submit_sources", sources=list(sources))])


def proposal(url: str, kind: str = "page", label: str = "other", confidence: float = 0.9,
             reason: str = "Worth watching") -> dict[str, Any]:  # fmt: skip
    return {"url": url, "kind": kind, "label": label, "reason": reason, "confidence": confidence}


@pytest.fixture
def model_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        models={"small": "small-model", "balanced": "balanced-model"},  # type: ignore[arg-type]
    )


def test_agent_tools_and_guards(engine: Engine, model_settings: Settings) -> None:
    web = site()
    web.html("https://acme.io/whats-new", page("What's new"))
    backend = FakeBackend(lambda _: classification())
    backend.turns = [
        Turn(
            [
                call("c1", "fetch_page", url="https://acme.io/changelog"),
                call("c2", "fetch_page", url="https://evil.example/"),
            ]
        ),
        Turn([call("c3", "probe", paths=["/whats-new", "/nope"])]),
        submit(
            proposal(CHANGELOG_FEED, "feed", "changelog", reason="Own feed of /changelog"),
            proposal("https://acme.io/pricing", "pricing", "pricing"),
            proposal("https://acme.io/whats-new", "page", "changelog"),
            proposal("https://evil.example/x"),  # off-domain
            proposal("https://acme.io/made-up"),  # never answered 200
            proposal("https://acme.io/", "page", "homepage", confidence=0.1),  # low confidence
            proposal("https://acme.io/blog", "feed", "blog"),  # a page, not a feed
            proposal("https://boards.greenhouse.io/acme"),  # boards only come from code
        ),
    ]
    result = run_discover(web, model_settings, llm_for(backend, engine, model_settings))

    assert result.used_agent
    assert urls(result.proposals) == [
        CHANGELOG_FEED,
        "https://acme.io/pricing",
        "https://acme.io/whats-new",
        "https://job-boards.greenhouse.io/acme",
        NEWS,
    ]
    assert result.proposals[0].reason == "Own feed of /changelog"
    first, second, third = backend.agent_calls
    assert first["model"] == "balanced-model"
    assert "https://acme.io/changelog [200] changelog" in first["items"][0]["content"]
    outputs = {i["call_id"]: i["output"] for i in second["items"] if "output" in i}
    assert "Title: Changelog" in outputs["c1"]
    assert "only URLs on acme.io" in outputs["c2"]
    outputs = {i["call_id"]: i["output"] for i in third["items"] if "output" in i}
    assert "https://acme.io/whats-new: 200" in outputs["c3"]
    assert "https://acme.io/nope: 404" in outputs["c3"]
    with Session(engine) as s:
        calls = s.exec(select(LLMCall)).all()
    assert len(calls) == 3 and {c.prompt_version for c in calls} == {"discover.v1"}


def test_tool_cap_forces_submission(engine: Engine, model_settings: Settings) -> None:
    settings = model_settings.model_copy(
        update={"discovery": model_settings.discovery.model_copy(update={"max_tool_calls": 1})}
    )
    backend = FakeBackend(lambda _: classification())
    backend.turns = [
        Turn(
            [
                call("c1", "list_links", url="https://acme.io/"),
                call("c2", "find_feeds", url="https://acme.io/blog"),
            ]
        ),
        submit(proposal("https://acme.io/pricing", "pricing", "pricing")),
    ]
    result = run_discover(site(), settings, llm_for(backend, engine, settings))
    assert urls(result.proposals)[0] == "https://acme.io/pricing"
    second = backend.agent_calls[1]
    outputs = {i["call_id"]: i["output"] for i in second["items"] if "output" in i}
    assert "Tool limit reached" in outputs["c2"]
    assert second["tools"] == ["submit_sources"] and second["tool_choice"] == "submit_sources"


def test_agent_failure_or_budget_falls_back_to_rules(
    engine: Engine, model_settings: Settings
) -> None:
    backend = FakeBackend(lambda _: classification())
    backend.turns = [BudgetExceeded("monthly budget reached")]
    result = run_discover(site(), model_settings, llm_for(backend, engine, model_settings))
    assert not result.used_agent and urls(result.proposals)[0] == CHANGELOG_FEED
    assert any("budget" in n for n in result.notes)

    backend.turns = [Turn(text="I think the changelog."), Turn(text="Still thinking.")]
    result = run_discover(site(), model_settings, llm_for(backend, engine, model_settings))
    assert not result.used_agent  # never submitted
    assert backend.agent_calls[-1]["tool_choice"] == "submit_sources"


def test_invalid_answer_is_retried_once(engine: Engine, model_settings: Settings) -> None:
    backend = FakeBackend(lambda _: classification())
    backend.turns = [
        Turn([ToolCall("x", "submit_sources", '{"sources": [{"url": 1}]}')]),
        submit(proposal("https://acme.io/pricing", "pricing", "pricing")),
    ]
    result = run_discover(site(), model_settings, llm_for(backend, engine, model_settings))
    assert result.used_agent and urls(result.proposals)[0] == "https://acme.io/pricing"
    retry = backend.agent_calls[1]["items"][-1]
    assert retry["type"] == "function_call_output" and "Invalid answer" in retry["output"]


# --- the stage -----------------------------------------------------------------------------


def competitor(engine: Engine) -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        return c.id


def sources(engine: Engine) -> list[Source]:
    with Session(engine) as s:
        return list(s.exec(select(Source).order_by(Source.id)).all())  # type: ignore[arg-type]


def test_discover_stage_proposes_once_and_keeps_rejections(
    engine: Engine, settings: Settings
) -> None:
    cid = competitor(engine)
    web = site()

    def go() -> int | None:
        return pipeline.discover(engine, settings, [cid], background=False,
                                 fetcher_factory=web.factory(),
                                 llm_factory=lambda *_: None)  # fmt: skip

    run_id = go()
    progress = pipeline.run_progress(engine, run_id or 0)
    assert progress is not None and progress.run.status is RunStatus.DONE
    assert [s.stage for s in progress.stages] == ["discover"]
    found = sources(engine)
    assert len(found) == 6 and all(s.status is SourceStatus.PROPOSED for s in found)
    assert all(s.next_fetch_at is None for s in found)  # nothing fetched until approved
    news = next(s for s in found if s.kind is SourceKind.NEWS)
    assert news.label is SourceLabel.NEWS_SEARCH and news.method is FetchMethod.RSS

    with Session(engine) as s:
        repo.set_source_status(s, [found[0].id], SourceStatus.REJECTED)  # type: ignore[list-item]
    go()  # again: nothing duplicated, the rejection stands
    again = sources(engine)
    assert len(again) == 6 and again[0].status is SourceStatus.REJECTED


def test_discover_unknown_competitor(engine: Engine, settings: Settings) -> None:
    with pytest.raises(repo.RepoError):
        pipeline.discover(engine, settings, [99], background=False)


def test_regular_runs_do_not_discover(engine: Engine, settings: Settings) -> None:
    competitor(engine)
    web = site()
    pipeline.start_run(engine, settings, trigger=RunTrigger.MANUAL, background=False,
                       fetcher_factory=web.factory(), llm_factory=lambda *_: None)  # fmt: skip
    assert sources(engine) == [] and web.requests == []


def test_cli_discover(engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    cid = competitor(engine)
    web = site()
    real = pipeline.discover

    def fake(*args: Any, **kwargs: Any) -> int | None:
        return real(*args, **kwargs, fetcher_factory=web.factory(), llm_factory=lambda *_: None)

    monkeypatch.setattr(pipeline, "discover", fake)
    result = CliRunner().invoke(app, ["discover", str(cid)])
    assert result.exit_code == 0, result.output
    assert "6 proposed" in result.output and "Found at /changelog" in result.output
    assert "radar source approve" in result.output
