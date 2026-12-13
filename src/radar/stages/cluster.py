"""Cluster stage, interim version 0: one event per classified change, no merging.

Build step 6 replaces this with the real stage (embeddings, entity match, serial per
competitor). Until then every candidate event becomes its own `event` with one
`event_source`, so digests have events to list. Version 0 never touches a candidate that
already has an event, so the step-6 stage picks up only new candidates.
"""

from __future__ import annotations

import structlog
from sqlmodel import Session, col, select

from radar.db.models import CandidateEvent, Change, Event, EventSource, FeedItem, Run, Source
from radar.enums import SourceLabel
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

OFFICIAL = 1.0
PRESS = 0.8
AGGREGATOR = 0.6


def credibility(source: Source) -> float:
    """Official for the competitor's own sources; Google News results are aggregators
    until step 7 tells known publishers (press) apart."""
    return AGGREGATOR if source.label is SourceLabel.NEWS_SEARCH else OFFICIAL


class ClusterStage:
    name = "cluster"
    version = "0"
    needs_llm = False
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        done = select(EventSource.change_id).where(col(EventSource.change_id).is_not(None))
        ids = session.exec(
            select(CandidateEvent.id)
            .where(col(CandidateEvent.change_id).not_in(done))
            .order_by(col(CandidateEvent.id))
        ).all()
        return [f"candidate:{i}" for i in ids]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        candidate_id = int(item_key.partition(":")[2])
        with Session(ctx.engine) as session:
            candidate = session.get(CandidateEvent, candidate_id)
            if candidate is None:
                return StageResult(detail="candidate no longer exists")
            already = session.exec(
                select(EventSource.id).where(EventSource.change_id == candidate.change_id)
            ).first()
            if already is not None:
                return StageResult(detail="already has an event")
            change = session.get(Change, candidate.change_id)
            assert change is not None
            source = session.get(Source, change.source_id)
            assert source is not None
            item = session.get(FeedItem, change.feed_item_id) if change.feed_item_id else None
            cred = credibility(source)
            now = ctx.now()
            event = Event(
                competitor_id=source.competitor_id,
                event_type=candidate.event_type,
                title=candidate.title,
                summary=candidate.summary,
                entities_json=candidate.entities_json,
                credibility=cred,
                first_seen_at=change.detected_at,
                updated_at=now,
                catch_up=change.catch_up,
            )
            session.add(event)
            session.flush()
            assert event.id is not None
            session.add(
                EventSource(
                    event_id=event.id,
                    change_id=change.id,
                    url=(item.url if item is not None and item.url else source.url),
                    source_kind=source.kind,
                    credibility=cred,
                    evidence_quote=candidate.evidence_quote,
                    added_at=now,
                )
            )
            session.commit()
        return StageResult(detail="new event", counts={"events": 1})
