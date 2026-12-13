"""Fetch stage: fetch due, approved sources and store what they hold.

- Page and pricing sources: a text snapshot when the main text changed.
- Feed and news sources: new items. On a source's first fetch (no `baseline_at`), items
  become the baseline: they never turn into events, except items published within
  `baseline.catch_up_days`, which are marked catch-up (digest only). News items are kept
  only when they mention the competitor's name or domain.
- Job boards: every open role. New roles are recorded (as the baseline on the first
  fetch), roles no longer listed are closed, and a listed closed role reopens.
- Health: success clears failures; 401/403/CAPTCHA/robots marks the source broken at once
  and retries it the next day; other failures mark it broken after 3 in a row.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import or_
from sqlmodel import Session, col, select

from radar.db.models import Competitor, FeedItem, JobRole, Run, Snapshot, Source
from radar.enums import CompetitorStatus, Priority, SourceKind, SourceStatus
from radar.sources import news
from radar.sources.base import FeedEntry, FetchContext, FetchResult, JobPosting
from radar.sources.registry import adapter_for
from radar.sources.text import content_hash, extract_main_text
from radar.sources.web.fetcher import FetchError, FetchErrorKind
from radar.stages.base import StageContext, StageResult

log = structlog.get_logger(__name__)

BROKEN_AFTER_FAILURES = 3
BLOCKED_RETRY = timedelta(hours=24)
SHORT_ITEM_TEXT = 400  # feed items with less text than this get their page fetched
MAX_ITEM_PAGES_PER_FETCH = 10
FETCHABLE = (SourceStatus.APPROVED, SourceStatus.BROKEN)


class FetchStage:
    name = "fetch"
    version = "1"
    needs_llm = False
    needs_mailer = False

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        params = ctx.params
        query = (
            select(Source.id)
            .join(Competitor, col(Competitor.id) == Source.competitor_id)
            .where(col(Source.status).in_(FETCHABLE))
        )
        if params.get("source_ids"):
            # "Run now" on chosen sources: fetch them whatever their schedule or the
            # competitor's paused state.
            query = query.where(col(Source.id).in_(params["source_ids"]))
        else:
            query = query.where(Competitor.status == CompetitorStatus.ACTIVE)
            if params.get("competitor_ids"):
                query = query.where(col(Source.competitor_id).in_(params["competitor_ids"]))
            if not params.get("force"):
                query = query.where(
                    or_(col(Source.next_fetch_at).is_(None), col(Source.next_fetch_at) <= ctx.now())
                )
        ids = session.exec(query.order_by(col(Source.id))).all()
        # The run id is part of the key: a source is fetched again in every run that needs it.
        return [f"{source_id}:{run.id}" for source_id in ids]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        source_id = int(item_key.split(":", 1)[0])
        with Session(ctx.engine) as session:
            source = session.get(Source, source_id)
            if source is None:
                return StageResult(ok=True, detail="source removed")
            competitor = session.get(Competitor, source.competitor_id)
            assert competitor is not None
            session.expunge(source)
            priority = competitor.priority
            name, domain = competitor.name, competitor.domain

        adapter = adapter_for(source.kind)
        if adapter is None:
            return self._unsupported(ctx, source, priority)

        fctx = FetchContext(fetcher=ctx.fetcher, js_hosts=frozenset(ctx.settings.fetch.js_hosts))
        try:
            result = await adapter.fetch(source, fctx)
        except FetchError as exc:
            return self._failed(ctx, source_id, priority, exc)

        if source.kind is SourceKind.NEWS:
            result.entries = [e for e in result.entries if news.mentions(e, name, domain)]
        if result.entries and source.kind in (SourceKind.FEED, SourceKind.NEWS):
            entries = await self._new_entries_with_text(ctx, source, result.entries)
        else:
            entries = []
        return self._succeeded(ctx, source_id, priority, result, entries)

    # --- success ----------------------------------------------------------------------------

    async def _new_entries_with_text(
        self, ctx: StageContext, source: Source, entries: list[FeedEntry]
    ) -> list[tuple[FeedEntry, str, bool, bool]]:
        """New entries with their text and (is_baseline, is_catch_up) flags."""
        with Session(ctx.engine) as session:
            known = set(
                session.exec(select(FeedItem.guid).where(FeedItem.source_id == source.id)).all()
            )
        fresh = [e for e in entries if e.guid not in known]
        first_fetch = source.baseline_at is None
        catch_up_since = ctx.now() - timedelta(days=ctx.settings.baseline.catch_up_days)

        out: list[tuple[FeedEntry, str, bool, bool]] = []
        pages_fetched = 0
        for entry in fresh:
            if first_fetch:
                recent = entry.published_at is not None and entry.published_at >= catch_up_since
                is_baseline, is_catch_up = not recent, recent
            else:
                is_baseline, is_catch_up = False, False
            text = entry.text
            # Fetch the article only for items that can become events, and news items never:
            # their links are Google News redirects, and evidence comes from title + snippet.
            wants_page = (
                not is_baseline
                and source.kind is SourceKind.FEED
                and len(text) < SHORT_ITEM_TEXT
                and entry.url
                and pages_fetched < MAX_ITEM_PAGES_PER_FETCH
            )
            if wants_page:
                pages_fetched += 1
                try:
                    page = await ctx.fetcher.get(entry.url)
                    page_text = extract_main_text(page.text(), url=page.url)
                    if len(page_text) > len(text):
                        text = page_text
                except FetchError as exc:
                    log.info("feed_item_page_failed", url=entry.url, error=str(exc))
            out.append((entry, text, is_baseline, is_catch_up))
        return out

    def _succeeded(
        self,
        ctx: StageContext,
        source_id: int,
        priority: Priority,
        result: FetchResult,
        entries: list[tuple[FeedEntry, str, bool, bool]],
    ) -> StageResult:
        now = ctx.now()
        counts: dict[str, int] = {}
        with Session(ctx.engine) as session:
            source = session.get(Source, source_id)
            if source is None:
                return StageResult(ok=True, detail="source removed")
            first_fetch = source.baseline_at is None

            if result.not_modified:
                counts["not_modified"] = 1
            elif result.text is not None:
                stored = self._store_snapshot(ctx, session, source, result.text, now)
                counts["snapshots"] = int(stored)
            elif result.roles is not None:
                counts.update(self._store_roles(session, source, result.roles, now, first_fetch))
            else:
                for entry, text, is_baseline, is_catch_up in entries:
                    session.add(
                        FeedItem(
                            source_id=source_id,
                            guid=entry.guid,
                            url=entry.url,
                            title=entry.title,
                            publisher=entry.publisher,
                            published_at=entry.published_at,
                            text_path=self._write_item_text(ctx, source_id, entry.guid, text),
                            is_baseline=is_baseline,
                            is_catch_up=is_catch_up,
                            first_seen_at=now,
                        )
                    )
                counts["items_new"] = sum(not b and not c for _, _, b, c in entries)
                counts["items_baseline"] = sum(b for _, _, b, _ in entries)
                counts["items_catch_up"] = sum(c for _, _, _, c in entries)

            if first_fetch and not result.not_modified:
                source.baseline_at = now
            source.etag = result.etag
            source.last_modified = result.last_modified
            source.last_fetched_at = now
            source.next_fetch_at = now + _interval(ctx, priority)
            source.fail_count = 0
            source.last_error = None
            if source.status is SourceStatus.BROKEN:
                source.status = SourceStatus.APPROVED
            session.add(source)
            session.commit()
        return StageResult(ok=True, counts=counts)

    def _store_snapshot(
        self, ctx: StageContext, session: Session, source: Source, text: str, now: datetime
    ) -> bool:
        """Store a snapshot if the text differs from the latest one. Returns True if stored."""
        digest = content_hash(text)
        latest = session.exec(
            select(Snapshot)
            .where(Snapshot.source_id == source.id)
            .order_by(col(Snapshot.fetched_at).desc())
            .limit(1)
        ).first()
        if latest is not None and latest.content_hash == digest:
            return False
        relative = Path("snapshots") / str(source.id) / f"{now:%Y%m%dT%H%M%S%f}-{digest[:12]}.txt"
        _write_text(ctx.settings.data_dir / relative, text)
        assert source.id is not None
        session.add(
            Snapshot(
                source_id=source.id, fetched_at=now, content_hash=digest, text_path=str(relative)
            )
        )
        return True

    def _store_roles(
        self,
        session: Session,
        source: Source,
        roles: list[JobPosting],
        now: datetime,
        first_fetch: bool,
    ) -> dict[str, int]:
        assert source.id is not None
        known = {
            r.external_id: r
            for r in session.exec(select(JobRole).where(JobRole.source_id == source.id)).all()
        }
        listed = {r.external_id for r in roles}
        new = closed = reopened = 0
        for posting in roles:
            row = known.get(posting.external_id)
            if row is None:
                session.add(
                    JobRole(
                        source_id=source.id,
                        external_id=posting.external_id,
                        title=posting.title,
                        location=posting.location,
                        team=posting.team,
                        job_url=posting.url,
                        first_seen_at=now,
                        is_baseline=first_fetch,
                    )
                )
                new += 1
            elif row.closed_at is not None:
                # Listed again: open, and its closure no longer pending a report.
                row.closed_at = None
                row.closed_change_id = None
                session.add(row)
                reopened += 1
        for external_id, row in known.items():
            if external_id not in listed and row.closed_at is None:
                row.closed_at = now
                session.add(row)
                closed += 1
        key = "roles_baseline" if first_fetch else "roles_new"
        return {key: new, "roles_closed": closed, "roles_reopened": reopened}

    def _write_item_text(
        self, ctx: StageContext, source_id: int, guid: str, text: str
    ) -> str | None:
        if not text:
            return None
        name = hashlib.sha256(guid.encode("utf-8")).hexdigest()[:32]
        relative = Path("snapshots") / str(source_id) / "items" / f"{name}.txt"
        _write_text(ctx.settings.data_dir / relative, text)
        return str(relative)

    # --- failure ----------------------------------------------------------------------------

    def _failed(
        self, ctx: StageContext, source_id: int, priority: Priority, exc: FetchError
    ) -> StageResult:
        now = ctx.now()
        hard = exc.kind in (FetchErrorKind.BLOCKED, FetchErrorKind.DISALLOWED)
        with Session(ctx.engine) as session:
            source = session.get(Source, source_id)
            if source is None:
                return StageResult(ok=True, detail="source removed")
            source.fail_count += 1
            source.last_error = str(exc)
            source.last_fetched_at = now
            if hard or source.fail_count >= BROKEN_AFTER_FAILURES:
                source.status = SourceStatus.BROKEN
                source.next_fetch_at = now + max(BLOCKED_RETRY, _interval(ctx, priority))
            else:
                source.next_fetch_at = now + _interval(ctx, priority)
            session.add(source)
            session.commit()
        log.warning("fetch_failed", source_id=source_id, kind=exc.kind.value, error=str(exc))
        return StageResult(ok=False, detail=str(exc))

    def _unsupported(self, ctx: StageContext, source: Source, priority: Priority) -> StageResult:
        """Kinds without an adapter yet are skipped quietly until their build step lands."""
        with Session(ctx.engine) as session:
            row = session.get(Source, source.id)
            if row is not None:
                row.next_fetch_at = ctx.now() + _interval(ctx, priority)
                session.add(row)
                session.commit()
        return StageResult(ok=True, detail=f"{source.kind} sources are not supported yet")


def _interval(ctx: StageContext, priority: Priority) -> timedelta:
    schedule = ctx.settings.schedule
    hours = schedule.high_priority_hours if priority is Priority.HIGH else schedule.default_hours
    return timedelta(hours=hours)


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
