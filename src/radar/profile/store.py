"""Load, save and version `profile.md` and the event type weights.

Every save of the profile text or the weights is a `profile_version` row (the single
source of truth for weights; `config.weights` only seeds the first version). The text of
each version is kept under `data/profiles/<sha256>.md`, so any version can be restored.
Editing `data/profile.md` by hand also counts: the next `current()` call notices the new
text and records a version.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar.db.models import ProfileVersion
from radar.db.types import utcnow
from radar.enums import EventType
from radar.settings import Settings

Weights = dict[EventType, int]


@dataclass(frozen=True)
class Profile:
    version_id: int
    text: str
    weights: Weights
    sha256: str

    def weight(self, event_type: EventType) -> int:
        return self.weights.get(event_type, 0)


def template() -> str:
    return files("radar.profile").joinpath("template.md").read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def weights_json(weights: Weights) -> str:
    return json.dumps({t.value: int(weights.get(t, 0)) for t in EventType}, sort_keys=True)


def parse_weights(raw: str) -> Weights:
    data = json.loads(raw or "{}")
    return {t: int(data.get(t.value, 0)) for t in EventType}


def config_weights(settings: Settings) -> Weights:
    return {t: settings.weights.for_type(t) for t in EventType}


def _latest(session: Session) -> ProfileVersion | None:
    return session.exec(
        select(ProfileVersion).order_by(col(ProfileVersion.saved_at).desc(),
                                        col(ProfileVersion.id).desc())
    ).first()  # fmt: skip


def _read_text(settings: Settings) -> str:
    path = settings.profile_path
    return path.read_text(encoding="utf-8") if path.exists() else template()


def _record(session: Session, settings: Settings, text: str, weights: Weights) -> ProfileVersion:
    """Make (text, weights) the current version, reusing an identical earlier row."""
    sha = _sha(text)
    archive = settings.data_dir / "profiles" / f"{sha}.md"
    archive.parent.mkdir(parents=True, exist_ok=True)
    if not archive.exists():
        archive.write_text(text, encoding="utf-8")
    wj = weights_json(weights)
    row = session.exec(
        select(ProfileVersion).where(
            ProfileVersion.sha256 == sha, ProfileVersion.weights_json == wj
        )
    ).first()
    if row is None:
        row = ProfileVersion(sha256=sha, path=str(archive), weights_json=wj)
    row.saved_at = utcnow()
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def _profile(row: ProfileVersion, text: str) -> Profile:
    assert row.id is not None
    return Profile(row.id, text, parse_weights(row.weights_json), row.sha256)


def current(engine: Engine, settings: Settings) -> Profile:
    """The profile scoring uses now. Records a new version if profile.md changed on disk."""
    text = _read_text(settings)
    with Session(engine) as session:
        latest = _latest(session)
        if latest is not None and latest.sha256 == _sha(text):
            return _profile(latest, text)
        weights = parse_weights(latest.weights_json) if latest else config_weights(settings)
        return _profile(_record(session, settings, text, weights), text)


def save(engine: Engine, settings: Settings, text: str) -> Profile:
    """Write profile.md and record a version (weights unchanged)."""
    if not text.strip():
        raise ValueError("The profile is empty")
    weights = current(engine, settings).weights
    settings.profile_path.parent.mkdir(parents=True, exist_ok=True)
    settings.profile_path.write_text(text, encoding="utf-8")
    with Session(engine) as session:
        return _profile(_record(session, settings, text, weights), text)


def set_weights(engine: Engine, settings: Settings, weights: Weights) -> Profile:
    if any(not 0 <= w <= 3 for w in weights.values()):
        raise ValueError("Weights go from 0 (ignore) to 3 (critical)")
    profile = current(engine, settings)
    merged = {**profile.weights, **weights}
    with Session(engine) as session:
        return _profile(_record(session, settings, profile.text, merged), profile.text)


def versions(engine: Engine, limit: int = 20) -> list[ProfileVersion]:
    with Session(engine) as session:
        return list(
            session.exec(
                select(ProfileVersion)
                .order_by(col(ProfileVersion.saved_at).desc(), col(ProfileVersion.id).desc())
                .limit(limit)
            ).all()
        )


def restore(engine: Engine, settings: Settings, version_id: int) -> Profile:
    """Make an earlier version current again: its text goes back into profile.md."""
    with Session(engine) as session:
        row = session.get(ProfileVersion, version_id)
        if row is None:
            raise ValueError(f"No profile version {version_id}")
        text = Path(row.path).read_text(encoding="utf-8")
        settings.profile_path.write_text(text, encoding="utf-8")
        row.saved_at = utcnow()
        session.add(row)
        session.commit()
        session.refresh(row)
        return _profile(row, text)
