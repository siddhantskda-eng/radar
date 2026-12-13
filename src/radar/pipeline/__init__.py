"""The pipeline service: the one entry point the UI, CLI and scheduler call.

None of the front ends contain business logic; they call these functions.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar.db import repo
from radar.db.models import Run, RunStage, Source
from radar.enums import RunStatus, RunTrigger, SourceLabel, SourceStatus
from radar.llm.client import LLMFactory, default_llm
from radar.pipeline import lock
from radar.pipeline.registry import default_stages
from radar.pipeline.runner import FetcherFactory, Runner, default_fetcher
from radar.settings import Settings
from radar.sources.inspect import Inspection, SourceRejected, inspect_url
from radar.stages.base import Stage

__all__ = [
    "RunProgress",
    "SourceRejected",
    "add_source",
    "approve_sources",
    "cancel",
    "latest_run",
    "run_progress",
    "start_run",
]


# --- Runs ----------------------------------------------------------------------------------


def start_run(
    engine: Engine,
    settings: Settings,
    *,
    trigger: RunTrigger,
    competitor_ids: Sequence[int] | None = None,
    source_ids: Sequence[int] | None = None,
    force: bool = False,
    background: bool = True,
    stages: Sequence[Stage] | None = None,
    fetcher_factory: FetcherFactory = default_fetcher,
    llm_factory: LLMFactory = default_llm,
) -> int | None:
    """Start a run. Returns its id, or None if another run holds the lock.

    With background=True the run executes on a daemon thread with its own event loop and
    this returns at once; progress is read from the DB with `run_progress`.
    """
    params = {
        "competitor_ids": list(competitor_ids or []),
        "source_ids": list(source_ids or []),
        "force": force,
    }
    with Session(engine) as session:
        run = Run(trigger=trigger, params_json=json.dumps(params, sort_keys=True))
        session.add(run)
        session.commit()
        run_id = run.id
    assert run_id is not None

    if not lock.try_acquire(engine, run_id):
        with Session(engine) as session:
            orphan = session.get(Run, run_id)
            if orphan is not None:
                session.delete(orphan)
                session.commit()
        return None

    runner = Runner(
        engine,
        settings,
        stages or default_stages(),
        fetcher_factory=fetcher_factory,
        llm_factory=llm_factory,
    )
    if background:
        thread = threading.Thread(
            target=lambda: asyncio.run(runner.execute(run_id)),
            name=f"radar-run-{run_id}",
            daemon=True,
        )
        thread.start()
    else:
        asyncio.run(runner.execute(run_id))
    return run_id


def cancel(engine: Engine, run_id: int) -> None:
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if run is not None and run.status is RunStatus.RUNNING:
            run.cancel_requested = True
            session.add(run)
            session.commit()


@dataclass(frozen=True)
class RunProgress:
    run: Run
    stages: list[RunStage]

    @property
    def running(self) -> bool:
        return self.run.status is RunStatus.RUNNING


def run_progress(engine: Engine, run_id: int) -> RunProgress | None:
    with Session(engine) as session:
        run = session.get(Run, run_id)
        if run is None:
            return None
        stages = list(
            session.exec(
                select(RunStage).where(RunStage.run_id == run_id).order_by(col(RunStage.id))
            ).all()
        )
        return RunProgress(run=run, stages=stages)


def latest_run(engine: Engine) -> RunProgress | None:
    with Session(engine) as session:
        run_id = session.exec(select(Run.id).order_by(col(Run.id).desc()).limit(1)).first()
    return run_progress(engine, run_id) if run_id is not None else None


# --- Sources that need the network ---------------------------------------------------------


def add_source(
    engine: Engine,
    settings: Settings,
    *,
    competitor_id: int,
    url: str,
    label: SourceLabel,
) -> tuple[Source, str]:
    """Add a source by hand: work out feed or page, check robots.txt, store it approved.

    Returns the source and a note for the user (for example "used the RSS feed instead").
    Raises SourceRejected or repo.RepoError with a message for the user.
    """
    normalized = repo.normalize_url(url)
    inspection = asyncio.run(_inspect(settings, normalized, label))
    with Session(engine) as session:
        source = repo.add_source(
            session,
            competitor_id=competitor_id,
            url=inspection.url,
            kind=inspection.kind,
            method=inspection.method,
            label=label,
            status=SourceStatus.APPROVED,
        )
    return source, inspection.note


def approve_sources(engine: Engine, settings: Settings, source_ids: Sequence[int]) -> list[str]:
    """Approve sources whose robots.txt allows fetching. Returns a message per refusal."""
    with Session(engine) as session:
        urls = {sid: repo.get_source(session, sid).url for sid in source_ids}
    allowed = asyncio.run(_robots_allowed(settings, list(urls.values())))
    ok_ids = [sid for sid, url in urls.items() if allowed[url]]
    refused = [f"robots.txt does not allow {url}" for url in urls.values() if not allowed[url]]
    with Session(engine) as session:
        repo.set_source_status(session, ok_ids, SourceStatus.APPROVED)
    return refused


async def _inspect(settings: Settings, url: str, label: SourceLabel) -> Inspection:
    async with default_fetcher(settings) as fetcher:
        return await inspect_url(fetcher, url, label)


async def _robots_allowed(settings: Settings, urls: list[str]) -> dict[str, bool]:
    async with default_fetcher(settings) as fetcher:
        return {url: await fetcher.allowed(url) for url in urls}
