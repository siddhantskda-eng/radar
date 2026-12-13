"""Enumerations shared by settings, the data model and the pipeline.

Values are stored as their lowercase string form in SQLite.
"""

from enum import StrEnum


class EventType(StrEnum):
    FEATURE = "feature"
    CAMPAIGN = "campaign"
    PARTNERSHIP = "partnership"
    PRICING = "pricing"
    EXPANSION = "expansion"
    FUNDING = "funding"
    HIRING = "hiring"
    OTHER = "other"


class Priority(StrEnum):
    HIGH = "high"
    NORMAL = "normal"
    LOW = "low"


class CompetitorStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"


class SourceKind(StrEnum):
    """Which adapter fetches the source."""

    FEED = "feed"
    PAGE = "page"
    PRICING = "pricing"
    JOBS = "jobs"
    NEWS = "news"
    IMAP = "imap"


class SourceLabel(StrEnum):
    """What the source is, as shown in the UI's Type column."""

    CHANGELOG = "changelog"
    BLOG = "blog"
    PRICING = "pricing"
    HOMEPAGE = "homepage"
    NEWSROOM = "newsroom"
    PARTNERS = "partners"
    INTEGRATIONS = "integrations"
    DOCS = "docs"
    JOB_BOARD = "job_board"
    NEWS_SEARCH = "news_search"
    NEWSLETTER = "newsletter"
    OTHER = "other"


class FetchMethod(StrEnum):
    RSS = "rss"
    API = "api"
    PAGE = "page"


class SourceStatus(StrEnum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    BROKEN = "broken"


class EvidenceSide(StrEnum):
    ADDED = "added"
    REMOVED = "removed"


class RecipientStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    UNSUBSCRIBED = "unsubscribed"
    BOUNCED = "bounced"


class DigestFrequency(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    OFF = "off"


class Weekday(StrEnum):
    MON = "mon"
    TUE = "tue"
    WED = "wed"
    THU = "thu"
    FRI = "fri"
    SAT = "sat"
    SUN = "sun"


class FeedbackVia(StrEnum):
    EMAIL = "email"
    UI = "ui"


class EmailKind(StrEnum):
    INSTANT = "instant"
    DIGEST = "digest"
    CONFIRM = "confirm"
    TEST = "test"
    SYSTEM = "system"


class EmailStatus(StrEnum):
    SENT = "sent"
    FAILED = "failed"
    BOUNCED = "bounced"
    SKIPPED = "skipped"  # a digest slot with nothing to send (digest.send_empty off)


class RunTrigger(StrEnum):
    SCHEDULED = "scheduled"
    MANUAL = "manual"


class RunStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    PARTIAL = "partial"
    FAILED = "failed"
    STOPPED_BUDGET = "stopped_budget"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    SKIPPED = "skipped"  # a stage only: it could not run (for example, no OpenAI key)


class ItemStatus(StrEnum):
    DONE = "done"
    FAILED = "failed"


class ChangeOutcome(StrEnum):
    """What classify made of a change."""

    PENDING = "pending"  # not classified yet
    EVENT = "event"  # a candidate event was saved
    NOISE = "noise"  # the model judged it not worth reporting
    NO_EVIDENCE = "no_evidence"  # the quote was not found in the text, so it was dropped
    REFUSED = "refused"  # the model refused
