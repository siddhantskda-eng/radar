"""Instant alerts (ARCHITECTURE.md, "Instant path"), run by the notify stage.

1. Eligible: score at least the recipient's threshold, type weight above 0, not catch-up,
   first seen within `alerts.instant_max_age_hours`, not flagged noise, not muted, and
   never emailed to this recipient (instantly or in a digest).
2. Daily cap per recipient, counted in events per local day. Overflow waits for the next
   digest; if the recipient's digest is off, overflow is held (`held_event`) and goes
   first in the next local day's alerts, oldest first, ignoring the age limit.
3. Up to 3 events per email. Each event's text is an `EmailSummary` from the model
   (balanced tier, else small), stored on the event until it changes; without a model, or
   when the budget is spent, the event's own summary and reason are used.
4. The email that reaches the cap says so.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import structlog
from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar.db.models import Competitor, EmailEvent, EmailSend, Event, HeldEvent, Mute, Recipient
from radar.enums import DigestFrequency, EmailKind, EventType, RecipientStatus
from radar.llm.client import LLM, LLMError, Tier
from radar.llm.prompts import load_prompt
from radar.llm.schemas import EmailSummary
from radar.settings import Settings

log = structlog.get_logger(__name__)

PER_EMAIL = 3
SUMMARY_PROMPT = "email_summary.v1"


def muted(event: Event, mutes: list[Mute]) -> bool:
    """A mute matches when every field it sets matches: competitor, type, keyword."""
    text = f"{event.title} {event.summary}".lower()
    for m in mutes:
        if m.keyword and m.keyword.lower() not in text:
            continue
        if m.competitor_id is not None and m.competitor_id != event.competitor_id:
            continue
        if m.event_type is not None and m.event_type != event.event_type:
            continue
        return True
    return False


def local_midnight(recipient: Recipient, now: datetime) -> datetime:
    tz = ZoneInfo(recipient.timezone)
    day = now.astimezone(tz).date()
    return datetime.combine(day, time(0, 0), tz).astimezone(now.tzinfo)


def sent_today(session: Session, recipient: Recipient, now: datetime) -> int:
    """Events emailed instantly to this recipient since local midnight."""
    rows = session.exec(
        select(EmailEvent.event_id)
        .join(EmailSend, col(EmailSend.id) == EmailEvent.email_send_id)
        .where(
            EmailEvent.recipient_id == recipient.id,
            EmailEvent.kind == EmailKind.INSTANT,
            EmailSend.sent_at >= local_midnight(recipient, now),
        )
    ).all()
    return len(rows)


@dataclass(frozen=True)
class Plan:
    recipient_id: int
    batches: list[list[int]]  # event ids, up to 3 per email, in sending order
    hold: list[int]  # over the cap with the digest off: held for tomorrow


def _emailed(session: Session, recipient_id: int) -> set[int]:
    return set(
        session.exec(select(EmailEvent.event_id).where(EmailEvent.recipient_id == recipient_id))
    )


def plan(
    session: Session,
    settings: Settings,
    recipient: Recipient,
    now: datetime,
    weights: Mapping[EventType, int],
) -> Plan:
    assert recipient.id is not None
    empty = Plan(recipient.id, [], [])
    if recipient.status is not RecipientStatus.ACTIVE or not recipient.instant_on:
        return empty
    emailed = _emailed(session, recipient.id)
    held_rows = session.exec(
        select(HeldEvent)
        .where(HeldEvent.recipient_id == recipient.id)
        .order_by(col(HeldEvent.held_at))
    ).all()
    held_ids = {h.event_id for h in held_rows}
    midnight = local_midnight(recipient, now)
    # Held events wait for the next local day.
    due_held = [h.event_id for h in held_rows if h.held_at < midnight and h.event_id not in emailed]

    mutes = list(session.exec(select(Mute).where(Mute.recipient_id == recipient.id)).all())
    max_age = now - timedelta(hours=settings.alerts.instant_max_age_hours)
    candidates = session.exec(
        select(Event)
        .where(
            col(Event.score) >= recipient.instant_threshold,
            col(Event.catch_up).is_(False),
            col(Event.noise_flag).is_(False),
            Event.first_seen_at >= max_age,
        )
        .order_by(col(Event.first_seen_at), col(Event.id))
    ).all()
    fresh = [
        e.id
        for e in candidates
        if e.id is not None
        and e.id not in emailed
        and e.id not in held_ids
        and weights.get(e.event_type, 0) > 0
        and not muted(e, mutes)
    ]
    queue = due_held + fresh
    room = max(recipient.daily_cap - sent_today(session, recipient, now), 0)
    send, overflow = queue[:room], queue[room:]
    hold: list[int] = []
    if recipient.digest_frequency is DigestFrequency.OFF:
        hold = [i for i in overflow if i not in held_ids]
    batches = [send[i : i + PER_EMAIL] for i in range(0, len(send), PER_EMAIL)]
    return Plan(recipient.id, batches, hold)


def hold(session: Session, recipient_id: int, event_ids: list[int], now: datetime) -> int:
    known = set(
        session.exec(
            select(HeldEvent.event_id).where(
                HeldEvent.recipient_id == recipient_id, col(HeldEvent.event_id).in_(event_ids)
            )
        )
    )
    new = [i for i in event_ids if i not in known]
    for event_id in new:
        session.add(HeldEvent(recipient_id=recipient_id, event_id=event_id, held_at=now))
    session.commit()
    return len(new)


def release(session: Session, recipient_id: int, event_ids: list[int]) -> None:
    for row in session.exec(
        select(HeldEvent).where(
            HeldEvent.recipient_id == recipient_id, col(HeldEvent.event_id).in_(event_ids)
        )
    ).all():
        session.delete(row)
    session.commit()


def cap_notice(recipient: Recipient) -> str:
    later = (
        "Further updates will arrive with tomorrow's alerts."
        if recipient.digest_frequency is DigestFrequency.OFF
        else "Further updates will be in your next digest."
    )
    return f"You've reached today's limit of {recipient.daily_cap} instant alerts. {later}"


async def email_texts(
    engine: Engine, llm: LLM | None, events: list[tuple[Event, Competitor]]
) -> dict[int, tuple[str, str | None]]:
    """Summary and "why it matters" per event for the email: the stored EmailSummary if it
    is for the event's current version, else a new one, else the event's own fields."""
    out: dict[int, tuple[str, str | None]] = {}
    for event, competitor in events:
        assert event.id is not None
        version = event.updated_at.isoformat()
        cached = json.loads(event.email_summary_json) if event.email_summary_json else None
        if cached and cached.get("for") == version:
            out[event.id] = (cached["summary"], cached["why_it_matters"] or event.reason)
            continue
        out[event.id] = (event.summary, event.reason)
        if llm is None:
            continue
        tier = Tier.BALANCED if llm.settings.models.balanced else Tier.SMALL
        body = (
            f"Competitor: {competitor.name}\nType: {event.event_type.value}\n"
            f"Title: {event.title}\nSummary: {event.summary}\n"
            f"Entities: {event.entities_json}\nWhy it matters: {event.reason or ''}"
        )
        text = "<event>\n" + body.replace("<", "&lt;") + "\n</event>"
        try:
            result = await llm.parse(
                tier=tier,
                prompt=load_prompt(SUMMARY_PROMPT),
                input=text,
                schema=EmailSummary,
                stage="notify",
            )
        except LLMError as exc:  # includes BudgetExceeded: the alert still goes out
            log.info("email_summary_fallback", event_id=event.id, error=str(exc))
            continue
        summary = " ".join(result.summary.split())
        why = " ".join(result.why_it_matters.split()) or event.reason
        out[event.id] = (summary, why)
        with Session(engine) as session:
            row = session.get(Event, event.id)
            if row is not None:
                row.email_summary_json = json.dumps(
                    {"for": version, "summary": summary, "why_it_matters": why,
                     "headline": result.headline},
                    sort_keys=True,
                )  # fmt: skip
                session.add(row)
                session.commit()
    return out
