"""Instant alerts: eligibility, batches of 3, the daily cap, holding over the cap, email
summaries, and the feedback and mute links they carry."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import EmailEvent, Event, Feedback, HeldEvent, Mute, Run
from radar.enums import DigestFrequency, EmailKind, EventType, FeedbackVia, RunTrigger
from radar.links.app import create_app
from radar.llm.client import BudgetExceeded
from radar.llm.schemas import EmailSummary
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from tests import fakellm, fakemail
from tests.fakellm import FakeBackend, classification, email_summary
from tests.fakemail import FakeTransport
from tests.fakeweb import FakeWeb
from tests.test_notify import MON, competitor_with_source, event, notify, recipient

FRESH = MON - timedelta(hours=1)
OFF = {"digest_frequency": DigestFrequency.OFF}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def hot(engine: Engine, source_id: int, title: str, **kw: object) -> int:
    """An event fresh and scored high enough for an instant alert."""
    kw.setdefault("at", FRESH)
    kw.setdefault("score", 85)
    return event(engine, source_id, title, **kw)  # type: ignore[arg-type]


def emailed(engine: Engine, kind: EmailKind | None = None) -> list[int]:
    with Session(engine) as s:
        rows = s.exec(select(EmailEvent).order_by(EmailEvent.email_send_id)).all()  # type: ignore[arg-type]
        return [r.event_id for r in rows if kind is None or r.kind is kind]


def test_one_alert_with_links_never_repeated(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    eid = hot(engine, sid, "Launched Stripe Connect")
    recipient(engine, settings, **OFF)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    [msg] = transport.sent
    assert msg.subject == "[Radar] Acme: Launched Stripe Connect"
    assert "/f/" in msg.text and "/m/" in msg.text and "Mute Feature for Acme" in msg.text
    assert msg.unsubscribe_url and "/u/one-click/" in msg.unsubscribe_url
    assert emailed(engine, EmailKind.INSTANT) == [eid]

    notify(engine, settings, transport, MON + timedelta(minutes=30))
    assert len(transport.sent) == 1


def test_ineligible_events_are_not_sent(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    hot(engine, sid, "Catch-up launch", catch_up=True)
    hot(engine, sid, "Too old", at=MON - timedelta(hours=49))
    hot(engine, sid, "Below threshold", score=69)
    hot(engine, sid, "Weight zero", event_type=EventType.OTHER)
    hot(engine, sid, "A webinar next week", event_type=EventType.CAMPAIGN)
    noise = hot(engine, sid, "Flagged noise")
    with Session(engine) as s:
        repo.set_noise(s, noise)
    rid = recipient(engine, settings, **OFF)
    with Session(engine) as s:
        s.add(Mute(recipient_id=rid, keyword="webinar"))
        s.commit()
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    assert transport.sent == []


def test_instant_off_and_own_threshold(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    hot(engine, sid, "Launched Stripe Connect", score=75)
    recipient(engine, settings, "off@example.com", instant_on=False, **OFF)
    recipient(engine, settings, "high@example.com", instant_threshold=80, **OFF)
    recipient(engine, settings, "low@example.com", instant_threshold=60, **OFF)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    assert [m.to for m in transport.sent] == ["low@example.com"]


def test_batches_cap_hold_and_next_day(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    ids = [
        hot(engine, sid, f"Shipped feature {i}", at=FRESH - timedelta(minutes=i)) for i in range(7)
    ]
    rid = recipient(engine, settings, **OFF)  # cap 5
    transport = FakeTransport()
    notify(engine, settings, transport, MON)

    assert [m.subject for m in transport.sent] == [
        "[Radar] 3 updates: Acme",
        "[Radar] 2 updates: Acme",
    ]
    assert "today's limit of 5 instant alerts" in transport.sent[1].text
    assert "tomorrow's alerts" in transport.sent[1].text
    assert "limit" not in transport.sent[0].text
    oldest_first = list(reversed(ids))
    assert set(emailed(engine)[:3]) == set(oldest_first[:3])  # oldest first, 3 per email
    assert set(emailed(engine)) == set(oldest_first[:5])
    with Session(engine) as s:
        held = [h.event_id for h in s.exec(select(HeldEvent).where(HeldEvent.recipient_id == rid))]
    assert sorted(held) == sorted(oldest_first[5:])

    notify(engine, settings, transport, MON + timedelta(hours=3))  # same day: still capped
    assert len(transport.sent) == 2

    notify(engine, settings, transport, MON + timedelta(days=1))  # next day, beyond 48h is fine
    assert len(transport.sent) == 3 and transport.sent[2].subject == "[Radar] 2 updates: Acme"
    assert sorted(emailed(engine)) == sorted(ids)
    with Session(engine) as s:
        assert s.exec(select(HeldEvent)).all() == []


def test_over_the_cap_goes_to_the_digest(engine: Engine, settings: Settings) -> None:
    sid = competitor_with_source(engine)
    first = hot(engine, sid, "Launched Stripe Connect", at=FRESH - timedelta(minutes=5))
    second = hot(engine, sid, "Added SSO")
    recipient(engine, settings, daily_cap=1)  # weekly digest due now
    transport = FakeTransport()
    notify(engine, settings, transport, MON)

    instant_mail, digest = transport.sent
    assert instant_mail.subject == "[Radar] Acme: Launched Stripe Connect"
    assert "next digest" in instant_mail.text
    news, already = digest.text.split("ALREADY SENT")
    assert "Added SSO" in news and "Launched Stripe Connect" not in news
    assert "Acme: Launched Stripe Connect" in already
    assert emailed(engine, EmailKind.INSTANT) == [first]
    assert sorted(emailed(engine, EmailKind.DIGEST)) == sorted(
        [first, second]
    )  # with "already sent"
    with Session(engine) as s:
        assert s.exec(select(HeldEvent)).all() == []  # digest on: nothing held


# --- email summaries -----------------------------------------------------------------------


def run_with_llm(engine: Engine, settings: Settings, transport: FakeTransport,
                 backend: FakeBackend) -> Run:  # fmt: skip
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False,
        stages=[stage_named("notify"), stage_named("score")],
        fetcher_factory=FakeWeb().factory(), llm_factory=fakellm.factory(backend),
        mailer_factory=fakemail.factory(transport, now=lambda: MON), now=lambda: MON,
    )  # fmt: skip
    assert run_id is not None
    with Session(engine) as s:
        run = s.get(Run, run_id)
        assert run is not None
        return run


def test_email_summary_used_and_cached(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", models={"small": "small-model"})  # type: ignore[arg-type]
    sid = competitor_with_source(engine)
    eid = hot(engine, sid, "Launched Stripe Connect")
    recipient(engine, settings, **OFF)
    recipient(engine, settings, "b@example.com", **OFF)
    backend = FakeBackend(lambda _: classification())
    transport = FakeTransport()
    run_with_llm(engine, settings, transport, backend)

    assert len(transport.sent) == 2
    for msg in transport.sent:
        assert email_summary().summary in msg.text
        assert email_summary().why_it_matters in msg.text
    summaries = [c for c in backend.other_calls if c["schema"] == "EmailSummary"]
    assert len(summaries) == 1  # stored on the event, reused for the second recipient
    with Session(engine) as s:
        ev = s.get(Event, eid)
        assert ev is not None and ev.email_summary_json


def test_email_summary_falls_back_when_budget_is_spent(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", models={"small": "small-model"})  # type: ignore[arg-type]
    sid = competitor_with_source(engine)
    hot(engine, sid, "Launched Stripe Connect", reason="Overlaps with your payouts feature.")
    recipient(engine, settings, **OFF)
    backend = FakeBackend(lambda _: classification())
    backend.answers[EmailSummary] = lambda _: BudgetExceeded("monthly budget reached")
    transport = FakeTransport()
    run_with_llm(engine, settings, transport, backend)
    [msg] = transport.sent
    assert "Launched Stripe Connect summary." in msg.text
    assert "Overlaps with your payouts feature." in msg.text


# --- feedback and mute links ---------------------------------------------------------------


def links_of(text: str) -> dict[str, str]:
    found = {}
    for label, path in (("useful", "Useful"), ("not_useful", "Not useful")):
        m = re.search(rf"^{path}: \S+(/f/\S+)$", text, re.M)
        assert m, text
        found[label] = m.group(1)
    m = re.search(r"^Mute .+?: \S+(/m/\S+)$", text, re.M)
    assert m
    found["mute"] = m.group(1)
    return found


def csrf_of(html: str) -> str:
    return html.split('name="csrf" value="')[1].split('"')[0]


def test_feedback_and_mute_links(engine: Engine, settings: Settings) -> None:
    from fastapi.testclient import TestClient

    sid = competitor_with_source(engine)
    eid = hot(engine, sid, "Launched Stripe Connect")
    rid = recipient(engine, settings, **OFF)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    links = links_of(transport.sent[0].text)
    app = create_app(settings, engine, link_secret=fakemail.SECRET,
                     mailer_factory=fakemail.factory(FakeTransport()))  # fmt: skip
    c = TestClient(app)

    page = c.get(links["not_useful"])
    assert page.status_code == 200 and "Launched Stripe Connect" in page.text
    with Session(engine) as s:
        assert s.exec(select(Feedback)).all() == []  # opening changes nothing
    assert c.post(links["not_useful"], data={"csrf": "wrong"}).status_code == 400
    done = c.post(links["not_useful"], data={"csrf": csrf_of(page.text)})
    assert "fewer updates like this" in done.text
    page = c.get(links["useful"])
    c.post(links["useful"], data={"csrf": csrf_of(page.text)})  # changed my mind
    with Session(engine) as s:
        [fb] = s.exec(select(Feedback)).all()
    assert (fb.event_id, fb.recipient_id, fb.value, fb.via) == (eid, rid, 1, FeedbackVia.EMAIL)

    page = c.get(links["mute"])
    assert "Mute Feature updates from Acme?" in page.text
    muted = c.post(links["mute"], data={"csrf": csrf_of(page.text), "do": "mute"})
    assert "Muted" in muted.text and 'value="undo"' in muted.text
    with Session(engine) as s:
        [m] = s.exec(select(Mute)).all()
    assert (m.recipient_id, m.event_type, m.keyword) == (rid, EventType.FEATURE, None)
    undone = c.post(links["mute"], data={"csrf": csrf_of(muted.text), "do": "undo"})
    assert "Mute undone" in undone.text
    with Session(engine) as s:
        assert s.exec(select(Mute)).all() == []


def test_links_refused_for_a_new_recipient_with_a_reused_id(
    engine: Engine, settings: Settings
) -> None:
    from fastapi.testclient import TestClient

    sid = competitor_with_source(engine)
    hot(engine, sid, "Launched Stripe Connect")
    rid = recipient(engine, settings, **OFF)
    transport = FakeTransport()
    notify(engine, settings, transport, MON)
    links = links_of(transport.sent[0].text)
    with Session(engine) as s:
        repo.remove_recipient(s, rid)
    other = recipient(engine, settings, "new@example.com", **OFF)
    assert other == rid  # SQLite reused the id
    app = create_app(settings, engine, link_secret=fakemail.SECRET,
                     mailer_factory=fakemail.factory(FakeTransport()))  # fmt: skip
    c = TestClient(app)
    assert c.get(links["useful"]).status_code == 400
    assert c.get(links["mute"]).status_code == 400
