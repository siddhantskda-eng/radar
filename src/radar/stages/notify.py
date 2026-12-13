"""Notify stage: digests, the first (catch-up) digest, and instant alerts (`instant.py`).

Digest path (ARCHITECTURE.md, "Notification"):
- Each active recipient has at most one digest per slot: `daily:<local date>` or
  `weekly:<local date of the digest day>`. A slot is due once its local time has passed,
  it is not before the recipient confirmed, and no `email_send` row holds it (a unique
  index makes this at most once even across processes).
- Window: since the recipient's last digest (or one day / seven days before the slot).
- Events: weight above 0 (current profile version), not flagged noise, scored at least
  the recipient's floor, not muted, updated in the window and never listed in an
  earlier digest for this recipient. Top events carry feedback and mute links. Events already
  sent as instant alerts appear as "Already sent" lines. Top = up to 5 by score.
- Empty digests are skipped (logged as `skipped` for the slot) unless `send_empty` is on.
  The first digest is sent even when empty.

First digest: after confirming, a recipient gets one digest of the last
`baseline.catch_up_days` (catch-up events included) once every approved source has been
fetched since the confirmation and every change has been classified and clustered.
Regular digests wait until it has gone out.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from radar.db.models import (
    CandidateEvent,
    Change,
    Competitor,
    EmailEvent,
    EmailSend,
    Event,
    EventSource,
    Mute,
    Recipient,
    Run,
    Source,
)
from radar.db.repo import DROPPED_OUTCOMES
from radar.enums import (
    ChangeOutcome,
    CompetitorStatus,
    DigestFrequency,
    EmailKind,
    EmailStatus,
    EventType,
    EvidenceSide,
    RecipientStatus,
    SourceStatus,
    Weekday,
)
from radar.labels import LABEL_NAMES
from radar.mail.content import (
    CompetitorGroup,
    DigestContent,
    DigestKind,
    EventItem,
    FeedbackLinks,
    Footer,
    InstantContent,
)
from radar.mail.mailer import Mailer
from radar.mail.render import EN_DASH, render_digest, render_instant
from radar.profile import store
from radar.settings import Settings
from radar.stages import instant
from radar.stages.base import StageContext, StageResult
from radar.stages.instant import muted

log = structlog.get_logger(__name__)

TOP_EVENTS = 5
WEEKDAYS = list(Weekday)  # Monday first, matching date.weekday()
DAY_NAMES = {
    Weekday.MON: "Mondays",
    Weekday.TUE: "Tuesdays",
    Weekday.WED: "Wednesdays",
    Weekday.THU: "Thursdays",
    Weekday.FRI: "Fridays",
    Weekday.SAT: "Saturdays",
    Weekday.SUN: "Sundays",
}


# --- schedule --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    key: str  # "daily:2026-12-14"
    at: datetime  # UTC
    local_date: date


def latest_slot(recipient: Recipient, now: datetime) -> Slot | None:
    """The most recent scheduled digest time at or before `now`, or None if digests are off."""
    if recipient.digest_frequency is DigestFrequency.OFF:
        return None
    tz = ZoneInfo(recipient.timezone)
    local = now.astimezone(tz)
    hour, minute = (int(x) for x in recipient.digest_time.split(":"))

    def at(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=tz)

    if recipient.digest_frequency is DigestFrequency.DAILY:
        prefix, step = "daily", timedelta(days=1)
        day = local.date()
    else:
        prefix, step = "weekly", timedelta(days=7)
        back = (local.weekday() - WEEKDAYS.index(recipient.digest_day)) % 7
        day = local.date() - timedelta(days=back)
    if at(day) > local:
        day -= step
    return Slot(key=f"{prefix}:{day.isoformat()}", at=at(day).astimezone(UTC), local_date=day)


def schedule_label(recipient: Recipient) -> str:
    tz = recipient.timezone
    if recipient.digest_frequency is DigestFrequency.OFF:
        return ""
    if recipient.digest_frequency is DigestFrequency.DAILY:
        return f"Daily, {recipient.digest_time} ({tz})"
    return f"Weekly, {DAY_NAMES[recipient.digest_day]} {recipient.digest_time} ({tz})"


def _first_slot(recipient: Recipient) -> str:
    assert recipient.confirmed_at is not None
    return f"first:{recipient.confirmed_at:%Y-%m-%dT%H:%M:%S}"


def first_digest_ready(session: Session, recipient: Recipient) -> bool:
    """Every approved source fetched since the confirmation; nothing left to classify or
    cluster."""
    if recipient.confirmed_at is None:
        return False
    fetched = session.exec(
        select(Source.last_fetched_at)
        .join(Competitor, col(Competitor.id) == Source.competitor_id)
        .where(Source.status == SourceStatus.APPROVED)
        .where(Competitor.status == CompetitorStatus.ACTIVE)
    ).all()
    if not fetched or any(t is None or t < recipient.confirmed_at for t in fetched):
        return False
    unclassified = session.exec(
        select(func.count()).select_from(Change).where(Change.outcome == ChangeOutcome.PENDING)
    ).one()
    if unclassified:
        return False
    unclustered = session.exec(
        select(func.count())
        .select_from(CandidateEvent)
        .where(col(CandidateEvent.event_id).is_(None))
    ).one()
    return unclustered == 0


@dataclass(frozen=True)
class Due:
    recipient_id: int
    slot: str
    first: bool

    @property
    def key(self) -> str:
        return f"{'first' if self.first else 'digest'}:{self.recipient_id}:{self.slot}"

    @classmethod
    def parse(cls, key: str) -> Due:
        kind, rid, slot = key.split(":", 2)
        return cls(recipient_id=int(rid), slot=slot, first=kind == "first")


def due_digests(session: Session, now: datetime) -> list[Due]:
    due: list[Due] = []
    recipients = session.exec(
        select(Recipient)
        .where(Recipient.status == RecipientStatus.ACTIVE)
        .order_by(col(Recipient.id))
    ).all()
    for r in recipients:
        assert r.id is not None
        if r.digest_frequency is DigestFrequency.OFF:
            continue
        if r.first_digest_pending:
            if first_digest_ready(session, r) and not _slot_used(session, r.id, _first_slot(r)):
                due.append(Due(r.id, _first_slot(r), first=True))
            continue
        slot = latest_slot(r, now)
        if slot is None or (r.confirmed_at is not None and slot.at < r.confirmed_at):
            continue
        if not _slot_used(session, r.id, slot.key):
            due.append(Due(r.id, slot.key, first=False))
    return due


def _slot_used(session: Session, recipient_id: int, slot: str) -> bool:
    return (
        session.exec(
            select(EmailSend.id).where(
                EmailSend.recipient_id == recipient_id, EmailSend.slot == slot
            )
        ).first()
        is not None
    )


# --- content ---------------------------------------------------------------------------------


LinkMaker = Callable[[Event, Competitor], FeedbackLinks]


def event_items(
    session: Session,
    events: list[tuple[Event, Competitor]],
    tz: ZoneInfo,
    links: LinkMaker | None = None,
    texts: dict[int, tuple[str, str | None]] | None = None,
) -> list[EventItem]:
    """Email blocks for events, with their best source first. `texts` overrides an event's
    summary and reason (the email summary, for instant alerts)."""
    items: list[EventItem] = []
    for event, competitor in events:
        assert event.id is not None
        sources = session.exec(
            select(EventSource, Source, CandidateEvent)
            .join(Change, col(Change.id) == EventSource.change_id, isouter=True)
            .join(Source, col(Source.id) == Change.source_id, isouter=True)
            .join(CandidateEvent, col(CandidateEvent.change_id) == Change.id, isouter=True)
            .where(EventSource.event_id == event.id)
            .order_by(col(EventSource.credibility).desc(), col(EventSource.added_at))
        ).all()
        if not sources:
            continue  # an event always has a source; skip rather than email without one
        first, source, candidate = sources[0]
        summary, reason = (texts or {}).get(event.id, (event.summary, event.reason))
        items.append(
            EventItem(
                event_id=event.id,
                competitor=competitor.name,
                event_type=event.event_type,
                title=event.title,
                summary=summary,
                date_label=f"{event.first_seen_at.astimezone(tz):%-d %b}",
                url=first.url,
                source_name=LABEL_NAMES[source.label] if source is not None else "Source",
                evidence_quote=first.evidence_quote,
                evidence_removed=(
                    candidate is not None and candidate.evidence_side is EvidenceSide.REMOVED
                ),
                more_sources=len(sources) - 1,
                reason=reason,
                score=event.score,
                links=links(event, competitor) if links is not None else None,
            )
        )
    return items


def _period_label(kind: DigestKind, since: datetime, until: datetime, tz: ZoneInfo) -> str:
    end = until.astimezone(tz).date()
    if kind == "daily":
        return f"{end:%-d %b}"
    start = since.astimezone(tz).date()
    if kind == "weekly":
        start, end = end - timedelta(days=7), end - timedelta(days=1)
    if start == end:
        return f"{end:%-d %b}"
    if start.month == end.month:
        return f"{start:%-d}{EN_DASH}{end:%-d %b}"
    return f"{start:%-d %b}{EN_DASH}{end:%-d %b}"


def build_digest(
    session: Session,
    settings: Settings,
    recipient: Recipient,
    *,
    kind: DigestKind,
    since: datetime,
    until: datetime,
    unsubscribe_url: str,
    weights: Mapping[EventType, int],
    links: LinkMaker | None = None,
    test: bool = False,
) -> DigestContent:
    assert recipient.id is not None
    tz = ZoneInfo(recipient.timezone)
    window = col(Event.first_seen_at) if kind == "first" else col(Event.updated_at)
    rows = session.exec(
        select(Event, Competitor)
        .join(Competitor, col(Competitor.id) == Event.competitor_id)
        .where(col(Event.noise_flag).is_(False))
        .where(window >= since, window <= until)
    ).all()
    mutes = list(session.exec(select(Mute).where(Mute.recipient_id == recipient.id)).all())
    listed_before: set[int] = set()
    if not test:
        listed_before = set(
            session.exec(
                select(EmailEvent.event_id).where(
                    EmailEvent.recipient_id == recipient.id, EmailEvent.kind == EmailKind.DIGEST
                )
            ).all()
        )
    sent_instantly = set(
        session.exec(
            select(EmailEvent.event_id).where(
                EmailEvent.recipient_id == recipient.id, EmailEvent.kind == EmailKind.INSTANT
            )
        ).all()
    )

    fresh: list[tuple[Event, Competitor]] = []
    already: list[tuple[Event, Competitor]] = []
    for event, competitor in rows:
        if event.id in listed_before:
            continue
        if weights.get(event.event_type, 0) == 0 or muted(event, mutes):
            continue
        if event.score is None or event.score < recipient.digest_floor:
            continue  # not scored yet (scoring waits for budget), or below the floor
        (already if event.id in sent_instantly else fresh).append((event, competitor))
    fresh.sort(key=lambda ec: (-(ec[0].score or 0), -ec[0].first_seen_at.timestamp()))
    top = event_items(session, fresh[:TOP_EVENTS], tz, links)
    rest = event_items(session, fresh[TOP_EVENTS:], tz)
    items = top + rest
    groups: dict[str, list[EventItem]] = {}
    for item in rest:
        groups.setdefault(item.competitor, []).append(item)

    changes = session.exec(
        select(Change.id, Source.competitor_id)
        .join(Source, col(Source.id) == Change.source_id)
        .where(Change.detected_at >= since, Change.detected_at <= until)
        .where(col(Change.outcome).not_in(DROPPED_OUTCOMES))
    ).all()
    active = session.exec(
        select(Competitor.name)
        .where(Competitor.status == CompetitorStatus.ACTIVE)
        .order_by(col(Competitor.name))
    ).all()
    already_items = event_items(session, already, tz)
    with_events = {i.competitor for i in items} | {i.competitor for i in already_items}
    counts = Counter(i.event_type for i in items)

    broken: list[str] = []
    if recipient.is_owner:
        for source, name in session.exec(
            select(Source, Competitor.name)
            .join(Competitor, col(Competitor.id) == Source.competitor_id)
            .where(Source.status == SourceStatus.BROKEN)
        ).all():
            broken.append(f"{name}: {LABEL_NAMES[source.label]} ({source.url})")

    sender = settings.email.sender
    return DigestContent(
        kind=kind,
        period_label=_period_label(kind, since, until, tz),
        changes=len(changes),
        competitors_changed=len({c for _, c in changes}),
        top=top,
        groups=[CompetitorGroup(name, evs) for name, evs in sorted(groups.items())],
        already_sent=already_items,
        quiet=[n for n in active if n not in with_events],
        broken_sources=broken,
        footer=Footer(
            recipient=recipient.email,
            watched=list(active),
            sender_name=sender.name,
            sender_contact=sender.contact,
            postal_address=sender.postal_address,
            unsubscribe_url=unsubscribe_url,
            schedule_label=schedule_label(recipient),
        ),
        catch_up_days=settings.baseline.catch_up_days,
        frequency_label=recipient.digest_frequency.value,
        test=test,
        type_counts=[(t, counts[t]) for t in EventType if counts[t]],
    )


def digest_kind(recipient: Recipient) -> DigestKind:
    return "daily" if recipient.digest_frequency is DigestFrequency.DAILY else "weekly"


def window_start(session: Session, recipient: Recipient, slot_at: datetime) -> datetime:
    """Since the last digest (sent or skipped), else one day or one week before the slot."""
    last = session.exec(
        select(func.max(EmailSend.sent_at)).where(
            EmailSend.recipient_id == recipient.id,
            EmailSend.kind == EmailKind.DIGEST,
            col(EmailSend.status).in_([EmailStatus.SENT, EmailStatus.SKIPPED]),
        )
    ).one()
    if last is not None:
        return last
    days = 1 if recipient.digest_frequency is DigestFrequency.DAILY else 7
    return slot_at - timedelta(days=days)


# --- stage -----------------------------------------------------------------------------------


def footer_for(settings: Settings, recipient: Recipient, session: Session, unsub: str) -> Footer:
    active = session.exec(
        select(Competitor.name)
        .where(Competitor.status == CompetitorStatus.ACTIVE)
        .order_by(col(Competitor.name))
    ).all()
    sender = settings.email.sender
    return Footer(
        recipient=recipient.email,
        watched=list(active),
        sender_name=sender.name,
        sender_contact=sender.contact,
        postal_address=sender.postal_address,
        unsubscribe_url=unsub,
        schedule_label=schedule_label(recipient),
    )


def link_maker(mailer: Mailer, recipient: Recipient) -> LinkMaker:
    def make(event: Event, competitor: Competitor) -> FeedbackLinks:
        assert event.id is not None and competitor.id is not None
        return mailer.event_links(
            recipient,
            event_id=event.id,
            competitor_id=competitor.id,
            competitor=competitor.name,
            event_type=event.event_type,
        )

    return make


def _ids(raw: str) -> list[int]:
    return [int(x) for x in raw.split("-") if x]


class NotifyStage:
    """Digests (scheduled and first) and instant alerts. Items of one recipient run one
    at a time, so the daily cap is counted correctly."""

    name = "notify"
    version = "1"
    needs_llm = False  # uses the LLM for email summaries when there is one
    needs_mailer = True

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        # Instant alerts first: when a digest is due in the same run, it lists what the
        # alerts did not (items of one recipient run in this order).
        now = ctx.now()
        keys: list[str] = []
        weights = store.current(ctx.engine, ctx.settings).weights
        recipients = session.exec(
            select(Recipient)
            .where(Recipient.status == RecipientStatus.ACTIVE)
            .order_by(col(Recipient.id))
        ).all()
        for r in recipients:
            p = instant.plan(session, ctx.settings, r, now, weights)
            if p.hold:
                keys.append(f"hold:{r.id}:{'-'.join(map(str, p.hold))}")
            keys += [f"instant:{r.id}:{'-'.join(map(str, b))}" for b in p.batches]
        return keys + [d.key for d in due_digests(session, now)]

    def serial_key(self, item_key: str) -> str:
        return f"recipient:{item_key.split(':')[1]}"

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        mailer = ctx.mailer
        if mailer is None:
            raise RuntimeError("notify needs a mailer")
        kind = item_key.split(":", 1)[0]
        if kind == "instant":
            return await self._instant(item_key, ctx, mailer)
        if kind == "hold":
            _, rid, ids = item_key.split(":", 2)
            with Session(ctx.engine) as session:
                n = instant.hold(session, int(rid), _ids(ids), ctx.now())
            return StageResult(detail=f"held {n} for tomorrow", counts={"held": n})
        return await self._digest(item_key, ctx, mailer)

    # --- instant ----------------------------------------------------------------------------

    async def _instant(self, item_key: str, ctx: StageContext, mailer: Mailer) -> StageResult:
        _, rid, raw = item_key.split(":", 2)
        now = ctx.now()
        with Session(ctx.engine) as session:
            recipient = session.get(Recipient, int(rid))
            if recipient is None or recipient.status is not RecipientStatus.ACTIVE:
                return StageResult(detail="recipient no longer active")
            # Re-check at send time: another email may have taken the cap or these events.
            emailed = set(
                session.exec(
                    select(EmailEvent.event_id).where(EmailEvent.recipient_id == recipient.id)
                )
            )
            room = max(recipient.daily_cap - instant.sent_today(session, recipient, now), 0)
            ids = [i for i in _ids(raw) if i not in emailed][:room]
            if not ids:
                return StageResult(detail="nothing left to send")
            rows = session.exec(
                select(Event, Competitor)
                .join(Competitor, col(Competitor.id) == Event.competitor_id)
                .where(col(Event.id).in_(ids))
            ).all()
            order = {eid: n for n, eid in enumerate(ids)}
            events = sorted(rows, key=lambda ec: order[ec[0].id or 0])
            for ev, _c in events:
                session.expunge(ev)
            reaches_cap = instant.sent_today(session, recipient, now) + len(ids) >= (
                recipient.daily_cap
            )
            page_url, one_click = mailer.unsubscribe_urls(recipient)
            footer = footer_for(ctx.settings, recipient, session, page_url)
            session.expunge(recipient)

        texts = await instant.email_texts(ctx.engine, ctx.llm, events)
        with Session(ctx.engine) as session:
            items = event_items(
                session, events, ZoneInfo(recipient.timezone), link_maker(mailer, recipient), texts
            )
        if not items:
            return StageResult(detail="no events with a source")
        content = InstantContent(
            events=items,
            footer=footer,
            cap_notice=instant.cap_notice(recipient) if reaches_cap else None,
        )
        rendered = render_instant(content)
        await mailer.deliver(
            ctx.engine,
            recipient,
            rendered,
            kind=EmailKind.INSTANT,
            event_ids=content.event_ids,
            unsubscribe_url=one_click,
        )
        assert recipient.id is not None
        with Session(ctx.engine) as session:
            instant.release(session, recipient.id, content.event_ids)
        log.info("instant_alert", recipient_id=recipient.id, events=content.event_ids)
        return StageResult(detail=rendered.subject, counts={"emails": 1})

    # --- digests ----------------------------------------------------------------------------

    async def _digest(self, item_key: str, ctx: StageContext, mailer: Mailer) -> StageResult:
        due = Due.parse(item_key)
        now = ctx.now()
        weights = store.current(ctx.engine, ctx.settings).weights
        with Session(ctx.engine) as session:
            recipient = session.get(Recipient, due.recipient_id)
            if recipient is None or recipient.status is not RecipientStatus.ACTIVE:
                return StageResult(detail="recipient no longer active")
            if _slot_used(session, due.recipient_id, due.slot):
                return StageResult(detail="already sent")
            if due.first:
                kind: DigestKind = "first"
                since = now - timedelta(days=ctx.settings.baseline.catch_up_days)
            else:
                kind = digest_kind(recipient)
                slot = latest_slot(recipient, now)
                slot_at = slot.at if slot is not None else now
                since = window_start(session, recipient, slot_at)
            page_url, one_click = mailer.unsubscribe_urls(recipient)
            content = build_digest(
                session,
                ctx.settings,
                recipient,
                kind=kind,
                since=since,
                until=now,
                unsubscribe_url=page_url,
                weights=weights,
                links=link_maker(mailer, recipient),
            )
            session.expunge(recipient)

        return await self._send_digest(ctx, mailer, recipient, due, content, one_click)

    async def _send_digest(
        self,
        ctx: StageContext,
        mailer: Mailer,
        recipient: Recipient,
        due: Due,
        content: DigestContent,
        one_click: str,
    ) -> StageResult:
        assert recipient.id is not None
        empty = content.total == 0 and not content.already_sent
        rendered = render_digest(content)
        try:
            # The first digest always goes out, so a new recipient knows alerts work.
            if empty and not recipient.send_empty and not due.first:
                mailer.record(
                    ctx.engine,
                    recipient.id,
                    kind=EmailKind.DIGEST,
                    subject=rendered.subject,
                    slot=due.slot,
                    is_first_digest=due.first,
                    status=EmailStatus.SKIPPED,
                )
                result = StageResult(detail="nothing to send", counts={"skipped": 1})
            else:
                await mailer.deliver(
                    ctx.engine,
                    recipient,
                    rendered,
                    kind=EmailKind.DIGEST,
                    slot=due.slot,
                    is_first_digest=due.first,
                    event_ids=content.event_ids,
                    unsubscribe_url=one_click,
                )
                result = StageResult(detail=rendered.subject, counts={"emails": 1})
        except IntegrityError:
            return StageResult(detail="already sent")
        with Session(ctx.engine) as session:
            # Held events listed in a digest are delivered; stop holding them.
            instant.release(session, recipient.id, content.event_ids)
            if due.first:
                row = session.get(Recipient, recipient.id)
                if row is not None:
                    row.first_digest_pending = False
                    session.add(row)
                    session.commit()
        log.info("digest", recipient_id=recipient.id, slot=due.slot, detail=result.detail)
        return result


def sample_items(date_label: str = "") -> list[EventItem]:
    """Example events for a test digest when there are no real ones yet."""
    return [
        EventItem(
            event_id=0,
            competitor="Example Co",
            event_type=EventType.FEATURE,
            title="Launched Stripe Connect integration (example)",
            summary="An example event: Example Co added a Stripe Connect integration so "
            "marketplaces can split payouts between sellers.",
            date_label=date_label,
            url="https://example.com/changelog",
            source_name="Changelog",
            evidence_quote="New: Stripe Connect integration lets marketplaces split payouts.",
        ),
        EventItem(
            event_id=0,
            competitor="Example Co",
            event_type=EventType.PRICING,
            title="Raised Pro plan to $39 a month (example)",
            summary="An example event: the Pro plan now costs $39 a month, up from $29.",
            date_label=date_label,
            url="https://example.com/pricing",
            source_name="Pricing",
            evidence_quote="Pro: $39 per user per month, billed annually",
        ),
    ]
