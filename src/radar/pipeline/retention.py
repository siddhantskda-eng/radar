"""Retention (`radar purge`, and the scheduler's daily job).

- Snapshots older than `retention.snapshot_days` are deleted with their text files,
  except the two newest per source: detect compares the newest with the one before it,
  and the newest may not have been compared yet. Changes keep their own added and
  removed text, so the Events page still shows them.
- Events whose last update is older than `retention.event_days` are deleted with their
  candidates (so the cluster stage never sees them again), sources, feedback and email
  links. Changes, feed items and job roles stay: they are what stops Radar reporting the
  same item twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import Engine, delete
from sqlmodel import Session, col, select

from radar.db.models import CandidateEvent, Event, Snapshot
from radar.settings import Settings

log = structlog.get_logger(__name__)

KEEP_PER_SOURCE = 2


@dataclass(frozen=True)
class Purged:
    snapshots: int
    files: int
    events: int


def purge(engine: Engine, settings: Settings, now: datetime) -> Purged:
    snapshot_cutoff = now - timedelta(days=settings.retention.snapshot_days)
    event_cutoff = now - timedelta(days=settings.retention.event_days)
    with Session(engine) as session:
        old = session.exec(
            select(Snapshot)
            .where(Snapshot.fetched_at < snapshot_cutoff)
            .order_by(col(Snapshot.source_id), col(Snapshot.fetched_at).desc())
        ).all()
        keep: set[int] = set()
        for source_id in {s.source_id for s in old}:
            newest = session.exec(
                select(Snapshot.id)
                .where(Snapshot.source_id == source_id)
                .order_by(col(Snapshot.fetched_at).desc(), col(Snapshot.id).desc())
                .limit(KEEP_PER_SOURCE)
            ).all()
            keep.update(i for i in newest if i is not None)
        doomed = [s for s in old if s.id not in keep]
        paths = [settings.data_dir / s.text_path for s in doomed]
        if doomed:
            session.execute(delete(Snapshot).where(col(Snapshot.id).in_([s.id for s in doomed])))

        event_ids = list(
            session.exec(select(Event.id).where(Event.updated_at < event_cutoff)).all()
        )
        if event_ids:
            session.execute(
                delete(CandidateEvent).where(col(CandidateEvent.event_id).in_(event_ids))
            )
            session.execute(delete(Event).where(col(Event.id).in_(event_ids)))
        session.commit()

    files = sum(_unlink(p) for p in paths)
    purged = Purged(snapshots=len(doomed), files=files, events=len(event_ids))
    log.info("purged", **purged.__dict__)
    return purged


def _unlink(path: Path) -> bool:
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
