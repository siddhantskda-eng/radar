"""Score stage: how much each event matters to the user (ARCHITECTURE.md, "Relevance
scoring").

    raw   = type_weight/3 * scoring.type + overlap * scoring.overlap
          + credibility * scoring.credibility + priority * scoring.priority
          + novelty * scoring.novelty
    score = min(100, round(100 * raw * feedback_factor))

- `type_weight` (0 to 3) comes from the current profile version; `overlap` and the
  one-line `reason` from the `Relevance` structured output, comparing the event to
  profile.md; `priority` is high 1.0, normal 0.6, low 0.3; `novelty` is 1.0 unless another
  event of the same type for the competitor was first seen in the 30 days before this one.
- `feedback_factor` is 1.0 until feedback tuning (P1).
- Scope: events first seen or updated in the last `scoring.rescore_days`, not scored yet,
  updated since they were scored (a merge), or scored against an older profile version.
"""

from __future__ import annotations

import json
from datetime import timedelta

import structlog
from sqlalchemy import and_, or_
from sqlmodel import Session, col, select

from radar.db.models import Competitor, Event, EventSource, Run
from radar.enums import Priority
from radar.llm.client import Tier
from radar.llm.prompts import Prompt, load_prompt
from radar.llm.schemas import Relevance
from radar.profile import store
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

PROMPT_ID = "relevance.v1"
PRIORITY = {Priority.HIGH: 1.0, Priority.NORMAL: 0.6, Priority.LOW: 0.3}
NOVELTY_DAYS = 30
MAX_REASON_CHARS = 200
MAX_QUOTES = 3


def relevance_prompt(profile_text: str) -> Prompt:
    """Instructions, then the profile: identical across a run's calls, so they cache."""
    base = load_prompt(PROMPT_ID)
    return Prompt(base.id, f"{base.text}\n\n<profile>\n{profile_text.strip()}\n</profile>")


def _escape(text: str) -> str:
    return text.replace("<", "&lt;")


def event_input(session: Session, event: Event, competitor: Competitor) -> str:
    quotes = session.exec(
        select(EventSource.evidence_quote)
        .where(EventSource.event_id == event.id)
        .order_by(col(EventSource.credibility).desc())
        .limit(MAX_QUOTES)
    ).all()
    entities = {k: v for k, v in json.loads(event.entities_json or "{}").items() if v}
    lines = [
        f"Competitor: {competitor.name} ({competitor.domain})",
        f"Type: {event.event_type.value}",
        f"Title: {event.title}",
        f"Summary: {event.summary}",
    ]
    if entities:
        lines.append("Entities: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in entities.items()))
    lines += [f'Evidence: "{q}"' for q in quotes]
    return "<event>\n" + _escape("\n".join(lines)) + "\n</event>"


def novelty(session: Session, event: Event) -> float:
    other = session.exec(
        select(Event.id).where(
            Event.competitor_id == event.competitor_id,
            Event.event_type == event.event_type,
            Event.id != event.id,
            Event.first_seen_at >= event.first_seen_at - timedelta(days=NOVELTY_DAYS),
            Event.first_seen_at < event.first_seen_at,
        )
    ).first()
    return 0.5 if other is not None else 1.0


class ScoreStage:
    name = "score"
    version = "1"
    needs_llm = True
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        profile = store.current(ctx.engine, ctx.settings)
        cutoff = ctx.now() - timedelta(days=ctx.settings.scoring.rescore_days)
        events = session.exec(
            select(Event.id, Event.updated_at)
            .where(
                or_(
                    # Never scored: always, however old.
                    col(Event.score).is_(None),
                    col(Event.scored_at).is_(None),
                    # Rescoring (merge, profile or weights change): recent events only.
                    and_(
                        or_(col(Event.first_seen_at) >= cutoff, col(Event.updated_at) >= cutoff),
                        or_(
                            col(Event.scored_at) < col(Event.updated_at),
                            col(Event.profile_version_id).is_(None),
                            col(Event.profile_version_id) != profile.version_id,
                        ),
                    ),
                )
            )
            .order_by(col(Event.id))
        ).all()
        # The key changes with the profile version and each merge, so a rescore is new work.
        return [
            f"event:{eid}:p{profile.version_id}:u{int(updated.timestamp())}"
            for eid, updated in events
        ]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        llm = ctx.llm
        if llm is None:
            raise RuntimeError("score needs an LLM client")
        event_id = int(item_key.split(":")[1])
        profile = store.current(ctx.engine, ctx.settings)
        with Session(ctx.engine) as session:
            event = session.get(Event, event_id)
            if event is None:
                return StageResult(detail="event no longer exists")
            competitor = session.get(Competitor, event.competitor_id)
            assert competitor is not None
            text = event_input(session, event, competitor)
            fresh = novelty(session, event)

        relevance = await llm.parse(
            tier=Tier.SMALL,
            prompt=relevance_prompt(profile.text),
            input=text,
            schema=Relevance,
            stage=self.name,
        )
        w = ctx.settings.scoring
        overlap = min(max(relevance.overlap, 0.0), 1.0)
        weight = profile.weight(event.event_type)
        parts = {
            "type": weight / 3 * w.type,
            "overlap": overlap * w.overlap,
            "credibility": event.credibility * w.credibility,
            "priority": PRIORITY[competitor.priority] * w.priority,
            "novelty": fresh * w.novelty,
        }
        feedback_factor = 1.0
        score = min(100, max(0, round(100 * sum(parts.values()) * feedback_factor)))
        reason = " ".join(relevance.reason.split())[:MAX_REASON_CHARS]

        with Session(ctx.engine) as session:
            row = session.get(Event, event_id)
            if row is None:
                return StageResult(detail="event no longer exists")
            row.score = score
            row.reason = reason
            row.score_parts_json = json.dumps(
                {
                    "parts": {k: round(v, 4) for k, v in parts.items()},
                    "inputs": {
                        "type_weight": weight,
                        "overlap": overlap,
                        "credibility": event.credibility,
                        "priority": competitor.priority.value,
                        "novelty": fresh,
                        "feedback_factor": feedback_factor,
                    },
                    "matched_profile_terms": relevance.matched_profile_terms[:10],
                    "total": score,
                },
                sort_keys=True,
            )
            row.profile_version_id = profile.version_id
            row.scored_at = ctx.now()
            session.add(row)
            session.commit()
        return StageResult(detail=f"score {score}", counts={"scored": 1})
