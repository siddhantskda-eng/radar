"""Runs stages for one run: resume points, concurrency, retries, cancel, progress, lock.

Behaviour (ARCHITECTURE.md, "Runner behaviour"):
- items run concurrently up to `limits.concurrency`;
- after each item a `stage_item` row records done or failed (resume point), and the
  `run_stage` row's counts are updated for the UI;
- an item whose `process` raises is retried twice with backoff, then marked failed;
- `run.cancel_requested` is checked before each item starts;
- the run lock's heartbeat is refreshed in the background while the run lasts;
- a stage with a `serial_key(item_key)` method runs items sharing a key one at a time,
  in `pending()` order (cluster: one competitor at a time);
- a stage that needs the LLM is skipped, with a note, when no LLM is configured;
- budget guard: once the LLM client raises `BudgetExceeded`, no new item of that stage
  starts, unfinished items stay pending for a later run, later LLM stages are skipped,
  deterministic stages still run, and the run ends `stopped_budget`.
"""

from __future__ import annotations

import asyncio
import json
import traceback
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import Engine
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, select

from radar.db.models import Run, RunStage, StageItem
from radar.db.types import utcnow
from radar.enums import ItemStatus, RunStatus
from radar.llm.client import LLM, BudgetExceeded, LLMFactory, default_llm
from radar.mail.mailer import MailerFactory, default_mailer, mailer_problem
from radar.mail.system import send_budget_warning
from radar.pipeline import lock
from radar.settings import Settings
from radar.sources.web.fetcher import Fetcher
from radar.stages.base import Stage, StageContext, StageResult

log = structlog.get_logger(__name__)

ITEM_RETRIES = 2

FetcherFactory = Callable[[Settings], Fetcher]


def default_fetcher(settings: Settings) -> Fetcher:
    return Fetcher(
        user_agent=settings.fetch.user_agent,
        per_host_rps=settings.limits.per_host_rps,
        concurrency=settings.limits.concurrency,
    )


NO_LLM_NOTE = "Skipped: no OpenAI API key or models.small set"


@dataclass
class _Progress:
    total: int
    done: int = 0
    failed: int = 0
    budget_note: str | None = None  # the stage stopped starting items
    deferred: int = 0  # items left pending because their LLM step had no budget
    deferred_note: str | None = None
    counts: Counter[str] = field(default_factory=Counter)  # summed StageResult.counts


class Runner:
    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        stages: Sequence[Stage],
        *,
        fetcher_factory: FetcherFactory = default_fetcher,
        llm_factory: LLMFactory = default_llm,
        mailer_factory: MailerFactory = default_mailer,
        retry_backoff: float = 1.0,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.stages = list(stages)
        self.fetcher_factory = fetcher_factory
        self.llm_factory = llm_factory
        self.mailer_factory = mailer_factory
        self.retry_backoff = retry_backoff
        self.now = now

    async def execute(self, run_id: int) -> RunStatus:
        """Run every stage for a run that already holds the lock; always releases it."""
        heartbeat = asyncio.create_task(self._heartbeat(run_id))
        status = RunStatus.FAILED
        error: str | None = None
        try:
            status = await self._execute_stages(run_id)
        except Exception as exc:
            error = f"{exc.__class__.__name__}: {exc}"
            log.error("run_failed", run_id=run_id, error=error, tb=traceback.format_exc())
        finally:
            heartbeat.cancel()
            self._finish(run_id, status, error)
            lock.release(self.engine, run_id)
        if status is RunStatus.STOPPED_BUDGET:
            await self._warn_budget()
        return status

    async def _warn_budget(self) -> None:
        """Tell the owner, once a month, that the monthly budget is spent. Never fails
        the run: a warning that cannot be sent is logged and tried after the next stop."""
        try:
            mailer = self.mailer_factory(self.settings)
            if mailer is not None:
                await send_budget_warning(self.engine, self.settings, mailer)
        except Exception as exc:
            log.warning("budget_warning_failed", error=f"{exc.__class__.__name__}: {exc}")

    async def _execute_stages(self, run_id: int) -> RunStatus:
        any_failed = False
        budget_note: str | None = None
        wants_llm = any(s.needs_llm or getattr(s, "uses_llm", False) for s in self.stages)
        llm = self._make_llm(run_id) if wants_llm else None
        mailer = (
            self.mailer_factory(self.settings) if any(s.needs_mailer for s in self.stages) else None
        )
        try:
            async with self.fetcher_factory(self.settings) as fetcher:
                with Session(self.engine) as session:
                    run = session.get(Run, run_id)
                    assert run is not None
                    params: dict[str, Any] = json.loads(run.params_json or "{}")
                ctx = StageContext(
                    engine=self.engine,
                    settings=self.settings,
                    run_id=run_id,
                    params=params,
                    fetcher=fetcher,
                    now=self.now,
                    llm=llm,
                    mailer=mailer,
                )
                for stage in self.stages:
                    if self._cancel_requested(run_id):
                        return RunStatus.CANCELLED
                    if stage.needs_mailer and mailer is None:
                        note = f"Skipped: email not set up ({mailer_problem(self.settings)})"
                        self._skip_stage(run_id, stage.name, note)
                        continue
                    if stage.needs_llm and llm is None:
                        self._skip_stage(run_id, stage.name, NO_LLM_NOTE)
                        continue
                    if stage.needs_llm and llm is not None:
                        skip = _budget_left(llm)
                        if skip is not None:
                            budget_note = budget_note or skip
                            self._skip_stage(run_id, stage.name, skip)
                            continue
                    progress = await self._run_stage(stage, ctx)
                    any_failed = any_failed or progress.failed > 0
                    budget_note = budget_note or progress.budget_note
                if self._cancel_requested(run_id):
                    return RunStatus.CANCELLED
        finally:
            if llm is not None:
                await llm.aclose()
        if budget_note is not None:
            return RunStatus.STOPPED_BUDGET
        return RunStatus.PARTIAL if any_failed else RunStatus.DONE

    def _make_llm(self, run_id: int) -> LLM | None:
        try:
            return self.llm_factory(self.settings, self.engine, run_id)
        except Exception as exc:
            log.error("llm_setup_failed", error=f"{exc.__class__.__name__}: {exc}")
            return None

    async def _run_stage(self, stage: Stage, ctx: StageContext) -> _Progress:
        with Session(self.engine) as session:
            run = session.get(Run, ctx.run_id)
            assert run is not None
            keys = stage.pending(session, run, ctx)
            done_keys = set(
                session.exec(
                    select(StageItem.item_key).where(
                        StageItem.stage == stage.name,
                        StageItem.stage_version == stage.version,
                        StageItem.status == ItemStatus.DONE,
                    )
                ).all()
            )
        todo = [k for k in keys if k not in done_keys]
        progress = _Progress(total=len(todo))
        stage_row_id = self._start_stage_row(ctx.run_id, stage.name, progress.total)
        log.info("stage_started", run_id=ctx.run_id, stage=stage.name, items=len(todo))

        semaphore = asyncio.Semaphore(self.settings.limits.concurrency)

        async def one(key: str) -> None:
            async with semaphore:
                if progress.budget_note is not None or self._cancel_requested(ctx.run_id):
                    return
                try:
                    result, attempts, error = await self._process_with_retries(stage, key, ctx)
                except BudgetExceeded as exc:
                    # Not recorded: the item stays pending and runs when budget is available.
                    progress.budget_note = f"Stopped: {exc}"
                    log.warning(
                        "budget_reached", run_id=ctx.run_id, stage=stage.name, error=str(exc)
                    )
                    return
                if result is not None and result.budget_deferred is not None:
                    # Not recorded; the stage's other items go on.
                    progress.deferred_note = progress.deferred_note or (
                        f"Stopped: {result.budget_deferred}"
                    )
                    progress.deferred += 1
                    self._update_stage_row(stage_row_id, progress)
                    return
                ok = result is not None and result.ok
                self._record_item(ctx.run_id, stage, key, ok, attempts, error)
                if result is not None:
                    progress.counts.update(result.counts)
                if ok:
                    progress.done += 1
                else:
                    progress.failed += 1
                self._update_stage_row(stage_row_id, progress)

        serial_key = getattr(stage, "serial_key", None)
        if serial_key is None:
            await asyncio.gather(*(one(k) for k in todo))
        else:
            # Items sharing a key (e.g. a competitor) run one at a time, in pending order;
            # different keys still run concurrently.
            chains: dict[str, list[str]] = {}
            for key in todo:
                chains.setdefault(str(serial_key(key)), []).append(key)

            async def chain(keys: list[str]) -> None:
                for key in keys:
                    await one(key)

            await asyncio.gather(*(chain(keys) for keys in chains.values()))
        cancelled = self._cancel_requested(ctx.run_id)
        if progress.budget_note is None and progress.deferred_note is not None:
            progress.budget_note = (
                f"{progress.deferred_note} ({progress.deferred} items wait for budget)"
            )
        if progress.budget_note is not None:
            final = RunStatus.STOPPED_BUDGET
        elif cancelled:
            final = RunStatus.CANCELLED
        else:
            final = RunStatus.PARTIAL if progress.failed else RunStatus.DONE
        self._update_stage_row(stage_row_id, progress, status=final, note=progress.budget_note)
        log.info(
            "stage_finished",
            run_id=ctx.run_id,
            stage=stage.name,
            total=progress.total,
            done=progress.done,
            failed=progress.failed,
            deferred=progress.deferred,
            counts=dict(progress.counts),
        )
        return progress

    async def _process_with_retries(
        self, stage: Stage, key: str, ctx: StageContext
    ) -> tuple[StageResult | None, int, str | None]:
        error: str | None = None
        for attempt in range(1, ITEM_RETRIES + 2):
            try:
                result = await stage.process(key, ctx)
            except BudgetExceeded:
                raise
            except Exception as exc:
                error = f"{exc.__class__.__name__}: {exc}"
                log.warning("item_error", stage=stage.name, item=key, attempt=attempt, error=error)
                if attempt <= ITEM_RETRIES:
                    await asyncio.sleep(self.retry_backoff * 2 ** (attempt - 1))
                continue
            return result, attempt, None if result.ok else result.detail
        return None, ITEM_RETRIES + 1, error

    # --- bookkeeping ------------------------------------------------------------------------

    async def _heartbeat(self, run_id: int) -> None:
        while True:
            await asyncio.sleep(lock.HEARTBEAT_SECONDS)
            if not lock.heartbeat(self.engine, run_id):
                log.error("run_lock_lost", run_id=run_id)
                return

    def _cancel_requested(self, run_id: int) -> bool:
        with Session(self.engine) as session:
            run = session.get(Run, run_id)
            return bool(run and run.cancel_requested)

    def _start_stage_row(self, run_id: int, stage: str, total: int) -> int:
        with Session(self.engine) as session:
            row = session.exec(
                select(RunStage).where(RunStage.run_id == run_id, RunStage.stage == stage)
            ).first()
            if row is None:
                row = RunStage(run_id=run_id, stage=stage)
            row.total, row.done, row.failed = total, 0, 0
            row.counts_json = "{}"
            row.note = None
            row.status = RunStatus.RUNNING
            row.started_at = self.now()
            session.add(row)
            session.commit()
            assert row.id is not None
            return row.id

    def _skip_stage(self, run_id: int, stage: str, note: str) -> None:
        row_id = self._start_stage_row(run_id, stage, 0)
        self._update_stage_row(row_id, _Progress(total=0), status=RunStatus.SKIPPED, note=note)
        log.info("stage_skipped", run_id=run_id, stage=stage, note=note)

    def _update_stage_row(
        self,
        row_id: int,
        progress: _Progress,
        *,
        status: RunStatus | None = None,
        note: str | None = None,
    ) -> None:
        with Session(self.engine) as session:
            row = session.get(RunStage, row_id)
            if row is None:
                return
            row.done, row.failed = progress.done, progress.failed
            row.counts_json = json.dumps(dict(sorted(progress.counts.items())))
            if note is not None:
                row.note = note
            if status is not None:
                row.status = status
                row.finished_at = self.now()
            session.add(row)
            session.commit()

    def _record_item(
        self, run_id: int, stage: Stage, key: str, ok: bool, attempts: int, error: str | None
    ) -> None:
        values = {
            "run_id": run_id,
            "stage": stage.name,
            "stage_version": stage.version,
            "item_key": key,
            "status": ItemStatus.DONE if ok else ItemStatus.FAILED,
            "attempts": attempts,
            "error": error,
            "updated_at": self.now(),
        }
        stmt = insert(StageItem).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["stage", "stage_version", "item_key"],
            set_={
                k: stmt.excluded[k] for k in ("run_id", "status", "attempts", "error", "updated_at")
            },
        )
        with self.engine.begin() as conn:
            conn.execute(stmt)

    def _finish(self, run_id: int, status: RunStatus, error: str | None) -> None:
        with Session(self.engine) as session:
            run = session.get(Run, run_id)
            if run is None:
                return
            run.status = status
            run.error = error
            run.finished_at = self.now()
            session.add(run)
            session.commit()


def _budget_left(llm: LLM) -> str | None:
    """None if there is budget for another call, else the note for a skipped stage."""
    try:
        llm.check_budget()
    except BudgetExceeded as exc:
        return f"Skipped: {exc}"
    return None
