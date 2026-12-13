"""Runs stages for one run: resume points, concurrency, retries, cancel, progress, lock.

Behaviour (ARCHITECTURE.md, "Runner behaviour"):
- items run concurrently up to `limits.concurrency`;
- after each item a `stage_item` row records done or failed (resume point), and the
  `run_stage` row's counts are updated for the UI;
- an item whose `process` raises is retried twice with backoff, then marked failed;
- `run.cancel_requested` is checked before each item starts;
- the run lock's heartbeat is refreshed in the background while the run lasts.
"""

from __future__ import annotations

import asyncio
import json
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import Engine
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, select

from radar.db.models import Run, RunStage, StageItem
from radar.db.types import utcnow
from radar.enums import ItemStatus, RunStatus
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


@dataclass
class _Progress:
    total: int
    done: int = 0
    failed: int = 0


class Runner:
    def __init__(
        self,
        engine: Engine,
        settings: Settings,
        stages: Sequence[Stage],
        *,
        fetcher_factory: FetcherFactory = default_fetcher,
        retry_backoff: float = 1.0,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.engine = engine
        self.settings = settings
        self.stages = list(stages)
        self.fetcher_factory = fetcher_factory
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
        return status

    async def _execute_stages(self, run_id: int) -> RunStatus:
        any_failed = False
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
            )
            for stage in self.stages:
                if self._cancel_requested(run_id):
                    return RunStatus.CANCELLED
                progress = await self._run_stage(stage, ctx)
                any_failed = any_failed or progress.failed > 0
            if self._cancel_requested(run_id):
                return RunStatus.CANCELLED
        return RunStatus.PARTIAL if any_failed else RunStatus.DONE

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
                if self._cancel_requested(ctx.run_id):
                    return
                result, attempts, error = await self._process_with_retries(stage, key, ctx)
                ok = result is not None and result.ok
                self._record_item(ctx.run_id, stage, key, ok, attempts, error)
                if ok:
                    progress.done += 1
                else:
                    progress.failed += 1
                self._update_stage_row(stage_row_id, progress)

        await asyncio.gather(*(one(k) for k in todo))
        cancelled = self._cancel_requested(ctx.run_id)
        if cancelled:
            final = RunStatus.CANCELLED
        else:
            final = RunStatus.PARTIAL if progress.failed else RunStatus.DONE
        self._update_stage_row(stage_row_id, progress, status=final)
        log.info("stage_finished", run_id=ctx.run_id, stage=stage.name, **progress.__dict__)
        return progress

    async def _process_with_retries(
        self, stage: Stage, key: str, ctx: StageContext
    ) -> tuple[StageResult | None, int, str | None]:
        error: str | None = None
        for attempt in range(1, ITEM_RETRIES + 2):
            try:
                result = await stage.process(key, ctx)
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
            row.status = RunStatus.RUNNING
            row.started_at = self.now()
            session.add(row)
            session.commit()
            assert row.id is not None
            return row.id

    def _update_stage_row(
        self, row_id: int, progress: _Progress, *, status: RunStatus | None = None
    ) -> None:
        with Session(self.engine) as session:
            row = session.get(RunStage, row_id)
            if row is None:
                return
            row.done, row.failed = progress.done, progress.failed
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
