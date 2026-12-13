"""Detect stage: turn new snapshots, feed items and job roles into `change` rows.

- Page and pricing sources: each snapshot after a source's first one is compared with the
  snapshot before it. Volatile tokens are masked, blocks are diffed, and the cosmetic
  filter drops moves, typo fixes and date or counter updates. What remains is a change
  with its added and removed text.
- Pricing sources whose text changed beyond that filter, when a model is configured: the
  small model extracts a `PricingTable` from each snapshot (stored on it, so a snapshot is
  extracted once; the first extraction is the baseline), and `detect/pricing.py` compares
  the normalized tables. Only a plan added or removed, or a changed price, currency,
  period or limit, is a change; its text is one generated line per plan. Without a model,
  or if a table comes back empty, the text diff is used. When the budget is spent, the item
  waits for the next run with budget (the stage's other items go on).
- Feed and news sources: every feed item that is not baseline is a change, its text being
  the title and the item's text. Catch-up items become catch-up changes (digest only).
- Job boards: new roles (not baseline) and closed roles are summarized into one change
  per competitor per run, as generated lines that evidence quotes are checked against,
  with a note for a hiring spike (3+ new roles in one team) or a role in a new country.
- Re-running is safe: each snapshot and feed item yields at most one change (unique
  indexes), job roles record the change that reported them, and the runner skips items
  already done.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from radar.db.models import Change, FeedItem, JobRole, Run, Snapshot, Source
from radar.detect import pricing
from radar.detect.diff import Detection, detect
from radar.detect.normalize import compile_patterns, to_blocks
from radar.enums import SourceKind
from radar.llm.client import BudgetExceeded, LLMRefusal, Tier
from radar.llm.prompts import load_prompt
from radar.llm.schemas import PricingTable
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

SNAPSHOT = "snapshot"
FEED_ITEM = "feed_item"
JOBS = "jobs"
PRICING_PROMPT = "pricing.v1"
MAX_PRICING_CHARS = 12_000
SPIKE_ROLES = 3
MAX_LISTED_ROLES = 40


@dataclass(frozen=True)
class _Snapshots:
    source: Source
    before: Snapshot
    after: Snapshot


class DetectStage:
    name = "detect"
    version = "1"
    needs_llm = False
    uses_llm = True  # pricing extraction, when a model is configured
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
        keys.extend(f"{JOBS}:{cid}:{run.id}" for cid in _competitors_with_unreported_roles(session))
        return keys

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        kind, _, raw_id = item_key.partition(":")
        if kind == SNAPSHOT:
            return await self._snapshot(ctx, int(raw_id))
        if kind == FEED_ITEM:
            return self._feed_item(ctx, int(raw_id))
        if kind == JOBS:
            return self._jobs(ctx, int(raw_id.split(":")[0]))
        raise ValueError(f"unknown detect item {item_key!r}")

    # --- pages ------------------------------------------------------------------------------

    async def _snapshot(self, ctx: StageContext, snapshot_id: int) -> StageResult:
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
            if pair.source.kind is SourceKind.PRICING and ctx.llm is not None:
                try:
                    tables = await self._tables(ctx, session, pair, before_text, after_text)
                except BudgetExceeded as exc:
                    return StageResult(detail="pricing waits for budget", budget_deferred=str(exc))
                if tables is not None:
                    return self._pricing_change(session, pair, ctx, *tables)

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

    # --- pricing tables ---------------------------------------------------------------------

    async def _tables(
        self, ctx: StageContext, session: Session, pair: _Snapshots, before: str, after: str
    ) -> tuple[PricingTable, PricingTable] | None:
        """Both snapshots' tables (extracted once, stored on the snapshot), or None to fall
        back to the text diff: a refusal, or a table with no plans."""
        tables: list[PricingTable] = []
        for snapshot, text in ((pair.before, before), (pair.after, after)):
            if snapshot.pricing_json:
                table = pricing.from_json(snapshot.pricing_json)
            else:
                try:
                    table = await self._extract(ctx, pair.source, text)
                except LLMRefusal as exc:
                    log.warning("pricing_refused", snapshot_id=snapshot.id, error=str(exc))
                    return None
                snapshot.pricing_json = pricing.to_json(table)
                session.add(snapshot)
                session.commit()
            tables.append(table)
        if not tables[0].plans or not tables[1].plans:
            log.info("pricing_table_empty", source_id=pair.source.id)
            return None
        return tables[0], tables[1]

    async def _extract(self, ctx: StageContext, source: Source, text: str) -> PricingTable:
        assert ctx.llm is not None
        body = text.strip()[:MAX_PRICING_CHARS]
        body = body.replace("</source", "&lt;/source").replace("<source", "&lt;source")
        url = source.url.replace('"', "%22")
        return await ctx.llm.parse(
            tier=Tier.SMALL,
            prompt=load_prompt(PRICING_PROMPT),
            input=f'<source url="{url}">\n{body}\n</source>',
            schema=PricingTable,
            stage=self.name,
        )

    def _pricing_change(
        self,
        session: Session,
        pair: _Snapshots,
        ctx: StageContext,
        before: PricingTable,
        after: PricingTable,
    ) -> StageResult:
        diff = pricing.compare(pricing.normalize(before), pricing.normalize(after))
        if not diff.changed:
            return StageResult(counts={"pricing_unchanged": 1})
        added, removed = "\n".join(diff.added), "\n".join(diff.removed)
        change = Change(
            source_id=pair.source.id,  # type: ignore[arg-type]
            before_snapshot_id=pair.before.id,
            after_snapshot_id=pair.after.id,
            added_text=added,
            removed_text=removed,
            size=len(added) + len(removed),
            detected_at=ctx.now(),
        )
        return self._save(session, change, pair.source, counts={"changes": 1, "pricing_changes": 1})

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

    # --- job boards -------------------------------------------------------------------------

    def _jobs(self, ctx: StageContext, competitor_id: int) -> StageResult:
        with Session(ctx.engine) as session:
            rows = session.exec(
                select(JobRole, Source)
                .join(Source, col(Source.id) == JobRole.source_id)
                .where(Source.competitor_id == competitor_id)
                .order_by(col(JobRole.first_seen_at), col(JobRole.id))
            ).all()
            opened = [r for r, _ in rows if _opened_unreported(r)]
            closed = [r for r, _ in rows if _closed_unreported(r)]
            if not opened and not closed:
                return StageResult(detail="nothing new")
            first = (opened or closed)[0]
            source = next(s for r, s in rows if r.id == first.id)
            # Countries seen before this batch: a role in any other country is "new".
            batch = {r.id for r in opened}
            known = {_country(r.location) for r, _ in rows if r.id not in batch} - {None}
            added, removed = jobs_text(opened, closed, known)
            change = Change(
                source_id=source.id,  # type: ignore[arg-type]
                added_text=added,
                removed_text=removed,
                size=len(added) + len(removed),
                detected_at=ctx.now(),
            )
            session.add(change)
            session.flush()
            for role in opened:
                role.change_id = change.id
                session.add(role)
            for role in closed:
                role.closed_change_id = change.id
                session.add(role)
            source.last_change_at = change.detected_at
            session.add(source)
            session.commit()
        return StageResult(
            counts={"changes": 1, "roles_opened": len(opened), "roles_closed": len(closed)}
        )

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


def _opened_unreported(role: JobRole) -> bool:
    return not role.is_baseline and role.change_id is None and role.closed_at is None


def _closed_unreported(role: JobRole) -> bool:
    # A role opened and closed between two reports is never mentioned.
    reported_open = role.is_baseline or role.change_id is not None
    return role.closed_at is not None and role.closed_change_id is None and reported_open


def _competitors_with_unreported_roles(session: Session) -> list[int]:
    rows = session.exec(
        select(Source.competitor_id)
        .join(JobRole, col(JobRole.source_id) == Source.id)
        .where(
            or_(
                and_(
                    col(JobRole.is_baseline).is_(False),
                    col(JobRole.change_id).is_(None),
                    col(JobRole.closed_at).is_(None),
                ),
                and_(
                    col(JobRole.closed_at).is_not(None),
                    col(JobRole.closed_change_id).is_(None),
                    or_(col(JobRole.is_baseline).is_(True), col(JobRole.change_id).is_not(None)),
                ),
            )
        )
        .distinct()
        .order_by(col(Source.competitor_id))
    ).all()
    return list(rows)


def _country(location: str | None) -> str | None:
    """The last comma-separated part of a location ("Berlin, Germany" -> "germany"); None
    for remote or unknown locations."""
    if not location:
        return None
    part = location.split(",")[-1].strip().casefold()
    if not part or "remote" in part or part in ("anywhere", "worldwide", "multiple locations"):
        return None
    return part


def _role_line(role: JobRole) -> str:
    extra = ", ".join(x for x in (role.team, role.location) if x)
    return f"- {role.title}" + (f" ({extra})" if extra else "")


def jobs_text(
    opened: list[JobRole], closed: list[JobRole], known_countries: set[str | None]
) -> tuple[str, str]:
    """(added text, removed text) for one jobs change: lists of roles plus spike notes."""
    added: list[str] = []
    if opened:
        added.append(f"New roles ({len(opened)}):")
        added += [_role_line(r) for r in opened[:MAX_LISTED_ROLES]]
        if len(opened) > MAX_LISTED_ROLES:
            added.append(f"- and {len(opened) - MAX_LISTED_ROLES} more")
        teams = Counter(r.team for r in opened if r.team)
        for team, n in sorted(teams.items()):
            if n >= SPIKE_ROLES:
                added.append(f"Hiring spike: {n} new roles in {team}")
        new_places = {
            (r.location or "").split(",")[-1].strip()
            for r in opened
            if known_countries  # with no earlier roles, every country would be "new"
            and _country(r.location) is not None
            and _country(r.location) not in known_countries
        }
        for place in sorted(new_places):
            added.append(f"First role in a new country: {place}")
    removed: list[str] = []
    if closed:
        removed.append(f"Closed roles ({len(closed)}):")
        removed += [_role_line(r) for r in closed[:MAX_LISTED_ROLES]]
        if len(closed) > MAX_LISTED_ROLES:
            removed.append(f"- and {len(closed) - MAX_LISTED_ROLES} more")
    return "\n".join(added), "\n".join(removed)


def _read(data_dir: Path, relative: str) -> str | None:
    path = data_dir / relative
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        log.warning("snapshot_text_missing", path=str(path))
        return None
