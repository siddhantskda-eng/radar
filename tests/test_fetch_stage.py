"""The fetch stage end to end: runner + fetch stage + fake web + temp database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar import pipeline
from radar.db import repo
from radar.db.models import FeedItem, Run, RunStage, Snapshot, Source
from radar.db.types import utcnow
from radar.enums import (
    CompetitorStatus,
    FetchMethod,
    Priority,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
)
from radar.settings import Settings
from tests.fakeweb import FakeWeb, article, rss

FEED = "https://acme.io/blog/rss"
PAGE = "https://acme.io/pricing"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def add(
    engine: Engine,
    url: str,
    kind: SourceKind,
    *,
    priority: Priority = Priority.NORMAL,
    domain: str = "acme.io",
) -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name=domain, domain=domain, priority=priority)
        assert c.id is not None
        method = FetchMethod.RSS if kind in (SourceKind.FEED, SourceKind.NEWS) else FetchMethod.PAGE
        src = repo.add_source(
            s, competitor_id=c.id, url=url, kind=kind, method=method, label=SourceLabel.BLOG
        )
        assert src.id is not None
        return src.id


def run(engine: Engine, settings: Settings, web: FakeWeb, **kwargs: object) -> Run:
    run_id = pipeline.start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        background=False,
        fetcher_factory=web.factory(),
        **kwargs,  # type: ignore[arg-type]
    )
    assert run_id is not None
    with Session(engine) as s:
        r = s.get(Run, run_id)
        assert r is not None
        return r


def source(engine: Engine, source_id: int) -> Source:
    with Session(engine) as s:
        row = s.get(Source, source_id)
        assert row is not None
        return row


def rfc822(days_ago: int) -> str:
    return format_datetime(utcnow() - timedelta(days=days_ago), usegmt=True)


def test_feed_first_fetch_is_baseline_with_catch_up(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.xml(
        FEED,
        rss(
            [
                ("old-1", "https://acme.io/b/old-1", "Old one", rfc822(200)),
                ("old-2", "https://acme.io/b/old-2", "Old two", rfc822(45)),
                ("new-1", "https://acme.io/b/new-1", "Recent one", rfc822(3)),
                ("new-2", "https://acme.io/b/new-2", "Recent two", rfc822(10)),
            ]
        ),
    )
    web.html("https://acme.io/b/new-1", article("Recent one"))
    web.html("https://acme.io/b/new-2", article("Recent two"))
    sid = add(engine, FEED, SourceKind.FEED)

    r = run(engine, settings, web)
    assert r.status is RunStatus.DONE
    with Session(engine) as s:
        items = {i.guid: i for i in s.exec(select(FeedItem)).all()}
    assert {g for g, i in items.items() if i.is_baseline} == {"old-1", "old-2"}
    assert {g for g, i in items.items() if i.is_catch_up} == {"new-1", "new-2"}
    # Catch-up items had short summaries, so their pages were fetched; baseline items not.
    assert web.requested("https://acme.io/b/new-1") == 1
    assert web.requested("https://acme.io/b/old-1") == 0
    text_path = items["new-1"].text_path
    assert text_path is not None
    assert "paragraph 0" in (settings.data_dir / text_path).read_text()
    assert source(engine, sid).baseline_at is not None

    # Second fetch: one new item, which is neither baseline nor catch-up.
    web.xml(
        FEED,
        rss(
            [
                ("brand-new", "https://acme.io/b/brand-new", "Launch", rfc822(0)),
                ("new-1", "https://acme.io/b/new-1", "Recent one", rfc822(3)),
            ]
        ),
    )
    web.html("https://acme.io/b/brand-new", article("Launch"))
    run(engine, settings, web, force=True)
    with Session(engine) as s:
        new = s.exec(select(FeedItem).where(FeedItem.guid == "brand-new")).one()
        assert s.exec(select(FeedItem)).all().__len__() == 5
    assert (new.is_baseline, new.is_catch_up) == (False, False)


def test_page_snapshots_only_when_text_changes(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, article("Plans v1"))
    sid = add(engine, PAGE, SourceKind.PRICING)

    run(engine, settings, web)
    run(engine, settings, web, force=True)
    web.html(PAGE, article("Plans v2"))
    run(engine, settings, web, force=True)

    with Session(engine) as s:
        snaps = s.exec(select(Snapshot).order_by(col(Snapshot.fetched_at))).all()
    assert len(snaps) == 2
    assert snaps[0].content_hash != snaps[1].content_hash
    assert "Plans v2" in (settings.data_dir / snaps[1].text_path).read_text()
    src = source(engine, sid)
    # The baseline is not a change; the v1 -> v2 edit is, so detect set last_change_at.
    assert src.baseline_at is not None and src.last_change_at is not None


def test_conditional_get_uses_stored_etag(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, text=article("Plans"), headers={"content-type": "text/html", "etag": '"v1"'}
        )

    web.add(PAGE, handler)
    sid = add(engine, PAGE, SourceKind.PAGE)
    run(engine, settings, web)
    assert source(engine, sid).etag == '"v1"'
    r = run(engine, settings, web, force=True)
    assert r.status is RunStatus.DONE
    with Session(engine) as s:
        assert len(s.exec(select(Snapshot)).all()) == 1


def test_due_sources_only_and_priority_interval(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, article("Plans"))
    web.html("https://beta.io/pricing", article("Beta plans"))
    high = add(engine, PAGE, SourceKind.PAGE, priority=Priority.HIGH)
    normal = add(engine, "https://beta.io/pricing", SourceKind.PAGE, domain="beta.io")

    run(engine, settings, web)
    h, n = source(engine, high), source(engine, normal)
    assert h.next_fetch_at is not None and h.last_fetched_at is not None
    assert n.next_fetch_at is not None and n.last_fetched_at is not None
    assert h.next_fetch_at - h.last_fetched_at == timedelta(hours=6)
    assert n.next_fetch_at - n.last_fetched_at == timedelta(hours=24)

    # Nothing is due now: a normal run fetches nothing.
    before = len(web.requests)
    r = run(engine, settings, web)
    with Session(engine) as s:
        stage = s.exec(
            select(RunStage).where(RunStage.run_id == r.id, RunStage.stage == "fetch")
        ).one()
    assert stage.total == 0
    assert len(web.requests) == before


def test_paused_competitor_is_skipped(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, article("Plans"))
    sid = add(engine, PAGE, SourceKind.PAGE)
    with Session(engine) as s:
        repo.set_competitor_status(s, source(engine, sid).competitor_id, CompetitorStatus.PAUSED)
    run(engine, settings, web)
    assert web.requested(PAGE) == 0
    run(engine, settings, web, source_ids=[sid])  # "Run now" on the source still works
    assert web.requested(PAGE) == 1


def test_blocked_source_is_broken_at_once_and_recovers(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, "denied", status=403)
    sid = add(engine, PAGE, SourceKind.PAGE)

    r = run(engine, settings, web)
    assert r.status is RunStatus.PARTIAL
    src = source(engine, sid)
    assert src.status is SourceStatus.BROKEN
    assert src.last_error is not None and "403" in src.last_error
    assert src.next_fetch_at is not None and src.last_fetched_at is not None
    assert src.next_fetch_at - src.last_fetched_at >= timedelta(hours=24)

    web.html(PAGE, article("Plans"))
    run(engine, settings, web, force=True)
    src = source(engine, sid)
    assert (src.status, src.fail_count, src.last_error) == (SourceStatus.APPROVED, 0, None)


def test_transient_failures_break_source_after_three(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.add(PAGE, httpx.Response(500))
    sid = add(engine, PAGE, SourceKind.PAGE)
    for expected in (SourceStatus.APPROVED, SourceStatus.APPROVED, SourceStatus.BROKEN):
        run(engine, settings, web, force=True)
        assert source(engine, sid).status is expected
    assert source(engine, sid).fail_count == 3


def test_failing_source_does_not_block_others(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.add(PAGE, httpx.Response(403))
    web.html("https://beta.io/pricing", article("Beta plans"))
    add(engine, PAGE, SourceKind.PAGE)
    ok = add(engine, "https://beta.io/pricing", SourceKind.PAGE, domain="beta.io")
    r = run(engine, settings, web)
    assert r.status is RunStatus.PARTIAL
    with Session(engine) as s:
        stage = s.exec(
            select(RunStage).where(RunStage.run_id == r.id, RunStage.stage == "fetch")
        ).one()
        assert (stage.total, stage.done, stage.failed) == (2, 1, 1)
        assert s.exec(select(Snapshot).where(Snapshot.source_id == ok)).first() is not None


def test_unsupported_kind_is_skipped_quietly(engine: Engine, settings: Settings) -> None:
    sid = add(engine, "https://boards.greenhouse.io/acme", SourceKind.JOBS)
    r = run(engine, settings, FakeWeb())
    assert r.status is RunStatus.DONE
    assert source(engine, sid).status is SourceStatus.APPROVED


def test_snapshot_times_are_utc(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, article("Plans"))
    add(engine, PAGE, SourceKind.PAGE)
    run(engine, settings, web)
    with Session(engine) as s:
        snap = s.exec(select(Snapshot)).one()
    assert snap.fetched_at.tzinfo is UTC
    assert abs(snap.fetched_at - datetime.now(UTC)) < timedelta(minutes=1)
