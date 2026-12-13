"""One run at a time, across the scheduler and UI processes.

The lock is the single `run_lock` row. Taking it is one UPDATE with a condition ("free or
stale"), which SQLite executes atomically, so two processes cannot both win. The holder
refreshes `heartbeat_at` every HEARTBEAT_SECONDS; a lock whose heartbeat is older than
STALE_AFTER can be taken over, and the run that held it is marked interrupted.
"""

from __future__ import annotations

import os
import socket
from datetime import datetime, timedelta

from sqlalchemy import Engine, or_, update
from sqlalchemy.dialects.sqlite import insert
from sqlmodel import Session, col, select

from radar.db.models import Run, RunLock
from radar.db.types import utcnow
from radar.enums import RunStatus

HEARTBEAT_SECONDS = 10
STALE_AFTER = timedelta(minutes=2)


def holder_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def try_acquire(engine: Engine, run_id: int, *, now: datetime | None = None) -> bool:
    now = now or utcnow()
    with engine.begin() as conn:
        conn.execute(insert(RunLock).values(id=1).on_conflict_do_nothing())
        result = conn.execute(
            update(RunLock)
            .where(
                col(RunLock.id) == 1,
                or_(
                    col(RunLock.run_id).is_(None),
                    col(RunLock.heartbeat_at).is_(None),
                    col(RunLock.heartbeat_at) < now - STALE_AFTER,
                ),
            )
            .values(run_id=run_id, holder=holder_id(), heartbeat_at=now)
        )
        acquired = result.rowcount == 1
    if acquired:
        _mark_orphans_interrupted(engine, run_id)
    return acquired


def heartbeat(engine: Engine, run_id: int, *, now: datetime | None = None) -> bool:
    """Refresh the lock. False if another process has taken it over."""
    with engine.begin() as conn:
        result = conn.execute(
            update(RunLock)
            .where(col(RunLock.id) == 1, col(RunLock.run_id) == run_id)
            .values(heartbeat_at=now or utcnow())
        )
        return result.rowcount == 1


def release(engine: Engine, run_id: int) -> None:
    with engine.begin() as conn:
        conn.execute(
            update(RunLock)
            .where(col(RunLock.id) == 1, col(RunLock.run_id) == run_id)
            .values(run_id=None, holder=None, heartbeat_at=None)
        )


def current_holder(engine: Engine, *, now: datetime | None = None) -> int | None:
    """The run id holding a live (non-stale) lock, if any."""
    now = now or utcnow()
    with Session(engine) as session:
        lock = session.get(RunLock, 1)
    if lock is None or lock.run_id is None or lock.heartbeat_at is None:
        return None
    if lock.heartbeat_at < now - STALE_AFTER:
        return None
    return lock.run_id


def _mark_orphans_interrupted(engine: Engine, run_id: int) -> None:
    """Runs left 'running' by a crashed process can no longer be running: we hold the lock."""
    with Session(engine) as session:
        orphans = session.exec(
            select(Run).where(Run.status == RunStatus.RUNNING, col(Run.id) != run_id)
        ).all()
        for run in orphans:
            run.status = RunStatus.INTERRUPTED
            run.finished_at = utcnow()
            run.error = "The process running it stopped; the next run resumes the work."
            session.add(run)
        session.commit()
