"""Stage interface shared by all pipeline stages (ARCHITECTURE.md, "Stage interface")."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from sqlalchemy import Engine
from sqlmodel import Session

from radar.db.models import Run
from radar.settings import Settings
from radar.sources.web.fetcher import Fetcher

if TYPE_CHECKING:
    from radar.llm.client import LLM
    from radar.mail.mailer import Mailer


@dataclass
class StageContext:
    engine: Engine
    settings: Settings
    run_id: int
    params: dict[str, Any]
    fetcher: Fetcher
    now: Callable[[], datetime]
    llm: LLM | None = None
    mailer: Mailer | None = None


@dataclass(frozen=True)
class StageResult:
    ok: bool = True
    detail: str = ""
    counts: dict[str, int] = field(default_factory=dict)


class Stage(Protocol):
    name: str
    version: str
    needs_llm: bool  # skipped, with a note, when no LLM is configured
    needs_mailer: bool  # skipped, with a note, when email is not configured

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        """Item keys this run should process. Keys already done for this version are skipped
        by the runner, which is what makes a stage resumable."""
        ...

    async def process(self, item_key: str, ctx: StageContext) -> StageResult: ...
