"""Classify stage: one LLM call per change gives its type, title, summary, entities and an
evidence quote (ARCHITECTURE.md, "LLM layer").

- Input: the change's added and removed text with the competitor and source for context,
  wrapped in <source> tags that the prompt says are data, not instructions.
- The evidence check runs in code: the quote must be in the change's text, or the change
  is dropped as `no_evidence`. A quote found on the other side corrects `evidence_side`.
- Outcomes are written on the change, so a change is classified once: `event` (with a
  `candidate_event` row), `noise`, `no_evidence` or `refused`. An incomplete answer raises,
  so the runner retries it and a later run tries again.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

import structlog
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from radar.db.models import CandidateEvent, Change, Competitor, FeedItem, Run, Source
from radar.enums import ChangeOutcome, EventType, EvidenceSide, SourceKind
from radar.llm.client import LLMRefusal, Tier
from radar.llm.evidence import quote_found
from radar.llm.prompts import load_prompt
from radar.llm.schemas import ChangeClassification
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

PROMPT_ID = "classify.v1"
MAX_PART_CHARS = 8000
MAX_TITLE_CHARS = 120
MAX_SUMMARY_CHARS = 600
MAX_ENTITIES = 20


@dataclass(frozen=True)
class _Loaded:
    change: Change
    source: Source
    competitor: Competitor
    feed_item: FeedItem | None


class ClassifyStage:
    name = "classify"
    version = "1"
    needs_llm = True
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        ids = session.exec(
            select(Change.id)
            .where(Change.outcome == ChangeOutcome.PENDING)
            .order_by(col(Change.id))
        ).all()
        return [f"change:{i}" for i in ids]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        if ctx.llm is None:
            raise RuntimeError("classify needs an LLM client")
        change_id = int(item_key.partition(":")[2])
        with Session(ctx.engine) as session:
            loaded = _load(session, change_id)
        if loaded is None:
            return StageResult(detail="change no longer exists")
        if loaded.change.outcome != ChangeOutcome.PENDING:
            return StageResult(detail=f"already {loaded.change.outcome.value}")

        try:
            result = await ctx.llm.parse(
                tier=Tier.SMALL,
                prompt=load_prompt(PROMPT_ID),
                input=build_input(loaded),
                schema=ChangeClassification,
                stage=self.name,
            )
        except LLMRefusal as exc:
            log.warning("classify_refused", change_id=change_id, error=str(exc))
            _set_outcome(ctx, change_id, ChangeOutcome.REFUSED)
            return StageResult(detail="refused", counts={"refused": 1})

        if result.event_type == "noise":
            _set_outcome(ctx, change_id, ChangeOutcome.NOISE)
            return StageResult(detail="noise", counts={"noise": 1})

        side = check_evidence(loaded.change, result)
        if side is None:
            log.info(
                "evidence_not_found",
                change_id=change_id,
                quote=result.evidence_quote[:300],
                event_type=result.event_type,
            )
            _set_outcome(ctx, change_id, ChangeOutcome.NO_EVIDENCE)
            return StageResult(detail="evidence not found", counts={"no_evidence": 1})

        return _save(ctx, loaded.change, result, side)


def _load(session: Session, change_id: int) -> _Loaded | None:
    change = session.get(Change, change_id)
    if change is None:
        return None
    source = session.get(Source, change.source_id)
    assert source is not None
    competitor = session.get(Competitor, source.competitor_id)
    assert competitor is not None
    feed_item = session.get(FeedItem, change.feed_item_id) if change.feed_item_id else None
    return _Loaded(change, source, competitor, feed_item)


def _part(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_PART_CHARS:
        text = text[:MAX_PART_CHARS] + "\n[truncated]"
    # The text must not be able to close the data wrapper.
    return text.replace("</source", "&lt;/source").replace("<source", "&lt;source")


def build_input(loaded: _Loaded) -> str:
    change, source, competitor = loaded.change, loaded.source, loaded.competitor
    lines = [
        f"Competitor: {competitor.name} ({competitor.domain})",
        f"Source: {source.label.value} ({source.kind.value}) {source.url}",
    ]
    if loaded.feed_item is not None:
        item = loaded.feed_item
        lines.append("Change: a new item in the source's feed")
        if item.published_at is not None:
            lines.append(f"Published: {item.published_at.date().isoformat()}")
        if item.publisher:
            lines.append(f"Publisher: {item.publisher}")
        url = item.url or source.url
    elif source.kind is SourceKind.JOBS:
        lines.append(
            "Change: roles opened (ADDED) or closed (REMOVED) on the competitor's job board "
            "since the last check"
        )
        url = source.url
    elif source.kind is SourceKind.PRICING:
        lines.append(
            "Change: the pricing page changed since the last check; plans and prices now "
            "(ADDED) and before (REMOVED)"
        )
        url = source.url
    else:
        lines.append("Change: the page's text changed since the last check")
        url = source.url
    lines.append(f"Detected: {change.detected_at.date().isoformat()}")
    body = (
        f"ADDED:\n{_part(change.added_text) or '(nothing)'}\n\n"
        f"REMOVED:\n{_part(change.removed_text) or '(nothing)'}"
    )
    url_attr = url.replace('"', "%22")
    lines.append(f'<source url="{url_attr}">\n{body}\n</source>')
    return "\n".join(lines)


def check_evidence(change: Change, result: ChangeClassification) -> EvidenceSide | None:
    """The side the quote was found on (the claimed side first), or None if neither."""
    claimed = EvidenceSide(result.evidence_side)
    texts = {EvidenceSide.ADDED: change.added_text, EvidenceSide.REMOVED: change.removed_text}
    other = EvidenceSide.REMOVED if claimed == EvidenceSide.ADDED else EvidenceSide.ADDED
    for side in (claimed, other):
        if quote_found(result.evidence_quote, texts[side]):
            return side
    return None


def _effective_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def _entities_json(result: ChangeClassification) -> str:
    data = {
        name: sorted({v.strip() for v in values if v.strip()})[:MAX_ENTITIES]
        for name, values in result.entities.model_dump().items()
    }
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _save(
    ctx: StageContext, change: Change, result: ChangeClassification, side: EvidenceSide
) -> StageResult:
    assert change.id is not None
    with Session(ctx.engine) as session:
        session.add(
            CandidateEvent(
                change_id=change.id,
                event_type=EventType(result.event_type),
                title=_clip(result.title, MAX_TITLE_CHARS),
                summary=_clip(result.summary, MAX_SUMMARY_CHARS),
                entities_json=_entities_json(result),
                evidence_quote=" ".join(result.evidence_quote.split()),
                evidence_side=side,
                effective_date=_effective_date(result.effective_date),
                prompt_version=PROMPT_ID,
                created_at=ctx.now(),
            )
        )
        row = session.get(Change, change.id)
        assert row is not None
        row.outcome = ChangeOutcome.EVENT
        session.add(row)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            return StageResult(detail="already classified")
    return StageResult(detail=result.event_type, counts={"events": 1})


def _set_outcome(ctx: StageContext, change_id: int, outcome: ChangeOutcome) -> None:
    with Session(ctx.engine) as session:
        row = session.get(Change, change_id)
        if row is not None:
            row.outcome = outcome
            session.add(row)
            session.commit()
