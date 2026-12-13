"""What is due (for the scheduler tick) and what runs did (for the Runs page and CLI)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import Engine, func, or_
from sqlmodel import Session, col, select

from radar.db.models import Competitor, EmailSend, Recipient, Run, RunStage, Source, StageItem
from radar.enums import CompetitorStatus, EmailStatus, ItemStatus, RecipientStatus, RunStatus
from radar.llm.client import month_cost, month_start
from radar.stages import notify
from radar.stages.fetch import FETCHABLE

# Counts from the detect stage that are changes (see the stages' StageResult.counts).
CHANGE_COUNTS = ("changes", "catch_up")


# --- due work ------------------------------------------------------------------------------


@dataclass(frozen=True)
class DueWork:
    source_ids: list[int]
    digests: int

    @property
    def any(self) -> bool:
        return bool(self.source_ids or self.digests)


def due_work(engine: Engine, now: datetime) -> DueWork:
    """Sources to fetch and digests to send now.

    A source is due when its `next_fetch_at` has passed (or it was never fetched). While a
    confirmed recipient waits for the first digest, every source not fetched since the
    confirmation is due too, so the first digest does not wait a whole fetch interval.
    """
    with Session(engine) as session:
        fetchable = (
            select(Source.id)
            .join(Competitor, col(Competitor.id) == Source.competitor_id)
            .where(col(Source.status).in_(FETCHABLE))
            .where(Competitor.status == CompetitorStatus.ACTIVE)
        )
        due = or_(col(Source.next_fetch_at).is_(None), col(Source.next_fetch_at) <= now)
        waiting_since = session.exec(
            select(func.min(Recipient.confirmed_at)).where(
                Recipient.status == RecipientStatus.ACTIVE,
                col(Recipient.first_digest_pending).is_(True),
            )
        ).one()
        if waiting_since is not None:
            due = or_(
                due,
                col(Source.last_fetched_at).is_(None),
                col(Source.last_fetched_at) < waiting_since,
            )
        ids = list(session.exec(fetchable.where(due).order_by(col(Source.id))).all())
        digests = len(notify.due_digests(session, now))
    return DueWork(source_ids=[i for i in ids if i is not None], digests=digests)


def next_fetch_at(engine: Engine, now: datetime) -> datetime | None:
    """When the next source is due: `now` if one is due already, None with no sources."""
    with Session(engine) as session:
        rows = session.exec(
            select(Source.next_fetch_at)
            .join(Competitor, col(Competitor.id) == Source.competitor_id)
            .where(col(Source.status).in_(FETCHABLE))
            .where(Competitor.status == CompetitorStatus.ACTIVE)
        ).all()
    if not rows:
        return None
    return max(now, min(now if t is None else t for t in rows))


# --- run summaries -------------------------------------------------------------------------


@dataclass(frozen=True)
class StageSummary:
    stage: str
    status: RunStatus
    total: int
    done: int
    failed: int
    note: str | None
    counts: dict[str, int]


@dataclass(frozen=True)
class RunSummary:
    run: Run
    stages: list[StageSummary] = field(default_factory=list)

    def _stage(self, name: str) -> StageSummary | None:
        return next((s for s in self.stages if s.stage == name), None)

    def _count(self, stage: str, *keys: str) -> int:
        s = self._stage(stage)
        return sum(s.counts.get(k, 0) for k in keys) if s else 0

    @property
    def duration(self) -> timedelta | None:
        if self.run.finished_at is None:
            return None
        return self.run.finished_at - self.run.started_at

    @property
    def sources_fetched(self) -> int:
        s = self._stage("fetch")
        return s.done if s else 0

    @property
    def changes(self) -> int:
        return self._count("detect", *CHANGE_COUNTS)

    @property
    def events_new(self) -> int:
        return self._count("cluster", "new")

    @property
    def events_merged(self) -> int:
        return self._count("cluster", "merged")

    @property
    def emails(self) -> int:
        return self._count("notify", "emails")

    @property
    def proposed(self) -> int:
        return self._count("discover", "proposed")


def _summaries(session: Session, runs: list[Run]) -> list[RunSummary]:
    ids = [r.id for r in runs]
    rows = session.exec(
        select(RunStage).where(col(RunStage.run_id).in_(ids)).order_by(col(RunStage.id))
    ).all()
    by_run: dict[int, list[StageSummary]] = {}
    for row in rows:
        by_run.setdefault(row.run_id, []).append(
            StageSummary(
                stage=row.stage,
                status=row.status,
                total=row.total,
                done=row.done,
                failed=row.failed,
                note=row.note,
                counts=json.loads(row.counts_json or "{}"),
            )
        )
    return [RunSummary(run=r, stages=by_run.get(r.id or 0, [])) for r in runs]


def recent_runs(engine: Engine, limit: int = 50) -> list[RunSummary]:
    with Session(engine) as session:
        runs = list(session.exec(select(Run).order_by(col(Run.id).desc()).limit(limit)).all())
        return _summaries(session, runs)


def run_summary(engine: Engine, run_id: int) -> RunSummary | None:
    with Session(engine) as session:
        run = session.get(Run, run_id)
        return _summaries(session, [run])[0] if run is not None else None


@dataclass(frozen=True)
class ItemFailure:
    stage: str
    item: str  # a source URL for fetch, else the item key
    error: str


def run_failures(engine: Engine, run_id: int) -> list[ItemFailure]:
    """Items that failed in this run (still failed: a later success replaces the row)."""
    with Session(engine) as session:
        items = session.exec(
            select(StageItem)
            .where(StageItem.run_id == run_id, StageItem.status == ItemStatus.FAILED)
            .order_by(col(StageItem.stage), col(StageItem.id))
        ).all()
        failures = []
        for item in items:
            label = item.item_key
            if item.stage == "fetch":
                source = session.get(Source, int(item.item_key.split(":", 1)[0]))
                label = source.url if source is not None else label
            failures.append(ItemFailure(item.stage, label, item.error or "failed"))
    return failures


@dataclass(frozen=True)
class MonthTotals:
    cost_usd: float
    budget_usd: float
    emails_sent: int


def month_totals(engine: Engine, budget_usd: float, now: datetime) -> MonthTotals:
    with Session(engine) as session:
        cost = month_cost(session, now)
        emails = session.exec(
            select(func.count())
            .select_from(EmailSend)
            .where(EmailSend.status == EmailStatus.SENT, EmailSend.sent_at >= month_start(now))
        ).one()
    return MonthTotals(cost_usd=cost, budget_usd=budget_usd, emails_sent=int(emails))
