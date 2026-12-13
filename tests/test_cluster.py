"""Cluster stage v1: entity and embedding merges, official sources win, same-URL sources,
no embedding model."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import CandidateEvent, Change, Event, EventSource, Run
from radar.enums import (
    ChangeOutcome,
    EventType,
    FetchMethod,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
)
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from tests import fakellm
from tests.fakellm import FakeBackend, classification
from tests.fakeweb import FakeWeb
from tests.test_notify import MON


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        models={"small": "small-model", "embedding": "embed-model"},  # type: ignore[arg-type]
    )


def source(engine: Engine, competitor_id: int, url: str, label: SourceLabel) -> int:
    with Session(engine) as s:
        kind = SourceKind.NEWS if label is SourceLabel.NEWS_SEARCH else SourceKind.PAGE
        src = repo.add_source(s, competitor_id=competitor_id, url=url, kind=kind,
                              method=FetchMethod.PAGE, label=label,
                              status=SourceStatus.APPROVED)  # fmt: skip
        assert src.id is not None
        return src.id


def competitor(engine: Engine, name: str = "Acme") -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name=name, domain=f"{name.lower()}.io")
        assert c.id is not None
        return c.id


def candidate(
    engine: Engine,
    source_id: int,
    title: str,
    summary: str,
    *,
    at: Any = MON - timedelta(days=2),
    event_type: EventType = EventType.FEATURE,
    features: list[str] | None = None,
    catch_up: bool = False,
) -> int:
    with Session(engine) as s:
        change = Change(source_id=source_id, added_text=title, outcome=ChangeOutcome.EVENT,
                        detected_at=at, catch_up=catch_up)  # fmt: skip
        s.add(change)
        s.flush()
        assert change.id is not None
        entities = {"features": features or [], "partners": [], "plans": []}
        ce = CandidateEvent(change_id=change.id, event_type=event_type, title=title,
                            summary=summary, evidence_quote=title,
                            entities_json=json.dumps(entities),
                            prompt_version="classify.v1")  # fmt: skip
        s.add(ce)
        s.commit()
        assert ce.id is not None
        return ce.id


def cluster(engine: Engine, settings: Settings, backend: FakeBackend) -> Run:
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False,
        stages=[stage_named("cluster")], fetcher_factory=FakeWeb().factory(),
        llm_factory=fakellm.factory(backend), now=lambda: MON,
    )  # fmt: skip
    assert run_id is not None
    with Session(engine) as s:
        run = s.get(Run, run_id)
        assert run is not None
        return run


def events(engine: Engine) -> list[Event]:
    with Session(engine) as s:
        return list(s.exec(select(Event).order_by(Event.id)).all())  # type: ignore[arg-type]


def event_sources(engine: Engine) -> list[EventSource]:
    with Session(engine) as s:
        return list(s.exec(select(EventSource)).all())


def backend() -> FakeBackend:
    return FakeBackend(lambda _: classification())


def test_shared_entity_merges_and_official_source_wins(engine: Engine, settings: Settings) -> None:
    cid = competitor(engine)
    news = source(engine, cid, "https://news.google.com/acme", SourceLabel.NEWS_SEARCH)
    log = source(engine, cid, "https://acme.io/changelog", SourceLabel.CHANGELOG)
    candidate(engine, news, "Acme teams up with Stripe", "Press coverage of a payments deal.",
              at=MON - timedelta(days=3), features=["Stripe Connect"])  # fmt: skip
    candidate(engine, log, "Launched Stripe Connect integration",
              "Marketplaces can now split payouts.", at=MON - timedelta(days=1),
              features=["stripe connect"])  # fmt: skip
    cluster(engine, settings, backend())

    [ev] = events(engine)
    assert ev.title == "Launched Stripe Connect integration"  # official text replaces coverage
    assert ev.credibility == 1.0 and ev.first_seen_at == MON - timedelta(days=3)
    assert ev.updated_at == MON and ev.embedding is not None
    assert sorted(es.credibility for es in event_sources(engine)) == [0.6, 1.0]
    with Session(engine) as s:
        assert all(c.event_id == ev.id for c in s.exec(select(CandidateEvent)).all())


def test_similar_text_merges_and_different_text_does_not(
    engine: Engine, settings: Settings
) -> None:
    cid = competitor(engine)
    a = source(engine, cid, "https://acme.io/changelog", SourceLabel.CHANGELOG)
    b = source(engine, cid, "https://acme.io/blog", SourceLabel.BLOG)
    text = "Acme launches usage based billing for enterprise customers in Europe"
    candidate(engine, a, text, "Usage based billing now available for enterprise.")
    candidate(engine, b, text, "Usage based billing now available for enterprise customers.")
    candidate(engine, b, "Hiring a head of sales in Singapore", "A new sales role in Asia.",
              event_type=EventType.HIRING)  # fmt: skip
    fake = backend()
    cluster(engine, settings, fake)

    found = events(engine)
    assert [e.title for e in found] == [text, "Hiring a head of sales in Singapore"]
    assert len(event_sources(engine)) == 3
    assert fake.embed_calls  # embeddings were asked for


def test_other_competitors_never_merge(engine: Engine, settings: Settings) -> None:
    for name in ("Acme", "Brightly"):
        sid = source(
            engine, competitor(engine, name), f"https://{name}.io/log", SourceLabel.CHANGELOG
        )
        candidate(engine, sid, "Launched Stripe Connect", "Payouts.", features=["Stripe Connect"])
    cluster(engine, settings, backend())
    assert len(events(engine)) == 2


def test_same_url_adds_no_second_source(engine: Engine, settings: Settings) -> None:
    cid = competitor(engine)
    log = source(engine, cid, "https://acme.io/changelog", SourceLabel.CHANGELOG)
    first = candidate(
        engine, log, "Launched Stripe Connect", "Payouts.", features=["Stripe Connect"]
    )
    second = candidate(engine, log, "Stripe Connect now in beta for all", "Wider rollout.",
                       features=["Stripe Connect"], at=MON - timedelta(days=1))  # fmt: skip
    cluster(engine, settings, backend())
    cluster(engine, settings, backend())  # rerun: nothing left to do

    [ev] = events(engine)
    assert len(event_sources(engine)) == 1
    with Session(engine) as s:
        ids = {s.get(CandidateEvent, i).event_id for i in (first, second)}  # type: ignore[union-attr]
    assert ids == {ev.id}


def test_without_embedding_model_entities_still_merge(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", models={"small": "small-model"})  # type: ignore[arg-type]
    cid = competitor(engine)
    log = source(engine, cid, "https://acme.io/changelog", SourceLabel.CHANGELOG)
    blog = source(engine, cid, "https://acme.io/blog", SourceLabel.BLOG)
    text = "Acme launches usage based billing for enterprise customers"
    candidate(engine, log, text, "Billing.", features=["Usage billing"])
    candidate(engine, blog, "Usage billing is here", "Billing.", features=["usage billing"])
    candidate(engine, blog, text, "Billing.")  # same words, but no embeddings to compare
    fake = backend()
    cluster(engine, settings, fake)
    assert len(events(engine)) == 2 and fake.embed_calls == []
    assert all(e.embedding is None for e in events(engine))


def test_events_outside_the_window_do_not_merge(engine: Engine, settings: Settings) -> None:
    cid = competitor(engine)
    log = source(engine, cid, "https://acme.io/changelog", SourceLabel.CHANGELOG)
    blog = source(engine, cid, "https://acme.io/blog", SourceLabel.BLOG)
    candidate(engine, log, "Launched Stripe Connect", "Payouts.", features=["Stripe Connect"],
              at=MON - timedelta(days=40))  # fmt: skip
    candidate(engine, blog, "Stripe Connect update", "Payouts.", features=["Stripe Connect"])
    cluster(engine, settings, backend())
    assert len(events(engine)) == 2
