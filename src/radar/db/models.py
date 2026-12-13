"""SQLModel tables. See ARCHITECTURE.md, "Data model".

Conventions:
- Timestamps are aware UTC datetimes stored as ISO strings (`UTCDateTime`).
- Enums are stored as their string values.
- JSON columns are TEXT holding canonical JSON (sorted keys), named `*_json`.
- Every change to these classes needs an Alembic migration (`alembic revision --autogenerate`);
  `tests/test_db.py` fails if models and migrations drift apart.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    UniqueConstraint,
    text,
)
from sqlalchemy import Enum as SAEnum
from sqlmodel import Field, SQLModel

from radar.db.types import UTCDateTime, utcnow
from radar.enums import (
    ChangeOutcome,
    CompetitorStatus,
    DigestFrequency,
    EmailKind,
    EmailStatus,
    EventType,
    EvidenceSide,
    FeedbackVia,
    FetchMethod,
    ItemStatus,
    Priority,
    RecipientStatus,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
    Weekday,
)


def _ts(*, nullable: bool = False, index: bool = False) -> datetime:
    """A UTC timestamp field defaulting to now."""
    return Field(  # type: ignore[no-any-return]
        default_factory=utcnow, sa_type=UTCDateTime, nullable=nullable, index=index
    )


def _ts_opt(*, index: bool = False) -> datetime | None:
    """An optional UTC timestamp field."""
    return Field(default=None, sa_type=UTCDateTime, nullable=True, index=index)  # type: ignore[no-any-return]


def _fk(target: str, *, nullable: bool = False, index: bool = True) -> int:
    """An integer foreign key that cascades deletes from its parent."""
    return Field(  # type: ignore[no-any-return]
        default=None,
        sa_column=Column(
            Integer, ForeignKey(target, ondelete="CASCADE"), nullable=nullable, index=index
        ),
    )


def _fk_opt(target: str, *, index: bool = True) -> int | None:
    """A nullable foreign key that is cleared when its parent is deleted."""
    return Field(  # type: ignore[no-any-return]
        default=None,
        sa_column=Column(
            Integer, ForeignKey(target, ondelete="SET NULL"), nullable=True, index=index
        ),
    )


def _enum(enum_cls: type[StrEnum], default: Any = None, *, nullable: bool = False) -> Any:
    """An enum column stored as the member's value ("feature"), not its name ("FEATURE")."""
    return Field(
        default=default,
        sa_column=Column(
            SAEnum(
                enum_cls,
                values_callable=lambda e: [m.value for m in e],
                native_enum=False,
                create_constraint=False,
                validate_strings=True,
                length=32,
            ),
            nullable=nullable,
        ),
    )


# --- Competitors and sources -------------------------------------------------------------


class Competitor(SQLModel, table=True):
    __tablename__ = "competitor"

    id: int | None = Field(default=None, primary_key=True)
    name: str
    domain: str = Field(unique=True)
    priority: Priority = _enum(Priority, Priority.NORMAL)
    notes: str = ""
    status: CompetitorStatus = _enum(CompetitorStatus, CompetitorStatus.ACTIVE)
    created_at: datetime = _ts()


class Source(SQLModel, table=True):
    __tablename__ = "source"
    __table_args__ = (
        UniqueConstraint("competitor_id", "url"),
        Index("ix_source_status_next_fetch_at", "status", "next_fetch_at"),
    )

    id: int | None = Field(default=None, primary_key=True)
    competitor_id: int = _fk("competitor.id")
    kind: SourceKind = _enum(SourceKind)
    label: SourceLabel = _enum(SourceLabel, SourceLabel.OTHER)
    url: str
    method: FetchMethod = _enum(FetchMethod)
    status: SourceStatus = _enum(SourceStatus, SourceStatus.PROPOSED)
    reason: str = ""
    etag: str | None = None
    last_modified: str | None = None
    last_fetched_at: datetime | None = _ts_opt()
    next_fetch_at: datetime | None = _ts_opt()
    baseline_at: datetime | None = _ts_opt()
    last_change_at: datetime | None = _ts_opt()
    fail_count: int = 0
    last_error: str | None = None
    created_at: datetime = _ts()


# --- Fetched data ------------------------------------------------------------------------


class Snapshot(SQLModel, table=True):
    __tablename__ = "snapshot"
    __table_args__ = (Index("ix_snapshot_source_fetched", "source_id", "fetched_at"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = _fk("source.id", index=False)
    fetched_at: datetime = _ts()
    content_hash: str
    text_path: str
    pricing_json: str | None = None


class FeedItem(SQLModel, table=True):
    __tablename__ = "feed_item"
    __table_args__ = (UniqueConstraint("source_id", "guid"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = _fk("source.id", index=False)
    guid: str
    url: str
    title: str = ""
    publisher: str | None = None
    published_at: datetime | None = _ts_opt()
    text_path: str | None = None
    # Found on the source's first fetch. Older items stay baseline (never events); items
    # published within baseline.catch_up_days are catch-up (digest only, never instant).
    is_baseline: bool = False
    is_catch_up: bool = False
    first_seen_at: datetime = _ts()


class JobRole(SQLModel, table=True):
    __tablename__ = "job_role"
    __table_args__ = (UniqueConstraint("source_id", "external_id"),)

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = _fk("source.id", index=False)
    external_id: str
    title: str
    location: str | None = None
    team: str | None = None
    job_url: str | None = None
    first_seen_at: datetime = _ts()
    closed_at: datetime | None = _ts_opt()
    is_baseline: bool = False
    # Set by detect: the change that reported this role as new, and as closed.
    change_id: int | None = _fk_opt("change.id")
    closed_change_id: int | None = _fk_opt("change.id")


class Change(SQLModel, table=True):
    __tablename__ = "change"
    __table_args__ = (
        # At most one change per snapshot and per feed item: re-running detect after a
        # crash can never create a duplicate. Partial, because each column is often NULL.
        Index(
            "uq_change_after_snapshot",
            "after_snapshot_id",
            unique=True,
            sqlite_where=text("after_snapshot_id IS NOT NULL"),
        ),
        Index(
            "uq_change_feed_item",
            "feed_item_id",
            unique=True,
            sqlite_where=text("feed_item_id IS NOT NULL"),
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    source_id: int = _fk("source.id")
    before_snapshot_id: int | None = _fk_opt("snapshot.id", index=False)
    after_snapshot_id: int | None = _fk_opt("snapshot.id", index=False)
    feed_item_id: int | None = _fk_opt("feed_item.id", index=False)
    added_text: str = ""
    removed_text: str = ""
    size: int = 0
    catch_up: bool = False
    outcome: ChangeOutcome = _enum(ChangeOutcome, ChangeOutcome.PENDING)
    detected_at: datetime = _ts(index=True)


# --- Events ------------------------------------------------------------------------------


class CandidateEvent(SQLModel, table=True):
    __tablename__ = "candidate_event"

    id: int | None = Field(default=None, primary_key=True)
    change_id: int = Field(
        default=None,
        sa_column=Column(
            Integer, ForeignKey("change.id", ondelete="CASCADE"), nullable=False, unique=True
        ),
    )
    event_type: EventType = _enum(EventType)
    title: str
    summary: str
    entities_json: str = "{}"
    evidence_quote: str
    evidence_side: EvidenceSide = _enum(EvidenceSide, EvidenceSide.ADDED)
    effective_date: date | None = None
    prompt_version: str
    created_at: datetime = _ts()
    # Set by the cluster stage: the event this candidate became or merged into.
    event_id: int | None = _fk_opt("event.id")


class Event(SQLModel, table=True):
    __tablename__ = "event"
    __table_args__ = (Index("ix_event_competitor_first_seen", "competitor_id", "first_seen_at"),)

    id: int | None = Field(default=None, primary_key=True)
    competitor_id: int = _fk("competitor.id", index=False)
    event_type: EventType = _enum(EventType)
    title: str
    summary: str
    entities_json: str = "{}"
    embedding: bytes | None = None
    credibility: float = 0.0
    first_seen_at: datetime = _ts()
    updated_at: datetime = _ts()
    score: int | None = Field(default=None, index=True)
    reason: str | None = None
    score_parts_json: str | None = None
    scored_at: datetime | None = _ts_opt()  # rescored when updated_at passes this
    profile_version_id: int | None = _fk_opt("profile_version.id", index=False)
    email_summary_json: str | None = None
    catch_up: bool = False
    noise_flag: bool = False


class EventSource(SQLModel, table=True):
    __tablename__ = "event_source"
    __table_args__ = (UniqueConstraint("event_id", "url"),)

    id: int | None = Field(default=None, primary_key=True)
    event_id: int = _fk("event.id", index=False)
    change_id: int | None = _fk_opt("change.id")
    url: str
    source_kind: SourceKind = _enum(SourceKind)
    credibility: float
    evidence_quote: str
    added_at: datetime = _ts()


class ProfileVersion(SQLModel, table=True):
    __tablename__ = "profile_version"
    __table_args__ = (UniqueConstraint("sha256", "weights_json"),)

    id: int | None = Field(default=None, primary_key=True)
    sha256: str
    path: str
    saved_at: datetime = _ts()
    weights_json: str


# --- Recipients and feedback -------------------------------------------------------------


class Recipient(SQLModel, table=True):
    __tablename__ = "recipient"
    __table_args__ = (
        # At most one owner. Partial unique index: only rows with is_owner = 1 are indexed.
        Index("uq_recipient_owner", "is_owner", unique=True, sqlite_where=text("is_owner = 1")),
        CheckConstraint("instant_threshold BETWEEN 0 AND 100", name="ck_recipient_threshold"),
        CheckConstraint("digest_floor BETWEEN 0 AND 100", name="ck_recipient_floor"),
        CheckConstraint("daily_cap >= 0", name="ck_recipient_cap"),
    )

    id: int | None = Field(default=None, primary_key=True)
    email: str = Field(unique=True)
    status: RecipientStatus = _enum(RecipientStatus, RecipientStatus.PENDING)
    is_owner: bool = False
    timezone: str = "UTC"
    digest_frequency: DigestFrequency = _enum(DigestFrequency, DigestFrequency.WEEKLY)
    digest_day: Weekday = _enum(Weekday, Weekday.MON)
    digest_time: str = "08:00"
    digest_floor: int = 30
    send_empty: bool = False
    instant_on: bool = True
    instant_threshold: int = 70
    daily_cap: int = 5
    first_digest_pending: bool = False
    created_at: datetime = _ts()
    confirmed_at: datetime | None = _ts_opt()


class Mute(SQLModel, table=True):
    __tablename__ = "mute"
    __table_args__ = (
        CheckConstraint(
            "competitor_id IS NOT NULL OR event_type IS NOT NULL OR keyword IS NOT NULL",
            name="ck_mute_not_empty",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    recipient_id: int = _fk("recipient.id")
    competitor_id: int | None = Field(
        default=None,
        sa_column=Column(Integer, ForeignKey("competitor.id", ondelete="CASCADE"), nullable=True),
    )
    event_type: EventType | None = _enum(EventType, nullable=True)
    keyword: str | None = None
    created_at: datetime = _ts()


class Feedback(SQLModel, table=True):
    __tablename__ = "feedback"
    __table_args__ = (
        UniqueConstraint("recipient_id", "event_id"),
        CheckConstraint("value IN (-1, 1)", name="ck_feedback_value"),
    )

    id: int | None = Field(default=None, primary_key=True)
    recipient_id: int | None = _fk_opt("recipient.id", index=False)
    event_id: int = _fk("event.id")
    value: int
    via: FeedbackVia = _enum(FeedbackVia)
    created_at: datetime = _ts()


class HeldEvent(SQLModel, table=True):
    """An instant alert held back by the daily cap for a recipient whose digest is off.
    Held events go first in the next local day's instant alerts."""

    __tablename__ = "held_event"

    recipient_id: int = Field(
        sa_column=Column(Integer, ForeignKey("recipient.id", ondelete="CASCADE"), primary_key=True)
    )
    event_id: int = Field(
        sa_column=Column(Integer, ForeignKey("event.id", ondelete="CASCADE"), primary_key=True)
    )
    held_at: datetime = _ts()


# --- Email log ---------------------------------------------------------------------------


class EmailSend(SQLModel, table=True):
    __tablename__ = "email_send"
    __table_args__ = (
        Index("ix_email_send_recipient_sent", "recipient_id", "sent_at"),
        # One scheduled digest per recipient per slot (e.g. "weekly:2026-12-14").
        UniqueConstraint("recipient_id", "slot"),
    )

    id: int | None = Field(default=None, primary_key=True)
    recipient_id: int = _fk("recipient.id", index=False)
    kind: EmailKind = _enum(EmailKind)
    subject: str
    slot: str | None = None
    is_first_digest: bool = False
    provider_message_id: str | None = None
    status: EmailStatus = _enum(EmailStatus, EmailStatus.SENT)
    sent_at: datetime = _ts()


class EmailEvent(SQLModel, table=True):
    """Which events went out in which email. The never-email-twice check reads this."""

    __tablename__ = "email_event"
    __table_args__ = (
        Index("ix_email_event_recipient_event_kind", "recipient_id", "event_id", "kind"),
    )

    email_send_id: int = Field(
        sa_column=Column(Integer, ForeignKey("email_send.id", ondelete="CASCADE"), primary_key=True)
    )
    event_id: int = Field(
        sa_column=Column(Integer, ForeignKey("event.id", ondelete="CASCADE"), primary_key=True)
    )
    recipient_id: int = _fk("recipient.id", index=False)
    kind: EmailKind = _enum(EmailKind)


# --- Runs, progress and cost -------------------------------------------------------------


class Run(SQLModel, table=True):
    __tablename__ = "run"

    id: int | None = Field(default=None, primary_key=True)
    trigger: RunTrigger = _enum(RunTrigger)
    params_json: str = "{}"
    status: RunStatus = _enum(RunStatus, RunStatus.RUNNING)
    cancel_requested: bool = False
    started_at: datetime = _ts(index=True)
    finished_at: datetime | None = _ts_opt()
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str | None = None


class RunStage(SQLModel, table=True):
    __tablename__ = "run_stage"
    __table_args__ = (UniqueConstraint("run_id", "stage"),)

    id: int | None = Field(default=None, primary_key=True)
    run_id: int = _fk("run.id", index=False)
    stage: str
    status: RunStatus = _enum(RunStatus, RunStatus.RUNNING)
    total: int = 0
    done: int = 0
    failed: int = 0
    note: str | None = None
    counts_json: str = "{}"  # summed StageResult.counts, e.g. {"changes": 3}
    started_at: datetime = _ts()
    finished_at: datetime | None = _ts_opt()


class StageItem(SQLModel, table=True):
    """Resume point: an item is done for a stage version once, across runs."""

    __tablename__ = "stage_item"
    __table_args__ = (UniqueConstraint("stage", "stage_version", "item_key"),)

    id: int | None = Field(default=None, primary_key=True)
    run_id: int | None = _fk_opt("run.id")
    stage: str
    stage_version: str
    item_key: str
    status: ItemStatus = _enum(ItemStatus)
    attempts: int = 1
    error: str | None = None
    updated_at: datetime = _ts()


class RunLock(SQLModel, table=True):
    """Single row (id = 1) claimed by whichever process is running the pipeline."""

    __tablename__ = "run_lock"
    __table_args__ = (CheckConstraint("id = 1", name="ck_run_lock_single_row"),)

    id: int = Field(default=1, primary_key=True)
    run_id: int | None = _fk_opt("run.id", index=False)
    holder: str | None = None
    heartbeat_at: datetime | None = _ts_opt()


class LLMCall(SQLModel, table=True):
    __tablename__ = "llm_call"

    id: int | None = Field(default=None, primary_key=True)
    run_id: int | None = _fk_opt("run.id")
    stage: str
    model: str
    prompt_version: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    created_at: datetime = _ts(index=True)
