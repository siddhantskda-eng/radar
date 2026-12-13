from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import Engine
from sqlmodel import Session

from radar.db import repo
from radar.db.models import Event
from radar.db.types import utcnow
from radar.enums import (
    CompetitorStatus,
    EventType,
    FetchMethod,
    SourceKind,
    SourceLabel,
    SourceStatus,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme.io", "acme.io"),
        ("https://www.Acme.io/pricing", "acme.io"),
        ("app.acme.co.uk", "app.acme.co.uk"),
        (" ACME.IO. ", "acme.io"),
    ],
)
def test_normalize_domain(raw: str, expected: str) -> None:
    assert repo.normalize_domain(raw) == expected


@pytest.mark.parametrize("raw", ["", "acme", "not a domain", "http://", "-acme.io"])
def test_normalize_domain_rejects(raw: str) -> None:
    with pytest.raises(repo.RepoError):
        repo.normalize_domain(raw)


def test_normalize_url() -> None:
    assert repo.normalize_url("Acme.io/Blog?x=1#top") == "https://acme.io/Blog?x=1"
    with pytest.raises(repo.RepoError):
        repo.normalize_url("ftp://acme.io")
    with pytest.raises(repo.RepoError):
        repo.normalize_url("https://u:p@acme.io/")


def test_competitor_limit_and_duplicates(engine: Engine) -> None:
    with Session(engine) as s:
        repo.add_competitor(s, name="A", domain="a.io", max_competitors=2)
        with pytest.raises(repo.RepoError, match="already"):
            repo.add_competitor(s, name="A2", domain="https://www.a.io", max_competitors=2)
        repo.add_competitor(s, name="B", domain="b.io", max_competitors=2)
        with pytest.raises(repo.RepoError, match="limit"):
            repo.add_competitor(s, name="C", domain="c.io", max_competitors=2)


def test_sources_and_approval(engine: Engine) -> None:
    with Session(engine) as s:
        c = repo.add_competitor(s, name="A", domain="a.io")
        assert c.id is not None
        proposed = repo.add_source(
            s, competitor_id=c.id, url="https://a.io/changelog", kind=SourceKind.PAGE,
            method=FetchMethod.PAGE, label=SourceLabel.CHANGELOG, status=SourceStatus.PROPOSED,
            reason="Linked from footer",
        )  # fmt: skip
        assert proposed.next_fetch_at is None
        with pytest.raises(repo.RepoError, match="already"):
            repo.add_source(
                s, competitor_id=c.id, url="a.io/changelog", kind=SourceKind.PAGE,
                method=FetchMethod.PAGE, label=SourceLabel.CHANGELOG,
            )  # fmt: skip
        assert proposed.id is not None
        assert repo.proposed_source_ids(s, c.id) == [proposed.id]
        assert repo.set_source_status(s, [proposed.id], SourceStatus.APPROVED) == 1
        s.refresh(proposed)
        assert proposed.status is SourceStatus.APPROVED and proposed.next_fetch_at is not None
        with pytest.raises(repo.RepoError):
            repo.set_source_status(s, [proposed.id], SourceStatus.BROKEN)


def test_overview_counts_and_health(engine: Engine) -> None:
    with Session(engine) as s:
        c = repo.add_competitor(s, name="A", domain="a.io")
        assert c.id is not None
        [overview] = repo.competitors_overview(s)
        assert overview.health == "grey"  # nothing to fetch yet

        ok = repo.add_source(
            s, competitor_id=c.id, url="https://a.io/blog", kind=SourceKind.FEED,
            method=FetchMethod.RSS, label=SourceLabel.BLOG,
        )  # fmt: skip
        broken = repo.add_source(
            s, competitor_id=c.id, url="https://a.io/pricing", kind=SourceKind.PRICING,
            method=FetchMethod.PAGE, label=SourceLabel.PRICING,
        )  # fmt: skip
        assert ok.id and broken.id
        [overview] = repo.competitors_overview(s)
        assert (overview.sources, overview.health) == (2, "green")

        broken.status = SourceStatus.BROKEN
        s.add(broken)
        s.add(Event(competitor_id=c.id, event_type=EventType.PRICING, title="t", summary="s"))
        s.add(Event(competitor_id=c.id, event_type=EventType.FEATURE, title="old", summary="s",
                    first_seen_at=utcnow() - timedelta(days=40)))  # fmt: skip
        s.commit()
        [overview] = repo.competitors_overview(s)
        assert (overview.broken, overview.health, overview.events_30d) == (1, "amber", 1)

        repo.set_competitor_status(s, c.id, CompetitorStatus.PAUSED)
        [overview] = repo.competitors_overview(s)
        assert overview.health == "grey"


def test_remove_competitor_cascades_sources(engine: Engine) -> None:
    with Session(engine) as s:
        c = repo.add_competitor(s, name="A", domain="a.io")
        assert c.id is not None
        repo.add_source(
            s, competitor_id=c.id, url="https://a.io/blog", kind=SourceKind.FEED,
            method=FetchMethod.RSS, label=SourceLabel.BLOG,
        )  # fmt: skip
        repo.remove_competitor(s, c.id)
        assert repo.competitors_overview(s) == []
        with pytest.raises(repo.RepoError):
            repo.sources_for(s, c.id) or repo.get_competitor(s, c.id)


# --- step 6: instant settings, feedback, mutes, event listing ------------------------------


def test_instant_settings_are_validated(engine: Engine, tmp_path: object) -> None:
    from radar.settings import Settings

    with Session(engine) as s:
        r = repo.add_recipient(s, "a@example.com", Settings())
        assert r.id is not None
        repo.update_recipient(s, r.id, instant_on=False, instant_threshold=80, daily_cap=2)
        got = repo.get_recipient(s, r.id)
        assert (got.instant_on, got.instant_threshold, got.daily_cap) == (False, 80, 2)
        with pytest.raises(repo.RepoError, match="below the instant threshold"):
            repo.update_recipient(s, r.id, digest_floor=80)
        with pytest.raises(repo.RepoError, match="between 0 and 100"):
            repo.update_recipient(s, r.id, instant_threshold=101)
        with pytest.raises(repo.RepoError, match="negative"):
            repo.update_recipient(s, r.id, daily_cap=-1)


def test_feedback_mutes_and_event_listing(engine: Engine) -> None:
    from radar.enums import EventType, FeedbackVia
    from radar.settings import Settings
    from tests.test_notify import MON, competitor_with_source, event

    sid = competitor_with_source(engine)
    launch = event(engine, sid, "Launched Stripe Connect", score=85)
    hiring = event(engine, sid, "Hiring in Berlin", event_type=EventType.HIRING, score=20,
                   at=MON - timedelta(days=5))  # fmt: skip
    with Session(engine) as s:
        r = repo.add_recipient(s, "a@example.com", Settings())
        assert r.id is not None
        repo.record_feedback(s, event_id=launch, value=-1, via=FeedbackVia.EMAIL, recipient_id=r.id)
        repo.record_feedback(s, event_id=launch, value=1, via=FeedbackVia.EMAIL, recipient_id=r.id)
        repo.record_feedback(s, event_id=launch, value=1, via=FeedbackVia.UI)
        with pytest.raises(repo.RepoError):
            repo.record_feedback(s, event_id=launch, value=2, via=FeedbackVia.UI)

        repo.add_mute(s, r.id, competitor_id=1, event_type=EventType.HIRING)
        repo.add_mute(s, r.id, competitor_id=1, event_type=EventType.HIRING)  # deduped
        repo.add_mute(s, r.id, keyword=" webinar ")
        assert [label for _, label in repo.mutes_for(s, r.id)] == [
            "Acme · Hiring",
            "keyword: webinar",
        ]
        with pytest.raises(repo.RepoError):
            repo.add_mute(s, r.id, keyword="  ")

        rows = repo.list_events(s)
        assert [row.event.id for row in rows] == [launch, hiring]  # newest first
        top = rows[0]
        assert (top.useful, top.not_useful) == (2, 0)
        assert top.sources[0].label is not None and top.sources[0].source.url.endswith("changelog")
        assert [row.event.id for row in repo.list_events(s, min_score=50)] == [launch]
        assert [row.event.id for row in repo.list_events(s, event_types=[EventType.HIRING])] == [
            hiring
        ]
        assert [row.event.id for row in repo.list_events(s, search="berlin")] == [hiring]
        assert repo.list_events(s, emailed=True) == []

        repo.set_noise(s, hiring)
        assert [row.event.id for row in repo.list_events(s)] == [launch]
        assert len(repo.list_events(s, include_noise=True)) == 2
