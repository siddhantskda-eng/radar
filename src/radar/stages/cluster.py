"""Cluster stage: merge candidate events that describe the same thing into one event
(ARCHITECTURE.md, "Clustering and dedupe").

Candidates of one competitor are handled one at a time in `change.detected_at` order
(`serial_key`), so each sees the events created or merged by the ones before it, even in
the same run. Different competitors run concurrently.

For each candidate, against the competitor's events first seen within
`cluster.window_days` of the change:
- entity match: compatible types and a shared key entity (feature, partner or plan;
  normalized, rapidfuzz ratio >= 90);
- semantic match: cosine similarity of the `title + summary` embeddings at least
  `cluster.similarity`, or `cluster.similarity_with_entity` when an entity is shared
  (types ignored).
Either merges into the best-matching event; otherwise a new event is created. Without
`models.embedding` only entity matches merge.

Version 1 replaces the interim version 0 (one event per candidate). Candidates that
already have an event are never clustered again.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import timedelta

import numpy as np
import structlog
from rapidfuzz import fuzz
from sqlmodel import Session, col, select

from radar.db.models import CandidateEvent, Change, Event, EventSource, FeedItem, Run, Source
from radar.enums import EventType, SourceLabel
from radar.settings import ClusterConfig
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

OFFICIAL = 1.0
PRESS = 0.8
AGGREGATOR = 0.6
ENTITY_RATIO = 90
KEY_ENTITIES = ("features", "partners", "plans")


def credibility(source: Source) -> float:
    """Official for the competitor's own sources; Google News results are aggregators
    until step 7 tells known publishers (press) apart."""
    return AGGREGATOR if source.label is SourceLabel.NEWS_SEARCH else OFFICIAL


def normalize_entity(name: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", name.lower()).split())


def key_entities(entities_json: str) -> set[str]:
    data = json.loads(entities_json or "{}")
    names = {normalize_entity(str(v)) for k in KEY_ENTITIES for v in data.get(k, [])}
    return {n for n in names if n}


def shares_entity(a: set[str], b: set[str]) -> bool:
    return any(x == y or fuzz.ratio(x, y) >= ENTITY_RATIO for x in a for y in b)


def compatible(a: EventType, b: EventType, config: ClusterConfig) -> bool:
    return a == b or (a in config.compatible_types and b in config.compatible_types)


def to_blob(vector: list[float]) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


def merged_entities(a_json: str, b_json: str) -> str:
    a, b = json.loads(a_json or "{}"), json.loads(b_json or "{}")
    keys = sorted(set(a) | set(b))
    out = {k: sorted({*a.get(k, []), *b.get(k, [])}) for k in keys}
    return json.dumps(out, sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True)
class Match:
    event_id: int
    similarity: float | None
    entity: bool

    @property
    def strength(self) -> float:
        return (self.similarity or 0.0) + (0.05 if self.entity else 0.0)


def best_match(
    *,
    event_type: EventType,
    entities: set[str],
    vector: np.ndarray | None,
    events: list[Event],
    config: ClusterConfig,
) -> Match | None:
    best: Match | None = None
    for ev in events:
        assert ev.id is not None
        entity = shares_entity(entities, key_entities(ev.entities_json))
        sim = (
            cosine(vector, from_blob(ev.embedding))
            if vector is not None and ev.embedding is not None
            else None
        )
        merges = (
            (entity and compatible(event_type, ev.event_type, config))
            or (sim is not None and sim >= config.similarity)
            or (entity and sim is not None and sim >= config.similarity_with_entity)
        )
        if merges:
            match = Match(ev.id, sim, entity)
            if best is None or match.strength > best.strength:
                best = match
    return best


class ClusterStage:
    name = "cluster"
    version = "1"
    needs_llm = True  # embeddings
    needs_mailer = False

    def __init__(self) -> None:
        self._competitor: dict[str, int] = {}

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        rows = session.exec(
            select(CandidateEvent.id, Source.competitor_id)
            .join(Change, col(Change.id) == CandidateEvent.change_id)
            .join(Source, col(Source.id) == Change.source_id)
            .where(col(CandidateEvent.event_id).is_(None))
            .order_by(col(Change.detected_at), col(CandidateEvent.id))
        ).all()
        self._competitor = {f"candidate:{cid}": comp for cid, comp in rows}
        return list(self._competitor)

    def serial_key(self, item_key: str) -> str:
        return f"competitor:{self._competitor.get(item_key, 0)}"

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        llm = ctx.llm
        if llm is None:
            raise RuntimeError("cluster needs an LLM client for embeddings")
        candidate_id = int(item_key.partition(":")[2])
        config = ctx.settings.cluster
        with Session(ctx.engine) as session:
            candidate = session.get(CandidateEvent, candidate_id)
            if candidate is None:
                return StageResult(detail="candidate no longer exists")
            if candidate.event_id is not None:
                return StageResult(detail="already has an event")
            change = session.get(Change, candidate.change_id)
            assert change is not None
            source = session.get(Source, change.source_id)
            assert source is not None
            item = session.get(FeedItem, change.feed_item_id) if change.feed_item_id else None
            window = timedelta(days=config.window_days)
            events = list(
                session.exec(
                    select(Event).where(
                        Event.competitor_id == source.competitor_id,
                        Event.first_seen_at >= change.detected_at - window,
                        Event.first_seen_at <= change.detected_at + window,
                    )
                ).all()
            )

            vector: np.ndarray | None = None
            if llm.can_embed:
                missing = [e for e in events if e.embedding is None]
                texts = [f"{candidate.title}\n{candidate.summary}"]
                texts += [f"{e.title}\n{e.summary}" for e in missing]
                vectors = await llm.embed(texts, stage=self.name)
                vector = np.asarray(vectors[0], dtype=np.float32)
                for ev, vec in zip(missing, vectors[1:], strict=True):
                    ev.embedding = to_blob(vec)  # events from before embeddings were set up
                    session.add(ev)

            match = best_match(
                event_type=candidate.event_type,
                entities=key_entities(candidate.entities_json),
                vector=vector,
                events=events,
                config=config,
            )
            cred = credibility(source)
            url = item.url if item is not None and item.url else source.url
            now = ctx.now()
            if match is None:
                event = Event(
                    competitor_id=source.competitor_id,
                    event_type=candidate.event_type,
                    title=candidate.title,
                    summary=candidate.summary,
                    entities_json=candidate.entities_json,
                    embedding=to_blob(vector.tolist()) if vector is not None else None,
                    credibility=cred,
                    first_seen_at=change.detected_at,
                    updated_at=now,
                    catch_up=change.catch_up,
                )
                session.add(event)
                session.flush()
                detail, counts = "new event", {"new": 1}
            else:
                event = next(e for e in events if e.id == match.event_id)
                if cred >= OFFICIAL > event.credibility:
                    # The first official source describes the event better than coverage.
                    event.event_type = candidate.event_type
                    event.title, event.summary = candidate.title, candidate.summary
                event.credibility = max(event.credibility, cred)
                event.first_seen_at = min(event.first_seen_at, change.detected_at)
                event.entities_json = merged_entities(event.entities_json, candidate.entities_json)
                event.catch_up = event.catch_up and change.catch_up
                event.updated_at = now  # rescored by the score stage
                session.add(event)
                detail, counts = f"merged into event {event.id}", {"merged": 1}
                log.info("cluster_merge", event_id=event.id, candidate_id=candidate_id,
                         similarity=match.similarity, entity=match.entity)  # fmt: skip

            assert event.id is not None
            same_url = (EventSource.event_id == event.id) & (EventSource.url == url)
            known = session.exec(select(EventSource.id).where(same_url)).first()
            if known is None:
                session.add(
                    EventSource(
                        event_id=event.id,
                        change_id=change.id,
                        url=url,
                        source_kind=source.kind,
                        credibility=cred,
                        evidence_quote=candidate.evidence_quote,
                        added_at=now,
                    )
                )
            candidate.event_id = event.id
            session.add(candidate)
            session.commit()
        return StageResult(detail=detail, counts=counts)
