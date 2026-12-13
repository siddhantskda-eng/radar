"""The scheduler tick: what is due, scheduled runs, the lock, intervals over a week."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar import pipeline, scheduler
from radar.db import repo
from radar.db.models import Run, RunStage, Source, StageItem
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
from radar.pipeline import lock
from radar.settings import Settings
from tests import fakemail
from tests.fakemail import FakeTransport
from tests.fakeweb import FakeWeb
from tests.test_notify import CONFIRMED, MON, recipient

START = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def page(text: str) -> str:
    body = "".join(
        f"<p>{text} paragraph {i} with enough words to be content.</p>" for i in range(4)
    )
    return f"<html><body><main><article><h1>{text}</h1>{body}</article></main></body></html>"


def source(
    engine: Engine,
    name: str,
    *,
    priority: Priority = Priority.NORMAL,
    next_fetch_at: datetime | None = None,
    last_fetched_at: datetime | None = None,
) -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name=name, domain=f"{name.lower()}.io", priority=priority)
        assert c.id is not None
        src = repo.add_source(s, competitor_id=c.id, url=f"https://{name.lower()}.io/changelog",
                              kind=SourceKind.PAGE, method=FetchMethod.PAGE,
                              label=SourceLabel.CHANGELOG,
                              status=SourceStatus.APPROVED)  # fmt: skip
        src.next_fetch_at = next_fetch_at
        src.last_fetched_at = last_fetched_at
        s.add(src)
        s.commit()
        assert src.id is not None
        return src.id


def web_for(*names: str) -> FakeWeb:
    web = FakeWeb()
    for name in names:
        web.html(f"https://{name.lower()}.io/changelog", page(name))
    return web


def tick(engine: Engine, settings: Settings, web: FakeWeb, at: datetime) -> int | None:
    return pipeline.run_due(
        engine, settings, background=False, fetcher_factory=web.factory(),
        mailer_factory=fakemail.no_mailer, now=lambda: at,
    )  # fmt: skip


def runs(engine: Engine) -> list[Run]:
    with Session(engine) as s:
        return list(s.exec(select(Run).order_by(col(Run.id))).all())


# --- due work ------------------------------------------------------------------------------


def test_due_sources(engine: Engine) -> None:
    now = START
    due = source(engine, "Due", next_fetch_at=now - timedelta(minutes=1))
    never = source(engine, "Never")
    source(engine, "Later", next_fetch_at=now + timedelta(hours=1))
    paused = source(engine, "Paused", next_fetch_at=now - timedelta(hours=1))
    with Session(engine) as s:
        p = s.get(Source, paused)
        assert p is not None
        repo.set_competitor_status(s, p.competitor_id, CompetitorStatus.PAUSED)
    work = pipeline.due_work(engine, now)
    assert work.source_ids == [due, never] and work.digests == 0
    assert pipeline.next_fetch_at(engine, now) == now  # one never fetched: due now


def test_first_digest_makes_sources_fetched_before_confirmation_due(
    engine: Engine, settings: Settings
) -> None:
    old = source(engine, "Old", next_fetch_at=MON + timedelta(hours=20),
                 last_fetched_at=CONFIRMED - timedelta(hours=1))  # fmt: skip
    source(engine, "Fresh", next_fetch_at=MON + timedelta(hours=20),
           last_fetched_at=CONFIRMED + timedelta(hours=1))  # fmt: skip
    assert pipeline.due_work(engine, MON).source_ids == []
    recipient(engine, settings, first_pending=True)
    assert pipeline.due_work(engine, MON).source_ids == [old]


def test_nothing_due_starts_no_run(engine: Engine, settings: Settings) -> None:
    source(engine, "Acme", next_fetch_at=START + timedelta(hours=3))
    assert tick(engine, settings, web_for("Acme"), START) is None
    assert runs(engine) == []


def test_scheduled_run_fetches_only_due_sources(engine: Engine, settings: Settings) -> None:
    due = source(engine, "Acme", next_fetch_at=START - timedelta(minutes=5))
    source(engine, "Brightly", next_fetch_at=START + timedelta(hours=3))
    web = web_for("Acme", "Brightly")
    run_id = tick(engine, settings, web, START)
    [run] = runs(engine)
    assert run.id == run_id and run.trigger is RunTrigger.SCHEDULED
    assert run.status is RunStatus.DONE
    assert web.requested("https://acme.io/changelog") == 1
    assert web.requested("https://brightly.io/changelog") == 0
    summary = pipeline.run_summary(engine, run.id)  # type: ignore[arg-type]
    assert summary is not None and summary.sources_fetched == 1
    with Session(engine) as s:
        src = s.get(Source, due)
        assert src is not None and src.next_fetch_at == START + timedelta(hours=24)


def test_lock_held_loses_nothing(engine: Engine, settings: Settings) -> None:
    source(engine, "Acme", next_fetch_at=START - timedelta(minutes=5))
    web = web_for("Acme")
    with Session(engine) as s:
        other = Run(trigger=RunTrigger.MANUAL)
        s.add(other)
        s.commit()
        assert other.id is not None
        other_id = other.id
    assert lock.try_acquire(engine, other_id)  # the lock uses the real clock

    assert tick(engine, settings, web, START) is None  # another run holds the lock
    assert web.requested("https://acme.io/changelog") == 0
    assert [r.id for r in runs(engine)] == [other_id]  # no orphan run row

    lock.release(engine, other_id)
    assert tick(engine, settings, web, START + timedelta(minutes=5)) is not None
    assert web.requested("https://acme.io/changelog") == 1  # still due, picked up next tick


def test_intervals_over_a_simulated_week(engine: Engine, settings: Settings) -> None:
    high = source(engine, "Acme", priority=Priority.HIGH)
    normal = source(engine, "Brightly")
    web = web_for("Acme", "Brightly")
    at = START
    while at < START + timedelta(days=7):
        tick(engine, settings, web, at)
        at += timedelta(minutes=settings.schedule.tick_minutes * 6)  # every 30 minutes
    with Session(engine) as s:
        items = s.exec(select(StageItem.item_key).where(StageItem.stage == "fetch")).all()
    fetched = Counter(int(k.split(":")[0]) for k in items)
    assert fetched[high] == 7 * 24 // 6  # every 6 hours
    assert fetched[normal] == 7  # every 24 hours


def test_due_digest_starts_a_run_without_due_sources(engine: Engine, settings: Settings) -> None:
    source(engine, "Acme", next_fetch_at=MON + timedelta(hours=5), last_fetched_at=MON)
    recipient(engine, settings)  # weekly, Monday 08:00 UTC: due at MON 09:00
    assert pipeline.due_work(engine, MON).digests == 1
    transport = FakeTransport()
    run_id = pipeline.run_due(
        engine, settings, background=False, fetcher_factory=FakeWeb().factory(),
        mailer_factory=fakemail.factory(transport, now=lambda: MON), now=lambda: MON,
    )  # fmt: skip
    assert run_id is not None
    with Session(engine) as s:
        notify = s.exec(
            select(RunStage).where(RunStage.run_id == run_id, RunStage.stage == "notify")
        ).one()
    assert notify.done == 1  # the digest slot was used (sent, or skipped when empty)
    assert pipeline.due_work(engine, MON).digests == 0


# --- the scheduler process -----------------------------------------------------------------


def test_tick_records_liveness_and_survives_errors(engine: Engine, settings: Settings) -> None:
    assert not scheduler.is_running(settings, START)

    def broken(*_: object, **__: object) -> int | None:
        raise RuntimeError("database is locked")

    assert scheduler.tick(engine, settings, now=lambda: START, start=broken) is None
    state = scheduler.read_state(settings)
    assert state is not None and state.tick_at == START
    assert scheduler.is_running(settings, START + timedelta(minutes=10))
    assert not scheduler.is_running(settings, START + timedelta(minutes=12))


def test_scheduler_jobs(engine: Engine, settings: Settings) -> None:
    sched = scheduler.build(engine, settings, blocking=False)
    jobs = {j.id: j for j in sched.get_jobs()}
    assert set(jobs) == {"tick", "retention"}
    assert jobs["tick"].trigger.interval == timedelta(minutes=5)
    assert str(jobs["retention"].trigger.fields[5]) == "3"  # hour field of the cron trigger
