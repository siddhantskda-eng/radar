"""Recipients: double opt-in, owner rules, confirmation emails, test digests; link pages."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db import repo
from radar.db.models import EmailEvent, EmailSend, Recipient
from radar.enums import DigestFrequency, EmailKind, RecipientStatus
from radar.links.app import create_app
from radar.mail import tokens
from radar.settings import Settings
from tests import fakemail
from tests.fakemail import SECRET, FakeTransport

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        digest={"frequency": "daily", "time": "07:30"},  # type: ignore[arg-type]
        schedule={"timezone": "Asia/Kolkata"},  # type: ignore[arg-type]
    )


def get(engine: Engine, recipient_id: int) -> Recipient:
    with Session(engine) as s:
        return repo.get_recipient(s, recipient_id)


def add(engine: Engine, settings: Settings, email: str) -> int:
    with Session(engine) as s:
        r = repo.add_recipient(s, email, settings)
        assert r.id is not None
        return r.id


def confirm(engine: Engine, recipient_id: int, at: datetime = NOW) -> None:
    with Session(engine) as s:
        repo.confirm_recipient(s, recipient_id, at)


# --- repo rules ----------------------------------------------------------------------------


def test_new_recipient_is_pending_with_config_defaults(engine: Engine, settings: Settings) -> None:
    r = get(engine, add(engine, settings, " Ana@Example.COM "))
    assert r.email == "Ana@example.com"
    assert r.status is RecipientStatus.PENDING and not r.is_owner
    assert r.digest_frequency is DigestFrequency.DAILY and r.digest_time == "07:30"
    assert r.timezone == "Asia/Kolkata"


@pytest.mark.parametrize("bad", ["", "ana", "ana@", "ana@example", "a b@example.com"])
def test_invalid_address(engine: Engine, settings: Settings, bad: str) -> None:
    with pytest.raises(repo.RepoError):
        add(engine, settings, bad)


def test_first_confirmed_is_owner(engine: Engine, settings: Settings) -> None:
    a, b = add(engine, settings, "a@example.com"), add(engine, settings, "b@example.com")
    confirm(engine, b)
    confirm(engine, a, NOW + timedelta(hours=1))
    assert get(engine, b).is_owner and not get(engine, a).is_owner
    assert get(engine, a).first_digest_pending and get(engine, a).confirmed_at is not None
    with pytest.raises(repo.RepoError, match="already receives"):
        add(engine, settings, "A@example.com")


def test_owner_moves_on_unsubscribe_and_remove(engine: Engine, settings: Settings) -> None:
    ids = [add(engine, settings, f"{n}@example.com") for n in "abc"]
    for i, rid in enumerate(ids):
        confirm(engine, rid, NOW + timedelta(minutes=i))
    with Session(engine) as s:
        repo.unsubscribe_recipient(s, ids[0])
    assert get(engine, ids[1]).is_owner
    with Session(engine) as s:
        repo.remove_recipient(s, ids[1])
    assert get(engine, ids[2]).is_owner


def test_set_owner(engine: Engine, settings: Settings) -> None:
    a, b = add(engine, settings, "a@example.com"), add(engine, settings, "b@example.com")
    confirm(engine, a)
    with Session(engine) as s, pytest.raises(repo.RepoError, match="confirmed"):
        repo.set_owner(s, b)
    confirm(engine, b)
    with Session(engine) as s:
        repo.set_owner(s, b)
    assert get(engine, b).is_owner and not get(engine, a).is_owner


def test_readd_after_unsubscribe_is_pending_again(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    confirm(engine, rid)
    with Session(engine) as s:
        repo.unsubscribe_recipient(s, rid)
    assert add(engine, settings, "a@example.com") == rid
    assert get(engine, rid).status is RecipientStatus.PENDING


def test_update_recipient_validates(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    with Session(engine) as s:
        for bad in ({"timezone": "Mars/Base"}, {"digest_time": "25:00"},
                    {"digest_floor": 101}, {"is_owner": True}):  # fmt: skip
            with pytest.raises(repo.RepoError):
                repo.update_recipient(s, rid, **bad)
        repo.update_recipient(s, rid, digest_frequency=DigestFrequency.OFF, digest_time="18:15")
    assert get(engine, rid).digest_time == "18:15"


# --- pipeline: confirmation and test emails -------------------------------------------------


def test_add_recipient_sends_confirmation(engine: Engine, settings: Settings) -> None:
    transport = FakeTransport()
    added = pipeline.add_recipient(
        engine, settings, "a@example.com", mailer_factory=fakemail.factory(transport)
    )
    assert added.confirmation_sent
    [msg] = transport.sent
    assert msg.subject == "Confirm your Radar alerts"
    assert "http://localhost:8600/c/" in msg.text and "/c/" in msg.html
    assert "If you didn't expect this" in msg.text
    with Session(engine) as s:
        [send] = s.exec(select(EmailSend)).all()
    assert send.kind is EmailKind.CONFIRM


def test_add_recipient_without_email_setup(engine: Engine, settings: Settings) -> None:
    added = pipeline.add_recipient(engine, settings, "a@example.com")
    assert not added.confirmation_sent
    assert added.problem and "smtp.host" in added.problem
    assert get(engine, added.recipient_id).status is RecipientStatus.PENDING


def test_test_digest_uses_examples_and_needs_confirmation(
    engine: Engine, settings: Settings
) -> None:
    transport = FakeTransport()
    make = fakemail.factory(transport)
    rid = add(engine, settings, "a@example.com")
    with pytest.raises(repo.RepoError, match="not confirmed"):
        pipeline.send_test_digest(engine, settings, rid, mailer_factory=make)
    confirm(engine, rid)
    subject = pipeline.send_test_digest(engine, settings, rid, mailer_factory=make)
    assert subject.startswith("[Radar test] Daily digest")
    [msg] = transport.sent
    assert "(example)" in msg.text and "This is a test digest" in msg.text
    assert msg.unsubscribe_url and "/u/one-click/" in msg.unsubscribe_url
    assert get(engine, rid).first_digest_pending  # a test changes nothing


def test_test_instant_uses_top_events_or_an_example(engine: Engine, settings: Settings) -> None:
    from tests.test_notify import competitor_with_source, event

    transport = FakeTransport()
    make = fakemail.factory(transport)
    rid = add(engine, settings, "a@example.com")
    confirm(engine, rid)
    subject = pipeline.send_test_instant(engine, settings, rid, mailer_factory=make)
    assert subject.startswith("[Radar test]") and "(example)" in transport.sent[0].text

    sid = competitor_with_source(engine)
    now = datetime.now(UTC)
    for i, score in enumerate((40, 90, 75, 60)):
        event(engine, sid, f"Launch {i}", at=now - timedelta(days=1), score=score)
    subject = pipeline.send_test_instant(engine, settings, rid, mailer_factory=make)
    assert subject == "[Radar test] 3 updates: Acme"
    text = transport.sent[1].text
    assert text.index("Launch 1") < text.index("Launch 2") < text.index("Launch 3")
    assert "Launch 0" not in text and "/f/" in text
    with Session(engine) as s:
        assert s.exec(select(EmailEvent)).all() == []  # nothing recorded as sent


# --- link pages ----------------------------------------------------------------------------


def client(
    engine: Engine, settings: Settings, transport: FakeTransport | None = None
) -> TestClient:
    app = create_app(
        settings,
        engine,
        link_secret=SECRET,
        mailer_factory=fakemail.factory(transport or FakeTransport()),
    )
    return TestClient(app)


def token(rid: int, action: tokens.Action, email: str, ttl: timedelta | None = None) -> str:
    return tokens.make(SECRET, recipient_id=rid, action=action, target=email, ttl=ttl,
                       now=datetime.now(UTC))  # fmt: skip


def csrf_of(html: str) -> str:
    return html.split('name="csrf" value="')[1].split('"')[0]


def test_confirm_needs_the_button(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    c = client(engine, settings)
    url = f"/c/{token(rid, tokens.Action.CONFIRM, 'a@example.com', timedelta(days=7))}"
    page = c.get(url)
    assert page.status_code == 200 and "Confirm Radar alerts for a@example.com?" in page.text
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert get(engine, rid).status is RecipientStatus.PENDING  # opening changes nothing
    assert c.post(url, data={"csrf": "wrong"}).status_code == 400
    done = c.post(url, data={"csrf": csrf_of(page.text)})
    assert done.status_code == 200 and "Confirmed" in done.text
    r = get(engine, rid)
    assert r.status is RecipientStatus.ACTIVE and r.is_owner and r.first_digest_pending


def test_bad_or_expired_links(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    c = client(engine, settings)
    expired = token(rid, tokens.Action.CONFIRM, "a@example.com", timedelta(seconds=-1))
    other_address = token(rid, tokens.Action.CONFIRM, "b@example.com", timedelta(days=1))
    for url in (f"/c/{expired}", f"/c/{other_address}", "/c/garbage", "/u/garbage"):
        page = c.get(url)
        assert page.status_code == 400 and "This link has expired" in page.text


def test_unsubscribe_and_resubscribe(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    confirm(engine, rid)
    transport = FakeTransport()
    c = client(engine, settings, transport)
    url = f"/u/{token(rid, tokens.Action.UNSUBSCRIBE, 'a@example.com')}"
    page = c.get(url)
    assert "Stop all Radar emails to a@example.com?" in page.text
    assert get(engine, rid).status is RecipientStatus.ACTIVE
    done = c.post(url, data={"csrf": csrf_of(page.text), "do": "unsubscribe"})
    assert "You&#39;re unsubscribed" in done.text
    r = get(engine, rid)
    assert r.status is RecipientStatus.UNSUBSCRIBED and not r.is_owner
    again = c.post(url, data={"csrf": csrf_of(done.text), "do": "resubscribe"})
    assert "Check your inbox" in again.text
    assert get(engine, rid).status is RecipientStatus.PENDING
    [msg] = transport.sent
    confirm_path = urlsplit(msg.text.split("Confirm: ")[1].split()[0]).path
    assert confirm_path.startswith("/c/") and c.get(confirm_path).status_code == 200


def test_one_click_unsubscribe(engine: Engine, settings: Settings) -> None:
    rid = add(engine, settings, "a@example.com")
    confirm(engine, rid)
    c = client(engine, settings)
    t = token(rid, tokens.Action.UNSUBSCRIBE, "a@example.com")
    r = c.post(f"/u/one-click/{t}", content="List-Unsubscribe=One-Click",
               headers={"Content-Type": "application/x-www-form-urlencoded"})  # fmt: skip
    assert r.status_code == 200
    assert get(engine, rid).status is RecipientStatus.UNSUBSCRIBED
    assert c.get(f"/u/one-click/{t}").status_code == 405  # GET never acts
