"""Digests: slots, first digest, never twice, filters, owner notes; interim cluster stage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import (
    CandidateEvent,
    Change,
    EmailEvent,
    EmailSend,
    Event,
    EventSource,
    Mute,
    Recipient,
    Run,
    RunStage,
    Source,
)
from radar.enums import (
    ChangeOutcome,
    DigestFrequency,
    EmailStatus,
    EventType,
    EvidenceSide,
    FetchMethod,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
    Weekday,
)
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from radar.stages.notify import latest_slot
from tests import fakemail
from tests.fakemail import FakeTransport
from tests.fakeweb import FakeWeb

MON = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)  # a Monday, 09:00 UTC
CONFIRMED = MON - timedelta(days=10)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


# --- data helpers --------------------------------------------------------------------------


def competitor_with_source(
    engine: Engine, name: str = "Acme", *, fetched: datetime | None = MON
) -> int:
    with Session(engine) as s:
        c = repo.add_competitor(s, name=name, domain=f"{name.lower()}.io")
        assert c.id is not None
        src = repo.add_source(s, competitor_id=c.id, url=f"https://{name.lower()}.io/changelog",
                              kind=SourceKind.PAGE, method=FetchMethod.PAGE,
                              label=SourceLabel.CHANGELOG,
                              status=SourceStatus.APPROVED)  # fmt: skip
        src.last_fetched_at = fetched
        s.add(src)
        s.commit()
        assert src.id is not None
        return src.id


def candidate(engine: Engine, source_id: int, title: str, **kw: Any) -> int:
    """A classified change, as classify leaves it."""
    with Session(engine) as s:
        change = Change(source_id=source_id, added_text=f"{title}. Details here.",
                        outcome=ChangeOutcome.EVENT,
                        detected_at=kw.pop("detected_at", MON - timedelta(days=2)),
                        catch_up=kw.pop("catch_up", False))  # fmt: skip
        s.add(change)
        s.flush()
        assert change.id is not None
        ce = CandidateEvent(change_id=change.id, event_type=kw.pop("event_type", EventType.FEATURE),
                            title=title, summary=f"{title} summary.",
                            evidence_quote=f"{title}. Details here.",
                            evidence_side=kw.pop("side", EvidenceSide.ADDED),
                            prompt_version="classify.v1")  # fmt: skip
        s.add(ce)
        s.commit()
        assert ce.id is not None
        return ce.id


def event(engine: Engine, source_id: int, title: str, *, at: datetime = MON - timedelta(days=2),
          **kw: Any) -> int:  # fmt: skip
    """An event with one source, as the cluster stage leaves it."""
    ce_id = candidate(engine, source_id, title, detected_at=at, **kw)
    with Session(engine) as s:
        ce = s.get(CandidateEvent, ce_id)
        src = s.get(Source, source_id)
        assert ce is not None and src is not None
        ev = Event(competitor_id=src.competitor_id, event_type=ce.event_type, title=title,
                   summary=ce.summary, credibility=1.0, first_seen_at=at,
                   updated_at=at)  # fmt: skip
        s.add(ev)
        s.flush()
        assert ev.id is not None
        s.add(EventSource(event_id=ev.id, change_id=ce.change_id, url=src.url,
                          source_kind=src.kind, credibility=1.0,
                          evidence_quote=ce.evidence_quote))  # fmt: skip
        s.commit()
        return ev.id


def recipient(
    engine: Engine,
    settings: Settings,
    email: str = "a@example.com",
    *,
    first_pending: bool = False,
    **values: Any,
) -> int:
    with Session(engine) as s:
        r = repo.add_recipient(s, email, settings)
        assert r.id is not None
        repo.confirm_recipient(s, r.id, CONFIRMED)
        r = repo.get_recipient(s, r.id)
        r.first_digest_pending = first_pending
        for k, v in values.items():
            setattr(r, k, v)
        s.add(r)
        s.commit()
        return r.id


def notify(engine: Engine, settings: Settings, transport: FakeTransport, now: datetime) -> Run:
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False,
        stages=[stage_named("cluster"), stage_named("notify")],
        fetcher_factory=FakeWeb().factory(),
        mailer_factory=fakemail.factory(transport, now=lambda: now), now=lambda: now,
    )  # fmt: skip
    assert run_id is not None
    with Session(engine) as s:
        run = s.get(Run, run_id)
        assert run is not None
        return run


def sends(engine: Engine) -> list[EmailSend]:
    with Session(engine) as s:
        return list(s.exec(select(EmailSend).order_by(EmailSend.id)).all())  # type: ignore[arg-type]


# --- slots ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("freq", "day", "tz", "at", "now", "slot"),
    [
        ("daily", "mon", "UTC", "08:00", MON, "daily:2026-12-14"),
        ("daily", "mon", "UTC", "10:00", MON, "daily:2026-12-13"),
        ("weekly", "mon", "UTC", "08:00", MON, "weekly:2026-12-14"),
        ("weekly", "mon", "UTC", "10:00", MON, "weekly:2026-12-07"),
        ("weekly", "fri", "UTC", "08:00", MON, "weekly:2026-12-11"),
        # 09:00 UTC is 14:30 in Kolkata: today's 08:00 local has passed.
        ("daily", "mon", "Asia/Kolkata", "08:00", MON, "daily:2026-12-14"),
        # 09:00 UTC is 04:00 in New York: the latest 08:00 there was yesterday.
        ("daily", "mon", "America/New_York", "08:00", MON, "daily:2026-12-13"),
    ],
)
def test_latest_slot(freq: str, day: str, tz: str, at: str, now: datetime, slot: str) -> None:
    r = Recipient(email="a@example.com", digest_frequency=DigestFrequency(freq),
                  digest_day=Weekday(day), timezone=tz, digest_time=at)  # fmt: skip
    found = latest_slot(r, now)
    assert found is not None and found.key == slot and found.at <= now


def test_digest_off_has_no_slot() -> None:
    r = Recipient(email="a@example.com", digest_frequency=DigestFrequency.OFF)
    assert latest_slot(r, MON) is None


# --- interim cluster -----------------------------------------------------------------------


def test_cluster_makes_one_event_per_candidate(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    candidate(engine, sid, "Launched Stripe Connect", catch_up=True, side=EvidenceSide.REMOVED)
    notify(engine, settings, FakeTransport(), MON)
    notify(engine, settings, FakeTransport(), MON)  # rerun: no duplicate
    with Session(engine) as s:
        [ev] = s.exec(select(Event)).all()
        [es] = s.exec(select(EventSource)).all()
    assert ev.title == "Launched Stripe Connect" and ev.catch_up and ev.credibility == 1.0
    assert es.event_id == ev.id and es.url == "https://acme.io/changelog"


# --- regular digests -----------------------------------------------------------------------


def test_weekly_digest_sent_once_per_slot_and_events_never_repeat(
    engine: Engine, settings: Settings
) -> None:
    sid = competitor_with_source(engine)
    competitor_with_source(engine, "Brightly")
    event(engine, sid, "Launched Stripe Connect")
    rid = recipient(engine, settings)
    transport = FakeTransport()

    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert msg.subject == "[Radar] Weekly digest: 1 update worth your time (7\u201313 Dec)"
    assert "Launched Stripe Connect" in msg.text and "No changes: Brightly" in msg.text
    assert msg.unsubscribe_url and "/u/one-click/" in msg.unsubscribe_url
    [send] = sends(engine)
    assert send.slot == "weekly:2026-12-14" and send.recipient_id == rid
    with Session(engine) as s:
        assert len(s.exec(select(EmailEvent)).all()) == 1

    notify(engine, settings, transport, MON + timedelta(hours=3))  # same slot
    assert len(transport.sent) == 1

    event(engine, sid, "Added SSO", at=MON + timedelta(days=3))
    notify(engine, settings, transport, MON + timedelta(days=7))
    assert len(transport.sent) == 2
    latest = transport.sent[-1]
    assert "Added SSO" in latest.text and "Launched Stripe Connect" not in latest.text


def test_slot_before_confirmation_is_not_sent(engine: Engine, settings: Settings) -> None:
    competitor_with_source(engine)
    recipient(engine, settings, confirmed_at=MON - timedelta(minutes=30))  # after 08:00
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    assert transport.sent == [] and sends(engine) == []


def test_empty_digest_is_skipped_unless_send_empty(engine: Engine, settings: Settings) -> None:
    competitor_with_source(engine)
    recipient(engine, settings)
    recipient(engine, settings, "b@example.com", send_empty=True)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert msg.to == "b@example.com" and "no new updates" in msg.subject
    skipped = [s for s in sends(engine) if s.status is EmailStatus.SKIPPED]
    assert len(skipped) == 1 and skipped[0].slot == "weekly:2026-12-14"


def test_filters_weight_mutes_and_scores(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    keep = event(engine, sid, "Launched Stripe Connect")
    event(engine, sid, "Updated the privacy policy", event_type=EventType.OTHER)  # weight 0
    event(engine, sid, "Hosted a webinar", event_type=EventType.CAMPAIGN)
    low = event(engine, sid, "Fixed a typo in pricing", event_type=EventType.PRICING)
    with Session(engine) as s:
        low_event = s.get(Event, low)
        assert low_event is not None
        low_event.score = 10  # below the default floor of 30
        s.add(low_event)
        s.commit()
    rid = recipient(engine, settings)
    with Session(engine) as s:
        s.add(Mute(recipient_id=rid, keyword="webinar"))
        s.commit()
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert "Launched Stripe Connect" in msg.text
    for dropped in ("privacy policy", "webinar", "typo"):
        assert dropped not in msg.text
    with Session(engine) as s:
        assert [e.event_id for e in s.exec(select(EmailEvent)).all()] == [keep]


def test_top_five_then_by_competitor(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    for i in range(7):
        event(engine, sid, f"Shipped feature {i}", at=MON - timedelta(days=1, hours=i))
    recipient(engine, settings)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    text = transport.sent[0].text
    top, rest = text.split("BY COMPETITOR")
    assert top.count(" summary.") == 5  # full blocks
    assert rest.count("[Feature] Shipped feature") == 2  # one line each


def test_owner_gets_broken_sources(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    event(engine, sid, "Launched Stripe Connect")
    with Session(engine) as s:
        c = repo.get_competitor(s, 1)
        broken = repo.add_source(s, competitor_id=1, url="https://acme.io/pricing",
                                 kind=SourceKind.PRICING, method=FetchMethod.PAGE,
                                 label=SourceLabel.PRICING, status=SourceStatus.BROKEN)  # fmt: skip
        assert c and broken
    recipient(engine, settings)  # first confirmed: owner
    recipient(engine, settings, "b@example.com")
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    owner_mail, other = transport.to("a@example.com")[0], transport.to("b@example.com")[0]
    assert "STOPPED WORKING" in owner_mail.text and "https://acme.io/pricing" in owner_mail.text
    assert "STOPPED WORKING" not in other.text


# --- first digest --------------------------------------------------------------------------


def test_first_digest_waits_for_a_full_check(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine, fetched=CONFIRMED - timedelta(hours=1))
    event(engine, sid, "Old launch", at=MON - timedelta(days=20), catch_up=True)
    rid = recipient(engine, settings, first_pending=True)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    assert transport.sent == []  # source not fetched since the confirmation

    with Session(engine) as s:
        src = s.get(Source, sid)
        assert src is not None
        src.last_fetched_at = MON - timedelta(minutes=5)
        s.add(src)
        s.add(Change(source_id=sid, added_text="unclassified", outcome=ChangeOutcome.PENDING))
        s.commit()
    notify(engine, settings, transport, MON)
    assert transport.sent == []  # a change still waits for classification

    with Session(engine) as s:
        for ch in s.exec(select(Change).where(Change.outcome == ChangeOutcome.PENDING)).all():
            ch.outcome = ChangeOutcome.NOISE
            s.add(ch)
        s.commit()
    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert msg.subject == "[Radar] Your first digest: 1 update from the last 30 days"
    assert "Old launch" in msg.text and "From now on you'll get weekly digests" in msg.text
    [send] = sends(engine)
    assert send.is_first_digest
    with Session(engine) as s:
        r = s.get(Recipient, rid)
        assert r is not None and not r.first_digest_pending

    # The regular schedule continues; the first digest's events are not repeated.
    notify(engine, settings, transport, MON + timedelta(days=7))
    assert len(transport.sent) == 1  # nothing new: skipped
    assert sends(engine)[-1].status is EmailStatus.SKIPPED


# --- failures and setup --------------------------------------------------------------------


def test_transport_failure_records_nothing_and_retries(
    engine: Engine, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("radar.pipeline.runner.ITEM_RETRIES", 0)
    sid = competitor_with_source(engine)
    event(engine, sid, "Launched Stripe Connect")
    recipient(engine, settings)
    transport = FakeTransport(fail=True)
    run = notify(engine, settings, transport, MON)
    assert run.status is RunStatus.PARTIAL and sends(engine) == []
    transport.fail = False
    notify(engine, settings, transport, MON + timedelta(minutes=5))
    assert len(transport.sent) == 1 and len(sends(engine)) == 1


def test_notify_skipped_without_email_setup(engine: Engine, settings: Settings) -> None:
    recipient(engine, settings)
    run_id = pipeline.start_run(engine, settings, trigger=RunTrigger.MANUAL, background=False,
                                stages=[stage_named("notify")],
                                fetcher_factory=FakeWeb().factory())  # fmt: skip
    with Session(engine) as s:
        [row] = s.exec(select(RunStage).where(RunStage.run_id == run_id)).all()
    assert row.status is RunStatus.SKIPPED and row.note and "smtp.host" in row.note


def test_first_digest_is_sent_even_when_empty(engine: Engine, settings: Settings) -> None:
    competitor_with_source(engine)
    recipient(engine, settings, first_pending=True)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert msg.subject == "[Radar] Your first digest: 0 updates from the last 30 days"
    assert "No new updates worth your time" in msg.text
