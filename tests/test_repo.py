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
