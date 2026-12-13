"""The scheduler (ARCHITECTURE.md, "Schedules"): one `tick` job and a daily retention job.

The tick reads what is due from the database each time (sources by `next_fetch_at`,
digests by each recipient's settings), so changes made in the UI apply at the next tick
and nothing needs rescheduling. It starts at most one run; when the run lock is held it
does nothing, and the due work is still due at the next tick. There is no job store.

Each tick also writes `data/scheduler.json`, so the Runs page can tell whether a
scheduler is running.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import Engine

from radar import pipeline
from radar.db.types import utcnow
from radar.settings import Settings

log = structlog.get_logger(__name__)

STATE_FILE = "scheduler.json"
RETENTION_HOUR = 3  # daily, in schedule.timezone


def state_path(settings: Settings) -> Path:
    return settings.data_dir / STATE_FILE


def tick(
    engine: Engine,
    settings: Settings,
    *,
    now: Callable[[], datetime] = utcnow,
    start: Callable[..., int | None] = pipeline.run_due,
) -> int | None:
    """One scheduler tick. Returns the id of the run it started, if any."""
    at = now()
    _write_state(settings, at)
    try:
        run_id = start(engine, settings, now=now)
    except Exception as exc:  # a bad tick must not stop the scheduler
        log.error("tick_failed", error=f"{exc.__class__.__name__}: {exc}")
        return None
    if run_id is not None:
        log.info("tick_started_run", run_id=run_id)
    return run_id


def retention(engine: Engine, settings: Settings, *, now: Callable[[], datetime] = utcnow) -> None:
    try:
        pipeline.purge(engine, settings, now())
    except Exception as exc:
        log.error("retention_failed", error=f"{exc.__class__.__name__}: {exc}")


@dataclass(frozen=True)
class SchedulerState:
    pid: int
    tick_at: datetime


def read_state(settings: Settings) -> SchedulerState | None:
    try:
        data = json.loads(state_path(settings).read_text())
        return SchedulerState(pid=int(data["pid"]), tick_at=datetime.fromisoformat(data["tick_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def is_running(settings: Settings, now: datetime) -> bool:
    """Whether a scheduler ticked recently (within two tick intervals plus a minute)."""
    state = read_state(settings)
    if state is None:
        return False
    grace = timedelta(minutes=2 * settings.schedule.tick_minutes + 1)
    return now - state.tick_at <= grace


def _write_state(settings: Settings, at: datetime) -> None:
    path = state_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "tick_at": at.isoformat()}))
        tmp.replace(path)
    except OSError as exc:
        log.warning("scheduler_state_not_written", error=str(exc))


def build(engine: Engine, settings: Settings, *, blocking: bool = True) -> Any:
    """An APScheduler scheduler with the tick (first one right away) and retention jobs."""
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    tz = settings.schedule.timezone
    cls = BlockingScheduler if blocking else BackgroundScheduler
    scheduler = cls(timezone=tz, job_defaults={"coalesce": True, "max_instances": 1})
    scheduler.add_job(
        tick,
        IntervalTrigger(minutes=settings.schedule.tick_minutes, timezone=tz),
        args=[engine, settings],
        id="tick",
        next_run_time=datetime.now().astimezone(),
        misfire_grace_time=60,
    )
    scheduler.add_job(
        retention,
        CronTrigger(hour=RETENTION_HOUR, minute=0, timezone=tz),
        args=[engine, settings],
        id="retention",
        misfire_grace_time=3600,
    )
    return scheduler
