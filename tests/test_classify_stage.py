"""Classify end to end: fetch + detect + classify on a fake web and a fake LLM."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import CandidateEvent, Change, LLMCall, Run, RunStage
from radar.enums import (
    ChangeOutcome,
    EventType,
    EvidenceSide,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
)
from radar.llm.client import LLMIncomplete, LLMRefusal, Usage
from radar.settings import Settings
from tests import fakellm
from tests.fakellm import FakeBackend, classification
from tests.fakeweb import FakeWeb
from tests.test_detect_stage import INTRO, LAUNCH, PAGE, add_source, page

PRICES = {"small-model": {"input": 1.0, "output": 4.0}}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        models={"small": "small-model"},  # type: ignore[arg-type]
        prices_usd_per_1m_tokens=PRICES,  # type: ignore[arg-type]
    )


def run(engine: Engine, settings: Settings, web: FakeWeb, backend: FakeBackend | None) -> Run:
    run_id = pipeline.start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        background=False,
        force=True,
        fetcher_factory=web.factory(),
        llm_factory=fakellm.factory(backend) if backend else (lambda *_: None),
    )
    assert run_id is not None
    with Session(engine) as s:
        r = s.get(Run, run_id)
        assert r is not None
        return r


def page_change(engine: Engine, settings: Settings, backend: FakeBackend | None) -> Run:
    """Baseline a page, then add the launch paragraph; returns the second run."""
    web = FakeWeb()
    web.html(PAGE, page(INTRO))
    add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    run(engine, settings, web, backend)
    web.html(PAGE, page(INTRO, LAUNCH))
    return run(engine, settings, web, backend)


def outcome(engine: Engine) -> ChangeOutcome:
    with Session(engine) as s:
        [change] = s.exec(select(Change)).all()
        return change.outcome


def candidates(engine: Engine) -> list[CandidateEvent]:
    with Session(engine) as s:
        return list(s.exec(select(CandidateEvent)).all())


def stage_row(engine: Engine, run_id: int | None, name: str) -> RunStage:
    with Session(engine) as s:
        row = s.exec(
            select(RunStage).where(RunStage.run_id == run_id, RunStage.stage == name)
        ).one()
        return row


def test_change_becomes_candidate_event(engine: Engine, settings: Settings) -> None:
    backend = FakeBackend(
        lambda _: classification(
            title="  Launched   Stripe Connect integration ",
            effective_date="2026-12-12",
            entities={
                "features": ["Stripe Connect", "Stripe Connect"],
                "partners": ["Stripe"],
                "regions": [],
                "plans": [],
                "prices": [],
            },
        )
    )
    r = page_change(engine, settings, backend)
    assert r.status is RunStatus.DONE
    assert r.cost_usd > 0
    [ce] = candidates(engine)
    assert ce.event_type is EventType.FEATURE
    assert ce.title == "Launched Stripe Connect integration"
    assert ce.evidence_side is EvidenceSide.ADDED
    assert str(ce.effective_date) == "2026-12-12"
    assert json.loads(ce.entities_json)["features"] == ["Stripe Connect"]
    assert ce.prompt_version == "classify.v1"
    assert outcome(engine) is ChangeOutcome.EVENT
    # The model saw the change as data inside <source> tags, with context.
    [first] = backend.calls
    assert "Competitor: Acme (acme.io)" in first["input"]
    assert f'<source url="{PAGE}">' in first["input"]
    assert "ADDED:\n" + LAUNCH in first["input"]


def test_noise_is_dropped(engine: Engine, settings: Settings) -> None:
    page_change(engine, settings, FakeBackend(lambda _: classification(event_type="noise")))
    assert candidates(engine) == []
    assert outcome(engine) is ChangeOutcome.NOISE


def test_quote_not_in_text_is_dropped(engine: Engine, settings: Settings) -> None:
    invented = classification(evidence_quote="Acme now supports PayPal payouts worldwide")
    page_change(engine, settings, FakeBackend(lambda _: invented))
    assert candidates(engine) == []
    assert outcome(engine) is ChangeOutcome.NO_EVIDENCE


def test_wrong_side_is_corrected(engine: Engine, settings: Settings) -> None:
    page_change(engine, settings, FakeBackend(lambda _: classification(evidence_side="removed")))
    [ce] = candidates(engine)
    assert ce.evidence_side is EvidenceSide.ADDED


def test_refusal_is_final_and_not_retried(engine: Engine, settings: Settings) -> None:
    backend = FakeBackend(lambda _: LLMRefusal("no"))
    r = page_change(engine, settings, backend)
    assert r.status is RunStatus.DONE
    assert outcome(engine) is ChangeOutcome.REFUSED
    assert len(backend.calls) == 1


def test_incomplete_answer_is_retried_next_run(engine: Engine, settings: Settings) -> None:
    answers: list[object] = [LLMIncomplete("cut off")] * 3 + [classification()]
    backend = FakeBackend(lambda _: answers.pop(0))  # type: ignore[arg-type,return-value]
    r = page_change(engine, settings, backend)
    assert r.status is RunStatus.PARTIAL
    assert outcome(engine) is ChangeOutcome.PENDING
    r2 = run(engine, settings, FakeWeb(), backend)
    assert stage_row(engine, r2.id, "classify").status is RunStatus.DONE
    assert outcome(engine) is ChangeOutcome.EVENT


def test_no_llm_skips_classify_with_a_note(engine: Engine, settings: Settings) -> None:
    r = page_change(engine, settings, None)
    assert r.status is RunStatus.DONE
    row = stage_row(engine, r.id, "classify")
    assert row.status is RunStatus.SKIPPED
    assert row.note is not None and "OpenAI" in row.note
    assert outcome(engine) is ChangeOutcome.PENDING
    # Classified later, once a key is set.
    run(engine, settings, FakeWeb(), FakeBackend(lambda _: classification()))
    assert outcome(engine) is ChangeOutcome.EVENT


def test_budget_stop_leaves_items_pending(engine: Engine, settings: Settings) -> None:
    web = FakeWeb()
    urls = [f"https://acme.io/features/{i}" for i in range(3)]
    for url in urls:
        web.html(url, page(INTRO))
        add_source(engine, url, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    run(engine, settings, web, None)  # baselines
    for url in urls:
        web.html(url, page(INTRO, LAUNCH))
    limits = settings.limits.model_copy(update={"max_usd_per_run": 0.0015, "concurrency": 1})
    tight = settings.model_copy(update={"limits": limits})
    # Each call costs $0.001 (1000 input tokens at $1/1M): two calls fit, the third is refused.
    backend = FakeBackend(lambda _: classification(), usage=Usage(1000, 0, 0))
    r = run(engine, tight, web, backend)
    assert r.status is RunStatus.STOPPED_BUDGET
    row = stage_row(engine, r.id, "classify")
    assert row.status is RunStatus.STOPPED_BUDGET
    assert row.note is not None and "max_usd_per_run" in row.note
    with Session(engine) as s:
        outcomes = sorted(c.outcome.value for c in s.exec(select(Change)).all())
        assert len(s.exec(select(LLMCall)).all()) == 2
    assert outcomes == ["event", "event", "pending"]

    # The next run has a fresh run budget and finishes the rest.
    r2 = run(engine, tight, web, backend)
    assert r2.status is RunStatus.DONE
    with Session(engine) as s:
        assert all(c.outcome is ChangeOutcome.EVENT for c in s.exec(select(Change)).all())


def test_month_budget_reached_skips_classify(engine: Engine, settings: Settings) -> None:
    with Session(engine) as s:
        s.add(LLMCall(stage="classify", model="small-model", prompt_version="p", cost_usd=99))
        s.commit()
    backend = FakeBackend(lambda _: classification())
    r = page_change(engine, settings, backend)
    assert r.status is RunStatus.STOPPED_BUDGET
    row = stage_row(engine, r.id, "classify")
    assert row.status is RunStatus.SKIPPED and row.note and "max_usd_per_month" in row.note
    assert backend.calls == []
    assert outcome(engine) is ChangeOutcome.PENDING
    assert backend.closed


def test_list_changes_hides_dropped_and_filters_types(engine: Engine, settings: Settings) -> None:
    page_change(engine, settings, FakeBackend(lambda _: classification(event_type="pricing")))
    with Session(engine) as s:
        [row] = repo.list_changes(s)
        assert row.title == "Launched Stripe Connect integration"
        assert row.candidate is not None and row.entities["partners"] == ["Stripe"]
        assert repo.list_changes(s, event_types=[EventType.FEATURE]) == []
        assert len(repo.list_changes(s, event_types=[EventType.PRICING])) == 1
        assert len(repo.list_changes(s, search="marketplaces")) == 1
        change = s.exec(select(Change)).one()
        change.outcome = ChangeOutcome.NOISE
        s.add(change)
        s.commit()
        assert repo.list_changes(s) == []
        assert len(repo.list_changes(s, include_dropped=True)) == 1
