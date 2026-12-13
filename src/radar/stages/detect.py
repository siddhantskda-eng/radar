"""Detect stage: turn new snapshots and feed items into `change` rows. No LLM.

- Page and pricing sources: each snapshot after a source's first one is compared with the
  snapshot before it. Volatile tokens are masked, blocks are diffed, and the cosmetic
  filter drops moves, typo fixes and date or counter updates. What remains is a change
  with its added and removed text.
- Feed and news sources: every feed item that is not baseline is a change, its text being
  the title and the item's text. Catch-up items become catch-up changes (digest only).
- Re-running is safe: each snapshot and feed item yields at most one change (unique
  indexes), and the runner skips items already done.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from radar.db.models import Change, FeedItem, Run, Snapshot, Source
from radar.detect.diff import Detection, detect
from radar.detect.normalize import compile_patterns, to_blocks
from radar.enums import SourceKind
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

SNAPSHOT = "snapshot"
FEED_ITEM = "feed_item"


@dataclass(frozen=True)
class _Snapshots:
    source: Source
    before: Snapshot
    after: Snapshot


class DetectStage:
    name = "detect"
    version = "1"
    needs_llm = False
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        # Every snapshot except each source's first (the baseline) has a predecessor to diff.
        snapshots = session.exec(
            select(Snapshot.id, Snapshot.source_id).order_by(
                col(Snapshot.source_id), col(Snapshot.fetched_at)
            )
        ).all()
        keys: list[str] = []
        previous_source: int | None = None
        for snapshot_id, source_id in snapshots:
            if source_id == previous_source:
                keys.append(f"{SNAPSHOT}:{snapshot_id}")
            previous_source = source_id

        items = session.exec(
            select(FeedItem.id)
            .where(col(FeedItem.is_baseline).is_(False))
            .order_by(col(FeedItem.id))
        ).all()
        keys.extend(f"{FEED_ITEM}:{item_id}" for item_id in items)
        return keys

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        kind, _, raw_id = item_key.partition(":")
        if kind == SNAPSHOT:
            return self._snapshot(ctx, int(raw_id))
        if kind == FEED_ITEM:
            return self._feed_item(ctx, int(raw_id))
        raise ValueError(f"unknown detect item {item_key!r}")

    # --- pages ------------------------------------------------------------------------------

    def _snapshot(self, ctx: StageContext, snapshot_id: int) -> StageResult:
        with Session(ctx.engine) as session:
            pair = self._load_pair(session, snapshot_id)
            if pair is None:
                return StageResult(detail="snapshot or its predecessor no longer exists")
            before_text = _read(ctx.settings.data_dir, pair.before.text_path)
            after_text = _read(ctx.settings.data_dir, pair.after.text_path)
            if before_text is None or after_text is None:
                return StageResult(detail="snapshot text purged")

            detection = self._compare(ctx, pair.source, before_text, after_text)
            if not detection.changed:
                return StageResult(counts={detection.outcome.value: 1})

            diff = detection.diff
            change = Change(
                source_id=pair.source.id,  # type: ignore[arg-type]
                before_snapshot_id=pair.before.id,
                after_snapshot_id=pair.after.id,
                added_text=diff.added_text,
                removed_text=diff.removed_text,
                size=diff.size,
                detected_at=ctx.now(),
            )
            return self._save(session, change, pair.source, counts={"changes": 1})

    def _load_pair(self, session: Session, snapshot_id: int) -> _Snapshots | None:
        after = session.get(Snapshot, snapshot_id)
        if after is None:
            return None
        before = session.exec(
            select(Snapshot)
            .where(Snapshot.source_id == after.source_id, Snapshot.fetched_at < after.fetched_at)
            .order_by(col(Snapshot.fetched_at).desc())
            .limit(1)
        ).first()
        source = session.get(Source, after.source_id)
        if before is None or source is None:
            return None
        return _Snapshots(source=source, before=before, after=after)

    def _compare(self, ctx: StageContext, source: Source, before: str, after: str) -> Detection:
        extra = compile_patterns(ctx.settings.detect.ignore_patterns)
        # Pricing pages keep counters: "up to 1,000 users" there is a plan limit.
        counters = source.kind is not SourceKind.PRICING
        return detect(
            to_blocks(before, extra, counters=counters),
            to_blocks(after, extra, counters=counters),
            min_chars=ctx.settings.detect.min_chars,
        )

    # --- feeds ------------------------------------------------------------------------------

    def _feed_item(self, ctx: StageContext, item_id: int) -> StageResult:
        with Session(ctx.engine) as session:
            item = session.get(FeedItem, item_id)
            if item is None:
                return StageResult(detail="feed item no longer exists")
            source = session.get(Source, item.source_id)
            if source is None:
                return StageResult(detail="source no longer exists")
            body = _read(ctx.settings.data_dir, item.text_path) if item.text_path else None
            text = "\n".join(part for part in (item.title.strip(), (body or "").strip()) if part)
            change = Change(
                source_id=item.source_id,
                feed_item_id=item.id,
                added_text=text,
                size=len(text),
                catch_up=item.is_catch_up,
                detected_at=ctx.now(),
            )
            counts = {"catch_up": 1} if item.is_catch_up else {"changes": 1}
            return self._save(session, change, source, counts=counts)

    # --- shared -----------------------------------------------------------------------------

    def _save(
        self, session: Session, change: Change, source: Source, *, counts: dict[str, int]
    ) -> StageResult:
        session.add(change)
        # Catch-up items were already published before Radar watched the source; they are
        # not "a change Radar saw", so they do not move the source's last-change time.
        if not change.catch_up:
            source.last_change_at = change.detected_at
            session.add(source)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()  # already recorded by an earlier, interrupted run
            return StageResult(detail="change already recorded")
        return StageResult(counts=counts)


def _read(data_dir: Path, relative: str) -> str | None:
    path = data_dir / relative
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.warning("snapshot_text_missing", path=str(path))
        return None
