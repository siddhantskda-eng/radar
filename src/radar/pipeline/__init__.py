"""The pipeline service: the one entry point the UI, CLI and scheduler call.

None of the front ends contain business logic; they call these functions.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar.db import repo
from radar.db.models import Competitor, Event, Recipient, Run, RunStage, Source
from radar.db.types import utcnow
from radar.enums import EmailKind, RecipientStatus, RunStatus, RunTrigger, SourceLabel, SourceStatus
from radar.llm.client import LLMFactory, default_llm
from radar.mail.content import InstantContent
from radar.mail.mailer import MailerFactory, MailerNotConfigured, default_mailer, require_mailer
from radar.mail.render import render_digest, render_instant
from radar.mail.transport import TransportError
from radar.pipeline import lock
from radar.pipeline.registry import default_stages, stage_named
from radar.pipeline.retention import Purged, purge
from radar.pipeline.runner import FetcherFactory, Runner, default_fetcher
from radar.pipeline.runs import (
    DueWork,
    ItemFailure,
    MonthTotals,
    RunSummary,
    due_work,
    month_totals,
    next_fetch_at,
    recent_runs,
    run_failures,
    run_summary,
)
from radar.profile import store as profile_store
from radar.settings import Settings
from radar.sources.inspect import Inspection, SourceRejected, inspect_url
from radar.stages import instant, notify
from radar.stages.base import Stage

TEST_DIGEST_DAYS = 30

__all__ = [
    "DueWork",
    "ItemFailure",
    "MonthTotals",
    "Purged",
    "RecipientAdded",
    "RunProgress",
    "RunSummary",
    "SourceRejected",
    "add_recipient",
    "add_source",
    "approve_sources",
    "cancel",
    "discover",
    "discovering",
    "due_work",
    "latest_run",
    "month_totals",
    "next_fetch_at",
    "purge",
    "recent_runs",
    "resend_confirmation",
    "run_due",
    "run_failures",
    "run_progress",
    "run_summary",
    "send_test_digest",
    "send_test_instant",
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
    discover_ids: Sequence[int] | None = None,
    force: bool = False,
    background: bool = True,
    stages: Sequence[Stage] | None = None,
    fetcher_factory: FetcherFactory = default_fetcher,
    llm_factory: LLMFactory = default_llm,
    mailer_factory: MailerFactory = default_mailer,
    now: Callable[[], datetime] = utcnow,
) -> int | None:
    """Start a run. Returns its id, or None if another run holds the lock.

    With background=True the run executes on a daemon thread with its own event loop and
    this returns at once; progress is read from the DB with `run_progress`.
    """
    params = {
        "competitor_ids": list(competitor_ids or []),
        "source_ids": list(source_ids or []),
        "discover_ids": list(discover_ids or []),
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
        mailer_factory=mailer_factory,
        now=now,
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


def run_due(
    engine: Engine,
    settings: Settings,
    *,
    background: bool = True,
    fetcher_factory: FetcherFactory = default_fetcher,
    llm_factory: LLMFactory = default_llm,
    mailer_factory: MailerFactory = default_mailer,
    now: Callable[[], datetime] = utcnow,
) -> int | None:
    """The scheduler tick: start a scheduled run when sources or digests are due.

    Returns the run id, or None when nothing is due or another run holds the lock (due
    sources then stay due, so the next tick picks them up and no cycle is lost).
    """
    work = due_work(engine, now())
    if not work.any:
        return None
    return start_run(
        engine,
        settings,
        trigger=RunTrigger.SCHEDULED,
        source_ids=work.source_ids,
        background=background,
        fetcher_factory=fetcher_factory,
        llm_factory=llm_factory,
        mailer_factory=mailer_factory,
        now=now,
    )


def discover(
    engine: Engine,
    settings: Settings,
    competitor_ids: Sequence[int],
    *,
    background: bool = True,
    fetcher_factory: FetcherFactory = default_fetcher,
    llm_factory: LLMFactory = default_llm,
    now: Callable[[], datetime] = utcnow,
) -> int | None:
    """Find sources for these competitors; they arrive as `proposed` for the user to
    approve. Returns the run id, or None if another run holds the lock."""
    with Session(engine) as session:
        for competitor_id in competitor_ids:
            repo.get_competitor(session, competitor_id)  # raises RepoError if unknown
    return start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        discover_ids=competitor_ids,
        background=background,
        stages=[stage_named("discover")],
        fetcher_factory=fetcher_factory,
        llm_factory=llm_factory,
        now=now,
    )


def discovering(engine: Engine) -> list[int]:
    """Competitor ids a running discovery is working on."""
    progress = latest_run(engine)
    if progress is None or not progress.running:
        return []
    params = json.loads(progress.run.params_json or "{}")
    return [int(i) for i in params.get("discover_ids") or []]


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


# --- Recipients and email ------------------------------------------------------------------


@dataclass(frozen=True)
class RecipientAdded:
    recipient_id: int
    email: str
    confirmation_sent: bool
    problem: str | None = None  # why the confirmation was not sent


def add_recipient(
    engine: Engine,
    settings: Settings,
    email: str,
    *,
    mailer_factory: MailerFactory = default_mailer,
) -> RecipientAdded:
    """Add a pending recipient and email them a confirmation link (double opt-in).

    The address is stored even if email is not set up yet, so the confirmation can be
    resent later. Raises repo.RepoError for an invalid or already active address.
    """
    with Session(engine) as session:
        recipient = repo.add_recipient(session, email, settings)
        session.expunge(recipient)
    assert recipient.id is not None
    try:
        _send_confirmation(engine, settings, recipient, mailer_factory)
    except (MailerNotConfigured, TransportError) as exc:
        return RecipientAdded(recipient.id, recipient.email, False, str(exc))
    return RecipientAdded(recipient.id, recipient.email, True)


def resend_confirmation(
    engine: Engine,
    settings: Settings,
    recipient_id: int,
    *,
    mailer_factory: MailerFactory = default_mailer,
) -> None:
    """Raises repo.RepoError, MailerNotConfigured or TransportError with a user message."""
    with Session(engine) as session:
        recipient = repo.get_recipient(session, recipient_id)
        if recipient.status is RecipientStatus.ACTIVE:
            raise repo.RepoError(f"{recipient.email} has already confirmed")
        if recipient.status is RecipientStatus.UNSUBSCRIBED:
            recipient.status = RecipientStatus.PENDING
            session.add(recipient)
            session.commit()
            session.refresh(recipient)
        session.expunge(recipient)
    _send_confirmation(engine, settings, recipient, mailer_factory)


def _send_confirmation(
    engine: Engine, settings: Settings, recipient: Recipient, mailer_factory: MailerFactory
) -> None:
    mailer = require_mailer(settings, mailer_factory)
    asyncio.run(mailer.send_confirmation(engine, recipient))


def send_test_digest(
    engine: Engine,
    settings: Settings,
    recipient_id: int,
    *,
    mailer_factory: MailerFactory = default_mailer,
) -> str:
    """Email a test digest built from the last 30 days of events (or examples when there
    are none). Changes nothing about what the recipient gets next. Returns the subject."""
    mailer = require_mailer(settings, mailer_factory)
    now = mailer.now()
    weights = profile_store.current(engine, settings).weights
    with Session(engine) as session:
        recipient = _confirmed(session, recipient_id)
        page_url, one_click = mailer.unsubscribe_urls(recipient)
        content = notify.build_digest(
            session,
            settings,
            recipient,
            kind=notify.digest_kind(recipient),
            since=now - timedelta(days=TEST_DIGEST_DAYS),
            until=now,
            unsubscribe_url=page_url,
            weights=weights,
            links=notify.link_maker(mailer, recipient),
            test=True,
        )
        session.expunge(recipient)
    if content.total == 0 and not content.already_sent:
        local = now.astimezone(ZoneInfo(recipient.timezone))
        samples = notify.sample_items(f"{local:%-d %b}")
        content = replace(content, top=samples, changes=len(samples), competitors_changed=1)
    rendered = render_digest(content)
    asyncio.run(
        mailer.deliver(engine, recipient, rendered, kind=EmailKind.TEST, unsubscribe_url=one_click)
    )
    return rendered.subject


def send_test_instant(
    engine: Engine,
    settings: Settings,
    recipient_id: int,
    *,
    mailer_factory: MailerFactory = default_mailer,
) -> str:
    """Email a test instant alert with the top-scored events of the last 30 days (or
    examples). Records nothing as sent, so real alerts are unaffected."""
    mailer = require_mailer(settings, mailer_factory)
    now = mailer.now()
    with Session(engine) as session:
        recipient = _confirmed(session, recipient_id)
        rows = list(
            session.exec(
                select(Event, Competitor)
                .join(Competitor, col(Competitor.id) == Event.competitor_id)
                .where(col(Event.score).is_not(None))
                .where(Event.first_seen_at >= now - timedelta(days=TEST_DIGEST_DAYS))
                .order_by(col(Event.score).desc())
                .limit(instant.PER_EMAIL)
            ).all()
        )
        tz = ZoneInfo(recipient.timezone)
        items = notify.event_items(session, rows, tz, notify.link_maker(mailer, recipient))
        if not items:
            items = notify.sample_items(f"{now.astimezone(tz):%-d %b}")[:1]
        page_url, one_click = mailer.unsubscribe_urls(recipient)
        footer = notify.footer_for(settings, recipient, session, page_url)
        session.expunge(recipient)
    rendered = render_instant(InstantContent(events=items, footer=footer, test=True))
    asyncio.run(
        mailer.deliver(engine, recipient, rendered, kind=EmailKind.TEST, unsubscribe_url=one_click)
    )
    return rendered.subject


def _confirmed(session: Session, recipient_id: int) -> Recipient:
    recipient = repo.get_recipient(session, recipient_id)
    if recipient.status is not RecipientStatus.ACTIVE:
        raise repo.RepoError(
            f"{recipient.email} has not confirmed; Radar only emails confirmed addresses"
        )
    return recipient
