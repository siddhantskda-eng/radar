from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError, StatementError
from sqlmodel import Session, SQLModel, select

from radar.db.models import (
    Competitor,
    EmailEvent,
    EmailKind,
    EmailSend,
    Event,
    Feedback,
    Mute,
    Recipient,
    RunLock,
    Source,
)
from radar.db.session import current_revision, head_revision, migrate
from radar.enums import EventType, FeedbackVia, FetchMethod, SourceKind, SourceStatus


def add_competitor(session: Session, domain: str = "acme.io") -> Competitor:
    c = Competitor(name="Acme", domain=domain)
    session.add(c)
    session.commit()
    session.refresh(c)
    return c


def test_migrations_match_models(engine: Engine) -> None:
    """Fails when models.py changed without a new Alembic migration."""
    with engine.connect() as conn:
        ctx = MigrationContext.configure(conn, opts={"compare_type": True})
        diff = compare_metadata(ctx, SQLModel.metadata)
    assert diff == []


def test_migrate_is_idempotent_and_at_head(engine: Engine) -> None:
    migrate(engine)
    assert current_revision(engine) == head_revision()


def test_all_tables_created(engine: Engine) -> None:
    tables = set(inspect(engine).get_table_names())
    expected = {
        "competitor", "source", "snapshot", "feed_item", "job_role", "change",
        "candidate_event", "event", "event_source", "profile_version", "recipient", "mute",
        "feedback", "email_send", "email_event", "run", "run_stage", "stage_item",
        "run_lock", "llm_call",
    }  # fmt: skip
    assert expected <= tables


def test_pragmas(engine: Engine) -> None:
    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        assert conn.execute(text("PRAGMA busy_timeout")).scalar() == 5000


def test_enums_stored_as_values(engine: Engine) -> None:
    with Session(engine) as s:
        c = add_competitor(s)
        s.add(Source(competitor_id=c.id, kind=SourceKind.FEED, url="https://acme.io/feed",
                     method=FetchMethod.RSS))  # fmt: skip
        s.commit()
    with engine.connect() as conn:
        row = conn.execute(text("SELECT kind, method, status FROM source")).one()
    assert tuple(row) == ("feed", "rss", "proposed")


def test_timestamps_round_trip_as_utc(engine: Engine) -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    with Session(engine) as s:
        c = add_competitor(s)
        c.created_at = datetime(2026, 12, 13, 14, 0, tzinfo=ist)
        s.add(c)
        s.commit()
    with engine.connect() as conn:
        raw = conn.execute(text("SELECT created_at FROM competitor")).scalar()
    assert raw == "2026-12-13T08:30:00.000000Z"
    with Session(engine) as s:
        loaded = s.exec(select(Competitor)).one()
    assert loaded.created_at == datetime(2026, 12, 13, 8, 30, tzinfo=UTC)
    assert loaded.created_at.tzinfo is UTC


def test_naive_datetime_rejected(engine: Engine) -> None:
    with Session(engine) as s:
        s.add(Competitor(name="X", domain="x.io", created_at=datetime(2026, 1, 1)))
        with pytest.raises(StatementError):
            s.commit()


def test_unique_competitor_domain(engine: Engine) -> None:
    with Session(engine) as s:
        add_competitor(s)
        s.add(Competitor(name="Acme again", domain="acme.io"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_unique_source_per_competitor(engine: Engine) -> None:
    with Session(engine) as s:
        c = add_competitor(s)
        for _ in range(2):
            s.add(Source(competitor_id=c.id, kind=SourceKind.PAGE, url="https://acme.io/pricing",
                         method=FetchMethod.PAGE, status=SourceStatus.APPROVED))  # fmt: skip
        with pytest.raises(IntegrityError):
            s.commit()


def test_only_one_owner(engine: Engine) -> None:
    with Session(engine) as s:
        s.add(Recipient(email="a@x.io", is_owner=True))
        s.add(Recipient(email="b@x.io", is_owner=False))
        s.add(Recipient(email="c@x.io", is_owner=False))
        s.commit()
        s.add(Recipient(email="d@x.io", is_owner=True))
        with pytest.raises(IntegrityError):
            s.commit()


def test_mute_needs_a_target(engine: Engine) -> None:
    with Session(engine) as s:
        r = Recipient(email="a@x.io")
        s.add(r)
        s.commit()
        s.add(Mute(recipient_id=r.id))
        with pytest.raises(IntegrityError):
            s.commit()


def test_feedback_value_and_uniqueness(engine: Engine) -> None:
    with Session(engine) as s:
        c = add_competitor(s)
        r = Recipient(email="a@x.io")
        e = Event(competitor_id=c.id, event_type=EventType.FEATURE, title="t", summary="s")
        s.add_all([r, e])
        s.commit()
        s.add(Feedback(recipient_id=r.id, event_id=e.id, value=2, via=FeedbackVia.UI))
        with pytest.raises(IntegrityError):
            s.commit()
        s.rollback()
        s.add(Feedback(recipient_id=r.id, event_id=e.id, value=1, via=FeedbackVia.UI))
        s.commit()
        s.add(Feedback(recipient_id=r.id, event_id=e.id, value=-1, via=FeedbackVia.EMAIL))
        with pytest.raises(IntegrityError):
            s.commit()


def test_event_cannot_be_logged_twice_in_one_email(engine: Engine) -> None:
    with Session(engine) as s:
        c = add_competitor(s)
        r = Recipient(email="a@x.io")
        e = Event(competitor_id=c.id, event_type=EventType.PRICING, title="t", summary="s")
        s.add_all([r, e])
        s.commit()
        send = EmailSend(recipient_id=r.id, kind=EmailKind.INSTANT, subject="[Radar] Acme: t")
        s.add(send)
        s.commit()
        s.add(EmailEvent(email_send_id=send.id, event_id=e.id, recipient_id=r.id,
                         kind=EmailKind.INSTANT))  # fmt: skip
        s.commit()
        s.add(EmailEvent(email_send_id=send.id, event_id=e.id, recipient_id=r.id,
                         kind=EmailKind.INSTANT))  # fmt: skip
        with pytest.raises(IntegrityError):
            s.commit()


def test_one_digest_per_recipient_slot(engine: Engine) -> None:
    with Session(engine) as s:
        r = Recipient(email="a@x.io")
        s.add(r)
        s.commit()
        for _ in range(2):
            s.add(EmailSend(recipient_id=r.id, kind=EmailKind.DIGEST, subject="d",
                            slot="weekly:2026-12-14"))  # fmt: skip
        with pytest.raises(IntegrityError):
            s.commit()


def test_run_lock_is_a_single_row(engine: Engine) -> None:
    with Session(engine) as s:
        s.add(RunLock(id=1))
        s.commit()
        s.add(RunLock(id=2))
        with pytest.raises(IntegrityError):
            s.commit()


def test_deleting_competitor_cascades(engine: Engine) -> None:
    with Session(engine) as s:
        c = add_competitor(s)
        s.add(Source(competitor_id=c.id, kind=SourceKind.NEWS, url="https://news.google.com/rss",
                     method=FetchMethod.RSS))  # fmt: skip
        s.add(Event(competitor_id=c.id, event_type=EventType.FUNDING, title="t", summary="s"))
        s.commit()
        s.delete(c)
        s.commit()
        assert s.exec(select(Source)).all() == []
        assert s.exec(select(Event)).all() == []


def test_db_file_location(engine: Engine, tmp_path: Path) -> None:
    assert (tmp_path / "data" / "radar.db").exists()
