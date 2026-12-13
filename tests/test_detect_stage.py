"""Fetch + detect end to end on a fake web and a temp database."""

from __future__ import annotations

from datetime import timedelta
from email.utils import format_datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import Change, Run, RunStage, Source, StageItem
from radar.db.types import utcnow
from radar.enums import FetchMethod, RunStatus, RunTrigger, SourceKind, SourceLabel
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from tests.fakeweb import FakeWeb, rss

PAGE = "https://acme.io/features"
FEED = "https://acme.io/changelog/feed"
INTRO = (
    "Acme Payments lets online stores accept cards, wallets and bank transfers "
    "with one integration and a single dashboard for refunds."
)
LAUNCH = "New: Stripe Connect integration lets marketplaces split payouts between sellers."


def page(*paragraphs: str, footer: str = "Updated 12 Dec 2026") -> str:
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    return (
        "<html><head><title>Features</title></head><body><nav><a href='/'>Home</a></nav>"
        f"<main><article><h1>Features</h1>{body}<p>{footer}</p></article></main>"
        "<footer>© 2026 Acme Inc.</footer></body></html>"
    )


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def add_source(engine: Engine, url: str, kind: SourceKind, label: SourceLabel) -> int:
    with Session(engine) as s:
        existing = s.exec(select(Source)).first()
        competitor_id = existing.competitor_id if existing else None
        if competitor_id is None:
            c = repo.add_competitor(s, name="Acme", domain="acme.io")
            competitor_id = c.id
        assert competitor_id is not None
        method = FetchMethod.RSS if kind is SourceKind.FEED else FetchMethod.PAGE
        src = repo.add_source(
            s, competitor_id=competitor_id, url=url, kind=kind, method=method, label=label
        )
        assert src.id is not None
        return src.id


def run(engine: Engine, settings: Settings, web: FakeWeb, **kwargs: object) -> Run:
    run_id = pipeline.start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        background=False,
        force=True,
        fetcher_factory=web.factory(),
        **kwargs,  # type: ignore[arg-type]
    )
    assert run_id is not None
    with Session(engine) as s:
        r = s.get(Run, run_id)
        assert r is not None
        return r


def changes(engine: Engine) -> list[Change]:
    with Session(engine) as s:
        return list(s.exec(select(Change)).all())


def test_page_change_detected_after_baseline(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, page(INTRO))
    sid = add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)

    run(engine, settings, web)  # baseline
    assert changes(engine) == []

    web.html(PAGE, page(INTRO, LAUNCH))
    r = run(engine, settings, web)
    assert r.status is RunStatus.DONE
    [change] = changes(engine)
    assert change.added_text == LAUNCH
    assert change.removed_text == ""
    assert change.before_snapshot_id is not None and change.after_snapshot_id is not None
    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None and src.last_change_at == change.detected_at
        stages = s.exec(
            select(RunStage).where(RunStage.run_id == r.id).order_by(RunStage.id)  # type: ignore[arg-type]
        ).all()
    expected = ["discover", "fetch", "detect", "classify", "cluster", "score", "notify"]
    assert [st.stage for st in stages] == expected


def test_date_only_edit_makes_no_change(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, page(INTRO, LAUNCH, footer="Updated 12 Dec 2026"))
    add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    run(engine, settings, web)
    web.html(PAGE, page(INTRO, LAUNCH, footer="Updated 13 Dec 2026"))
    run(engine, settings, web)
    assert changes(engine) == []
    # The new snapshot was still diffed (and marked done), so it is not retried forever.
    with Session(engine) as s:
        done = s.exec(select(StageItem).where(StageItem.stage == "detect")).all()
    assert len(done) == 1


def test_removal_is_a_change(engine: Engine, settings: Settings) -> None:
    gone = "Enterprise plan includes a dedicated success manager and a 99.99% uptime SLA."
    web = FakeWeb()
    web.html(PAGE, page(INTRO, gone))
    add_source(engine, PAGE, SourceKind.PRICING, SourceLabel.PRICING)
    run(engine, settings, web)
    web.html(PAGE, page(INTRO))
    run(engine, settings, web)
    [change] = changes(engine)
    assert (change.added_text, change.removed_text) == ("", gone)
    with Session(engine) as s:
        [row] = repo.list_changes(s)
    assert row.is_removal and row.title.startswith("Removed: Enterprise plan")


def test_feed_items_become_changes_except_baseline(engine: Engine, settings: Settings) -> None:
    def ago(days: int) -> str:
        return format_datetime(utcnow() - timedelta(days=days), usegmt=True)

    web = FakeWeb()
    web.xml(
        FEED,
        rss(
            [
                ("old", "https://acme.io/c/old", "Old release", ago(90)),
                ("recent", "https://acme.io/c/recent", "Recent release", ago(5)),
            ]
        ),
    )
    add_source(engine, FEED, SourceKind.FEED, SourceLabel.CHANGELOG)
    run(engine, settings, web)
    [catch_up] = changes(engine)
    assert catch_up.catch_up and catch_up.added_text.startswith("Recent release")

    web.xml(
        FEED,
        rss(
            [
                ("launch", "https://acme.io/c/launch", "Stripe Connect", ago(0)),
                ("recent", "https://acme.io/c/recent", "Recent release", ago(5)),
            ]
        ),
    )
    run(engine, settings, web)
    new = [c for c in changes(engine) if not c.catch_up]
    assert len(new) == 1 and new[0].added_text.startswith("Stripe Connect")
    with Session(engine) as s:
        rows = repo.list_changes(s)
        assert [r.title for r in rows] == ["Stripe Connect", "Recent release"]
        assert len(repo.list_changes(s, include_catch_up=False)) == 1
        assert [r.title for r in repo.list_changes(s, search="stripe")] == ["Stripe Connect"]


def test_detect_is_idempotent(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, page(INTRO))
    add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    run(engine, settings, web)
    web.html(PAGE, page(INTRO, LAUNCH))
    run(engine, settings, web)
    assert len(changes(engine)) == 1

    # Forget that detect ran (as if a crash happened before the resume point was written)
    # and run it again: the unique index keeps it at one change.
    with Session(engine) as s:
        for item in s.exec(select(StageItem).where(StageItem.stage == "detect")).all():
            s.delete(item)
        s.commit()
    run(engine, settings, web, stages=[stage_named("detect")])
    assert len(changes(engine)) == 1


def test_missing_snapshot_text_is_skipped(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    web.html(PAGE, page(INTRO))
    add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    run(engine, settings, web)
    web.html(PAGE, page(INTRO, LAUNCH))
    run(engine, settings, web, stages=[stage_named("fetch")])
    for path in (settings.data_dir / "snapshots").rglob("*.txt"):
        path.unlink()
    r = run(engine, settings, web, stages=[stage_named("detect")])
    assert r.status is RunStatus.DONE
    assert changes(engine) == []
