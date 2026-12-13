"""Database reads and writes used by the UI, CLI and pipeline. No network access here."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_
from sqlmodel import Session, col, select

from radar.db.models import (
    CandidateEvent,
    Change,
    Competitor,
    EmailEvent,
    EmailSend,
    Event,
    EventSource,
    Feedback,
    FeedItem,
    Mute,
    Recipient,
    Source,
)
from radar.db.types import utcnow
from radar.enums import (
    ChangeOutcome,
    CompetitorStatus,
    EmailKind,
    EventType,
    EvidenceSide,
    FeedbackVia,
    FetchMethod,
    Priority,
    RecipientStatus,
    SourceKind,
    SourceLabel,
    SourceStatus,
)
from radar.labels import TYPE_LABELS
from radar.settings import Settings

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class RepoError(ValueError):
    """A request the data rules refuse; the message is shown to the user."""


# --- Competitors ---------------------------------------------------------------------------


def normalize_domain(value: str) -> str:
    """'https://www.Acme.io/pricing' -> 'acme.io'."""
    raw = value.strip().lower()
    if "://" not in raw:
        raw = "https://" + raw
    host = urlsplit(raw).hostname or ""
    host = host.removeprefix("www.").rstrip(".")
    if not _DOMAIN_RE.match(host):
        raise RepoError(f"{value!r} is not a domain, such as acme.io")
    return host


def add_competitor(
    session: Session,
    *,
    name: str,
    domain: str,
    priority: Priority = Priority.NORMAL,
    notes: str = "",
    max_competitors: int = 10,
) -> Competitor:
    name = name.strip()
    if not name:
        raise RepoError("Name is required")
    normalized = normalize_domain(domain)
    if session.exec(select(Competitor).where(Competitor.domain == normalized)).first():
        raise RepoError(f"{normalized} is already a competitor")
    count = session.exec(select(func.count()).select_from(Competitor)).one()
    if count >= max_competitors:
        raise RepoError(
            f"You already track {count} competitors, the limit in limits.max_competitors"
        )
    competitor = Competitor(name=name, domain=normalized, priority=priority, notes=notes.strip())
    session.add(competitor)
    session.commit()
    session.refresh(competitor)
    return competitor


def get_competitor(session: Session, competitor_id: int) -> Competitor:
    competitor = session.get(Competitor, competitor_id)
    if competitor is None:
        raise RepoError(f"No competitor with id {competitor_id}")
    return competitor


def set_competitor_status(session: Session, competitor_id: int, status: CompetitorStatus) -> None:
    competitor = get_competitor(session, competitor_id)
    competitor.status = status
    session.add(competitor)
    session.commit()


def remove_competitor(session: Session, competitor_id: int) -> None:
    """Deletes the competitor with its sources, snapshots and events (cascade)."""
    session.delete(get_competitor(session, competitor_id))
    session.commit()


@dataclass(frozen=True)
class CompetitorOverview:
    competitor: Competitor
    sources: int  # approved or broken: the ones Radar fetches
    proposed: int
    broken: int
    events_30d: int
    last_change_at: datetime | None
    last_fetched_at: datetime | None

    @property
    def health(self) -> str:
        """green: all fetched sources OK; amber: some broken; grey: paused or nothing to fetch."""
        if self.competitor.status is CompetitorStatus.PAUSED or self.sources == 0:
            return "grey"
        return "amber" if self.broken else "green"


def competitors_overview(
    session: Session, *, now: datetime | None = None
) -> list[CompetitorOverview]:
    now = now or utcnow()
    competitors = session.exec(select(Competitor).order_by(col(Competitor.name))).all()
    sources = session.exec(select(Source)).all()
    since = now - timedelta(days=30)
    events = session.exec(
        select(Event.competitor_id, func.count())
        .where(Event.first_seen_at >= since, col(Event.noise_flag).is_(False))
        .group_by(col(Event.competitor_id))
    ).all()
    events_by_competitor = dict(events)

    result = []
    for c in competitors:
        own = [s for s in sources if s.competitor_id == c.id]
        fetched = [s for s in own if s.status in (SourceStatus.APPROVED, SourceStatus.BROKEN)]
        changes = [s.last_change_at for s in own if s.last_change_at]
        fetch_times = [s.last_fetched_at for s in own if s.last_fetched_at]
        result.append(
            CompetitorOverview(
                competitor=c,
                sources=len(fetched),
                proposed=sum(s.status is SourceStatus.PROPOSED for s in own),
                broken=sum(s.status is SourceStatus.BROKEN for s in own),
                events_30d=events_by_competitor.get(c.id or 0, 0),
                last_change_at=max(changes, default=None),
                last_fetched_at=max(fetch_times, default=None),
            )
        )
    return result


# --- Sources -------------------------------------------------------------------------------


def normalize_url(value: str) -> str:
    url = value.strip()
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RepoError(f"{value!r} is not a web address")
    if parts.username or parts.password:
        raise RepoError("Addresses with a username or password are not allowed")
    # Lowercase scheme and host; keep path and query as given; drop the fragment.
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    return f"{parts.scheme.lower()}://{netloc}{path}" + (f"?{parts.query}" if parts.query else "")


def add_source(
    session: Session,
    *,
    competitor_id: int,
    url: str,
    kind: SourceKind,
    method: FetchMethod,
    label: SourceLabel,
    status: SourceStatus = SourceStatus.APPROVED,
    reason: str = "Added by you",
) -> Source:
    get_competitor(session, competitor_id)
    normalized = normalize_url(url)
    existing = session.exec(
        select(Source).where(Source.competitor_id == competitor_id, Source.url == normalized)
    ).first()
    if existing:
        raise RepoError(f"{normalized} is already a source for this competitor")
    source = Source(
        competitor_id=competitor_id,
        url=normalized,
        kind=kind,
        method=method,
        label=label,
        status=status,
        reason=reason,
        # Approved sources are due at once; proposed ones get a time when approved.
        next_fetch_at=utcnow() if status is SourceStatus.APPROVED else None,
    )
    session.add(source)
    session.commit()
    session.refresh(source)
    return source


def sources_for(session: Session, competitor_id: int) -> list[Source]:
    order = {
        SourceStatus.BROKEN: 0, SourceStatus.PROPOSED: 1,
        SourceStatus.APPROVED: 2, SourceStatus.REJECTED: 3,
    }  # fmt: skip
    rows = session.exec(
        select(Source).where(Source.competitor_id == competitor_id).order_by(col(Source.id))
    ).all()
    return sorted(rows, key=lambda s: order[s.status])


def get_source(session: Session, source_id: int) -> Source:
    source = session.get(Source, source_id)
    if source is None:
        raise RepoError(f"No source with id {source_id}")
    return source


def set_source_status(session: Session, source_ids: list[int], status: SourceStatus) -> int:
    """Approve, reject or mark sources. Approving makes the source due now. Returns count."""
    if status is SourceStatus.BROKEN:
        raise RepoError("Sources are marked broken by fetching, not by hand")
    count = 0
    for source_id in source_ids:
        source = get_source(session, source_id)
        if source.status is status:
            continue
        source.status = status
        if status is SourceStatus.APPROVED:
            source.next_fetch_at = utcnow()
            source.fail_count = 0
            source.last_error = None
        session.add(source)
        count += 1
    session.commit()
    return count


def remove_sources(session: Session, source_ids: list[int]) -> int:
    count = 0
    for source_id in source_ids:
        session.delete(get_source(session, source_id))
        count += 1
    session.commit()
    return count


def proposed_source_ids(session: Session, competitor_id: int) -> list[int]:
    rows = session.exec(
        select(Source.id).where(
            Source.competitor_id == competitor_id, Source.status == SourceStatus.PROPOSED
        )
    ).all()
    return [r for r in rows if r is not None]


# --- Changes (the Events page until classification arrives) --------------------------------


@dataclass(frozen=True)
class ChangeRow:
    change: Change
    source: Source
    competitor: Competitor
    feed_item: FeedItem | None
    candidate: CandidateEvent | None = None

    @property
    def dropped(self) -> bool:
        """Classify judged it noise or found no evidence for it."""
        return self.change.outcome in DROPPED_OUTCOMES

    @property
    def entities(self) -> dict[str, list[str]]:
        if self.candidate is None:
            return {}
        data: dict[str, list[str]] = json.loads(self.candidate.entities_json or "{}")
        return {k: v for k, v in data.items() if v}

    @property
    def is_removal(self) -> bool:
        return not self.change.added_text.strip() and bool(self.change.removed_text.strip())

    @property
    def title(self) -> str:
        """A one-line headline: the classified title, else the feed item's title, else the
        first changed line."""
        if self.candidate is not None:
            return self.candidate.title
        if self.feed_item is not None and self.feed_item.title:
            return self.feed_item.title
        if self.is_removal:
            return "Removed: " + _first_line(self.change.removed_text)
        return _first_line(self.change.added_text)

    @property
    def url(self) -> str:
        if self.feed_item is not None and self.feed_item.url:
            return self.feed_item.url
        return self.source.url

    @property
    def when(self) -> datetime:
        """When it happened: the item's publication time if known, else detection time."""
        if self.feed_item is not None and self.feed_item.published_at is not None:
            return self.feed_item.published_at
        return self.change.detected_at


DROPPED_OUTCOMES = (ChangeOutcome.NOISE, ChangeOutcome.NO_EVIDENCE)


def list_changes(
    session: Session,
    *,
    competitor_ids: list[int] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    search: str | None = None,
    include_catch_up: bool = True,
    event_types: list[EventType] | None = None,
    include_dropped: bool = False,
    limit: int = 500,
) -> list[ChangeRow]:
    """Changes newest first, with their source, competitor, feed item and classification.

    Changes classify dropped (noise, no evidence) are hidden unless `include_dropped`.
    `event_types` keeps only changes classified as one of those types."""
    query = (
        select(Change, Source, Competitor, FeedItem)
        .join(Source, col(Source.id) == Change.source_id)
        .join(Competitor, col(Competitor.id) == Source.competitor_id)
        .join(FeedItem, col(FeedItem.id) == Change.feed_item_id, isouter=True)
        .join(CandidateEvent, col(CandidateEvent.change_id) == Change.id, isouter=True)
    )
    if not include_dropped:
        query = query.where(col(Change.outcome).not_in(DROPPED_OUTCOMES))
    if event_types:
        query = query.where(col(CandidateEvent.event_type).in_(event_types))
    if competitor_ids:
        query = query.where(col(Competitor.id).in_(competitor_ids))
    if since is not None:
        query = query.where(Change.detected_at >= since)
    if until is not None:
        query = query.where(Change.detected_at < until)
    if not include_catch_up:
        query = query.where(col(Change.catch_up).is_(False))
    if search and search.strip():
        like = f"%{search.strip()}%"
        query = query.where(
            or_(
                col(Change.added_text).ilike(like),
                col(Change.removed_text).ilike(like),
                col(FeedItem.title).ilike(like),
                col(CandidateEvent.title).ilike(like),
                col(CandidateEvent.summary).ilike(like),
            )
        )
    rows = session.exec(query.order_by(col(Change.detected_at).desc()).limit(limit)).all()
    # sqlmodel's select() takes at most four entities, so candidates come in a second query.
    candidates = {
        ce.change_id: ce
        for ce in session.exec(
            select(CandidateEvent).where(
                col(CandidateEvent.change_id).in_([c.id for c, *_ in rows])
            )
        ).all()
    }
    result = [
        ChangeRow(
            change=c, source=s, competitor=comp, feed_item=f, candidate=candidates.get(c.id or 0)
        )
        for c, s, comp, f in rows
    ]
    return sorted(result, key=lambda r: r.when, reverse=True)


def last_check_at(session: Session) -> datetime | None:
    return session.exec(select(func.max(Source.last_fetched_at))).one()


def _first_line(text: str, limit: int = 140) -> str:
    line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


# --- Recipients ----------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s.]{2,}$")


def normalize_email(value: str) -> str:
    email = value.strip()
    if not _EMAIL_RE.match(email) or len(email) > 254:
        raise RepoError(f"{value!r} is not an email address")
    local, _, domain = email.rpartition("@")
    return f"{local}@{domain.lower()}"


def list_recipients(session: Session) -> list[Recipient]:
    return list(session.exec(select(Recipient).order_by(col(Recipient.created_at))).all())


def get_recipient(session: Session, recipient_id: int) -> Recipient:
    recipient = session.get(Recipient, recipient_id)
    if recipient is None:
        raise RepoError(f"No recipient with id {recipient_id}")
    return recipient


def owner(session: Session) -> Recipient | None:
    return session.exec(select(Recipient).where(col(Recipient.is_owner).is_(True))).first()


def add_recipient(session: Session, email: str, settings: Settings) -> Recipient:
    """A pending recipient with alert settings seeded from config. Re-adding an address
    that unsubscribed or never confirmed makes it pending again (a new confirmation)."""
    address = normalize_email(email)
    existing = session.exec(
        select(Recipient).where(func.lower(Recipient.email) == address.lower())
    ).first()
    if existing is not None:
        if existing.status is RecipientStatus.ACTIVE:
            raise RepoError(f"{address} already receives alerts")
        if existing.status is RecipientStatus.BOUNCED:
            raise RepoError(f"Email to {address} bounced; remove it and add it again to retry")
        existing.status = RecipientStatus.PENDING
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing
    recipient = Recipient(
        email=address,
        timezone=settings.schedule.timezone,
        digest_frequency=settings.digest.frequency,
        digest_day=settings.digest.day,
        digest_time=settings.digest.time,
        digest_floor=settings.alerts.digest_floor,
        send_empty=settings.digest.send_empty,
        instant_threshold=settings.alerts.instant_threshold,
        daily_cap=settings.alerts.daily_cap,
    )
    session.add(recipient)
    session.commit()
    session.refresh(recipient)
    return recipient


def confirm_recipient(session: Session, recipient_id: int, now: datetime) -> Recipient:
    """Double opt-in done: active, first digest pending, owner if there is none yet."""
    recipient = get_recipient(session, recipient_id)
    if recipient.status is RecipientStatus.ACTIVE:
        return recipient
    recipient.status = RecipientStatus.ACTIVE
    recipient.confirmed_at = now
    recipient.first_digest_pending = True
    if owner(session) is None:
        recipient.is_owner = True
    session.add(recipient)
    session.commit()
    session.refresh(recipient)
    return recipient


def unsubscribe_recipient(session: Session, recipient_id: int) -> Recipient:
    recipient = get_recipient(session, recipient_id)
    recipient.status = RecipientStatus.UNSUBSCRIBED
    recipient.first_digest_pending = False
    was_owner = recipient.is_owner
    recipient.is_owner = False
    session.add(recipient)
    session.commit()
    if was_owner:
        _hand_over_owner(session)
    session.refresh(recipient)
    return recipient


def remove_recipient(session: Session, recipient_id: int) -> None:
    recipient = get_recipient(session, recipient_id)
    was_owner = recipient.is_owner
    session.delete(recipient)
    session.commit()
    if was_owner:
        _hand_over_owner(session)


def set_owner(session: Session, recipient_id: int) -> None:
    recipient = get_recipient(session, recipient_id)
    if recipient.status is not RecipientStatus.ACTIVE:
        raise RepoError("Only a confirmed, active recipient can be the owner")
    current = owner(session)
    if current is not None and current.id != recipient.id:
        current.is_owner = False
        session.add(current)
        session.flush()  # the partial unique index allows one owner at a time
    recipient.is_owner = True
    session.add(recipient)
    session.commit()


def _hand_over_owner(session: Session) -> None:
    """The earliest-confirmed active recipient becomes owner, if any."""
    if owner(session) is not None:
        return
    nxt = session.exec(
        select(Recipient)
        .where(Recipient.status == RecipientStatus.ACTIVE)
        .order_by(col(Recipient.confirmed_at))
    ).first()
    if nxt is not None:
        nxt.is_owner = True
        session.add(nxt)
        session.commit()


RECIPIENT_SETTINGS = (
    "timezone",
    "digest_frequency",
    "digest_day",
    "digest_time",
    "digest_floor",
    "send_empty",
    "instant_on",
    "instant_threshold",
    "daily_cap",
)


def update_recipient(session: Session, recipient_id: int, **values: object) -> Recipient:
    """Change a recipient's digest and instant alert settings (validated like config.yaml)."""
    unknown = set(values) - set(RECIPIENT_SETTINGS)
    if unknown:
        raise RepoError(f"Unknown recipient settings: {', '.join(sorted(unknown))}")
    recipient = get_recipient(session, recipient_id)
    if "timezone" in values:
        try:
            ZoneInfo(str(values["timezone"]))
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise RepoError(f"Unknown time zone {values['timezone']!r}") from exc
    if "digest_time" in values:
        raw = str(values["digest_time"])
        if not re.fullmatch(r"\d{2}:\d{2}", raw):
            raise RepoError("Digest time must be HH:MM")
        try:
            time.fromisoformat(raw)
        except ValueError as exc:
            raise RepoError("Digest time must be HH:MM") from exc
    if "digest_floor" in values:
        floor = int(values["digest_floor"])  # type: ignore[call-overload]
        if not 0 <= floor <= 100:
            raise RepoError("Digest floor must be between 0 and 100")
    if "instant_threshold" in values:
        threshold = int(values["instant_threshold"])  # type: ignore[call-overload]
        if not 0 <= threshold <= 100:
            raise RepoError("Instant threshold must be between 0 and 100")
    if "daily_cap" in values and int(values["daily_cap"]) < 0:  # type: ignore[call-overload]
        raise RepoError("Daily cap can't be negative")
    floor_after = int(values.get("digest_floor", recipient.digest_floor))  # type: ignore[call-overload]
    threshold_after = int(values.get("instant_threshold", recipient.instant_threshold))  # type: ignore[call-overload]
    if floor_after >= threshold_after:
        raise RepoError("The digest floor must be below the instant threshold")
    for key, value in values.items():
        setattr(recipient, key, value)
    session.add(recipient)
    session.commit()
    session.refresh(recipient)
    return recipient


@dataclass(frozen=True)
class SentEmail:
    send: EmailSend
    recipient: str
    events: int


def email_history(session: Session, limit: int = 50) -> list[SentEmail]:
    counts = (
        select(EmailEvent.email_send_id, func.count().label("n"))
        .group_by(col(EmailEvent.email_send_id))
        .subquery()
    )
    rows = session.exec(
        select(EmailSend, Recipient.email, counts.c.n)
        .join(Recipient, col(Recipient.id) == EmailSend.recipient_id)
        .join(counts, counts.c.email_send_id == EmailSend.id, isouter=True)
        .order_by(col(EmailSend.sent_at).desc())
        .limit(limit)
    ).all()
    return [SentEmail(send=s, recipient=e, events=int(n or 0)) for s, e, n in rows]


# --- Feedback, mutes, noise ----------------------------------------------------------------


def record_feedback(
    session: Session,
    *,
    event_id: int,
    value: int,
    via: FeedbackVia,
    recipient_id: int | None = None,
) -> Feedback:
    """One vote per recipient per event (the latest wins). UI votes have no recipient."""
    if value not in (1, -1):
        raise RepoError("Feedback is +1 (useful) or -1 (not useful)")
    if session.get(Event, event_id) is None:
        raise RepoError(f"No event with id {event_id}")
    match = (
        col(Feedback.recipient_id).is_(None)
        if recipient_id is None
        else Feedback.recipient_id == recipient_id
    )
    row = session.exec(select(Feedback).where(Feedback.event_id == event_id, match)).first()
    if row is None:
        row = Feedback(event_id=event_id, recipient_id=recipient_id, value=value, via=via)
    row.value, row.via, row.created_at = value, via, utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def add_mute(
    session: Session,
    recipient_id: int,
    *,
    competitor_id: int | None = None,
    event_type: EventType | None = None,
    keyword: str | None = None,
) -> Mute:
    keyword = (keyword or "").strip() or None
    if competitor_id is None and event_type is None and keyword is None:
        raise RepoError("A mute needs a competitor, a type or a keyword")
    get_recipient(session, recipient_id)
    existing = session.exec(
        select(Mute).where(
            Mute.recipient_id == recipient_id,
            Mute.competitor_id == competitor_id if competitor_id is not None
            else col(Mute.competitor_id).is_(None),
            Mute.event_type == event_type if event_type is not None
            else col(Mute.event_type).is_(None),
            func.lower(Mute.keyword) == keyword.lower() if keyword is not None
            else col(Mute.keyword).is_(None),
        )
    ).first()  # fmt: skip
    if existing is not None:
        return existing
    mute = Mute(
        recipient_id=recipient_id, competitor_id=competitor_id, event_type=event_type,
        keyword=keyword,
    )  # fmt: skip
    session.add(mute)
    session.commit()
    session.refresh(mute)
    return mute


def remove_mute(session: Session, mute_id: int) -> None:
    mute = session.get(Mute, mute_id)
    if mute is not None:
        session.delete(mute)
        session.commit()


def mute_label(mute: Mute, competitor: str | None) -> str:
    """'Acme · Hiring', 'Acme', 'Hiring', 'keyword: webinar'."""
    parts = [p for p in (competitor, TYPE_LABELS[mute.event_type] if mute.event_type else None)
             if p]  # fmt: skip
    if mute.keyword:
        parts.append(f"keyword: {mute.keyword}")
    return " · ".join(parts)


def mutes_for(session: Session, recipient_id: int) -> list[tuple[Mute, str]]:
    rows = session.exec(
        select(Mute, Competitor.name)
        .join(Competitor, col(Competitor.id) == Mute.competitor_id, isouter=True)
        .where(Mute.recipient_id == recipient_id)
        .order_by(col(Mute.created_at))
    ).all()
    return [(m, mute_label(m, name)) for m, name in rows]


def set_noise(session: Session, event_id: int, noise: bool = True) -> None:
    """Flag an event as noise: it is never emailed and is hidden on the Events page."""
    event = session.get(Event, event_id)
    if event is None:
        raise RepoError(f"No event with id {event_id}")
    event.noise_flag = noise
    session.add(event)
    session.commit()


# --- Events --------------------------------------------------------------------------------


@dataclass(frozen=True)
class EventSourceRow:
    source: EventSource
    label: SourceLabel | None
    change: Change | None
    evidence_side: EvidenceSide


@dataclass(frozen=True)
class EventRow:
    event: Event
    competitor: Competitor
    sources: list[EventSourceRow]
    emailed: str  # "Instant", "Digest 15 Dec" or ""
    useful: int
    not_useful: int

    @property
    def score_parts(self) -> dict[str, object]:
        data: dict[str, object] = json.loads(self.event.score_parts_json or "{}")
        return data

    @property
    def entities(self) -> dict[str, list[str]]:
        data: dict[str, list[str]] = json.loads(self.event.entities_json or "{}")
        return {k: v for k, v in data.items() if v}


def _event_sources(session: Session, event_ids: list[int]) -> dict[int, list[EventSourceRow]]:
    rows = session.exec(
        select(EventSource, Change, Source.label, CandidateEvent.evidence_side)
        .join(Change, col(Change.id) == EventSource.change_id, isouter=True)
        .join(Source, col(Source.id) == Change.source_id, isouter=True)
        .join(CandidateEvent, col(CandidateEvent.change_id) == Change.id, isouter=True)
        .where(col(EventSource.event_id).in_(event_ids))
        .order_by(col(EventSource.credibility).desc(), col(EventSource.added_at))
    ).all()
    out: dict[int, list[EventSourceRow]] = {}
    for es, change, label, side in rows:
        out.setdefault(es.event_id, []).append(
            EventSourceRow(
                es,
                SourceLabel(label) if label else None,
                change,
                EvidenceSide(side) if side else EvidenceSide.ADDED,
            )
        )
    return out


def _emailed(session: Session, event_ids: list[int]) -> dict[int, str]:
    rows = session.exec(
        select(EmailEvent.event_id, EmailEvent.kind, EmailSend.sent_at)
        .join(EmailSend, col(EmailSend.id) == EmailEvent.email_send_id)
        .where(col(EmailEvent.event_id).in_(event_ids))
        .order_by(col(EmailSend.sent_at))
    ).all()
    out: dict[int, str] = {}
    for event_id, kind, sent_at in rows:
        if out.get(event_id) == "Instant":
            continue  # an instant alert is the more telling fact
        out[event_id] = "Instant" if kind is EmailKind.INSTANT else f"Digest {sent_at:%-d %b}"
    return out


def list_events(
    session: Session,
    *,
    competitor_ids: list[int] | None = None,
    event_types: list[EventType] | None = None,
    min_score: int = 0,
    since: datetime | None = None,
    until: datetime | None = None,
    search: str | None = None,
    emailed: bool | None = None,
    include_noise: bool = False,
    include_catch_up: bool = True,
    limit: int = 500,
) -> list[EventRow]:
    """Events newest first with their sources, email status and feedback counts."""
    query = select(Event, Competitor).join(Competitor, col(Competitor.id) == Event.competitor_id)
    if competitor_ids:
        query = query.where(col(Competitor.id).in_(competitor_ids))
    if event_types:
        query = query.where(col(Event.event_type).in_(event_types))
    if min_score:
        query = query.where(col(Event.score) >= min_score)
    if since is not None:
        query = query.where(Event.first_seen_at >= since)
    if until is not None:
        query = query.where(Event.first_seen_at < until)
    if not include_noise:
        query = query.where(col(Event.noise_flag).is_(False))
    if not include_catch_up:
        query = query.where(col(Event.catch_up).is_(False))
    if search and search.strip():
        like = f"%{search.strip()}%"
        query = query.where(
            or_(col(Event.title).ilike(like), col(Event.summary).ilike(like),
                col(Event.reason).ilike(like))
        )  # fmt: skip
    rows = session.exec(query.order_by(col(Event.first_seen_at).desc()).limit(limit)).all()
    ids = [e.id for e, _ in rows if e.id is not None]
    sources = _event_sources(session, ids)
    sent = _emailed(session, ids)
    votes: dict[int, Counter[int]] = {}
    for event_id, value in session.exec(
        select(Feedback.event_id, Feedback.value).where(col(Feedback.event_id).in_(ids))
    ).all():
        votes.setdefault(event_id, Counter())[value] += 1
    result = []
    for event, competitor in rows:
        assert event.id is not None
        if emailed is not None and (event.id in sent) is not emailed:
            continue
        v = votes.get(event.id, Counter())
        result.append(
            EventRow(event, competitor, sources.get(event.id, []), sent.get(event.id, ""),
                     v[1], v[-1])
        )  # fmt: skip
    return result
