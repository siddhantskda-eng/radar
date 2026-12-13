"""Command line: `radar <command>`.

Commands: init, doctor, serve, run, runs, stage, discover, purge, eval, demo, ui, links,
competitor, source, recipient, version.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from importlib.resources import files
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlmodel import Session

from radar import __version__, pipeline, scheduler
from radar.db import repo
from radar.db.session import current_revision, make_engine, migrate, open_db
from radar.db.types import utcnow
from radar.doctor import Status, load_context, run_checks
from radar.enums import (
    CompetitorStatus,
    Priority,
    RecipientStatus,
    RunStatus,
    RunTrigger,
    SourceLabel,
    SourceStatus,
)
from radar.logs import configure_logging
from radar.mail.mailer import MailerNotConfigured
from radar.mail.transport import TransportError
from radar.pipeline.registry import stage_named
from radar.settings import CONFIG_PATH_ENV, Secrets, Settings
from radar.stages import notify

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Radar: email alerts when your competitors ship something that matters.",
)

competitor_app = typer.Typer(no_args_is_help=True, help="Add, list, pause and remove competitors.")
source_app = typer.Typer(no_args_is_help=True, help="Add, list, approve and remove sources.")
app.add_typer(competitor_app, name="competitor")
app.add_typer(source_app, name="source")
recipient_app = typer.Typer(no_args_is_help=True, help="Add, list and remove email recipients.")
app.add_typer(recipient_app, name="recipient")

UI_SCRIPT = Path(__file__).parent / "ui" / "app.py"
UI_THEME = {
    "theme.base": "light",
    "theme.primaryColor": "#3A4FD6",
    "theme.backgroundColor": "#F6F7F9",
    "theme.secondaryBackgroundColor": "#FFFFFF",
    "theme.textColor": "#1B1F27",
    "theme.font": "sans serif",
}

_SYMBOLS = {Status.OK: "✓", Status.WARN: "!", Status.FAIL: "✗", Status.SKIP: "-"}


@app.callback()
def main(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config", "-c", help="Config file (default: ./config.yaml or $RADAR_CONFIG)."
        ),
    ] = None,
) -> None:
    if config is not None:
        os.environ[CONFIG_PATH_ENV] = str(config)


def _load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        typer.secho("config.yaml is invalid:", fg=typer.colors.RED, err=True)
        for err in exc.errors():
            loc = ".".join(str(p) for p in err["loc"])
            typer.echo(f"  {loc}: {err['msg']}", err=True)
        raise typer.Exit(2) from exc


@app.command()
def init() -> None:
    """Create the data folder, the database (or migrate it) and data/profile.md."""
    settings = _load_settings()
    for folder in (settings.data_dir, settings.snapshots_dir, settings.logs_dir):
        folder.mkdir(parents=True, exist_ok=True)
    configure_logging(settings.logs_dir)

    engine = make_engine(settings.db_path)
    try:
        migrate(engine)
        revision = current_revision(engine)
    finally:
        engine.dispose()
    typer.echo(f"Database ready: {settings.db_path} (schema {revision})")

    if settings.profile_path.exists():
        typer.echo(f"Profile kept:   {settings.profile_path}")
    else:
        template = files("radar.profile").joinpath("template.md").read_text(encoding="utf-8")
        settings.profile_path.write_text(template, encoding="utf-8")
        typer.echo(f"Profile added:  {settings.profile_path} (describe your product there)")

    typer.echo("Next: run `radar doctor` to check the rest of your setup.")


@app.command()
def doctor(
    offline: Annotated[
        bool, typer.Option("--offline", help="Skip checks that use the network.")
    ] = False,
) -> None:
    """Check Python, config, database, API key, email transport, DNS and the public URL."""
    ctx = load_context(online=not offline)
    try:
        results = run_checks(ctx)
    finally:
        ctx.http.close()

    width = max(len(r.name) for r in results)
    colors = {
        Status.OK: typer.colors.GREEN,
        Status.WARN: typer.colors.YELLOW,
        Status.FAIL: typer.colors.RED,
        Status.SKIP: None,
    }
    for r in results:
        typer.secho(f"{_SYMBOLS[r.status]} {r.name:<{width}}  {r.detail}", fg=colors[r.status])

    failed = sum(r.status is Status.FAIL for r in results)
    warned = sum(r.status is Status.WARN for r in results)
    typer.echo(f"\n{failed} failed, {warned} warnings.")
    if failed:
        raise typer.Exit(1)


@app.command()
def version() -> None:
    """Print the Radar version."""
    typer.echo(__version__)


# --- helpers -------------------------------------------------------------------------------


def _open(settings: Settings) -> Engine:
    configure_logging(settings.logs_dir)
    return open_db(settings.db_path)


def _fail(message: str) -> typer.Exit:
    typer.secho(message, fg=typer.colors.RED, err=True)
    return typer.Exit(1)


# --- run and ui ----------------------------------------------------------------------------


@app.command()
def run(
    all_sources: Annotated[
        bool, typer.Option("--all", help="Fetch every approved source, due or not.")
    ] = False,
    competitor: Annotated[
        list[int] | None, typer.Option("--competitor", "-C", help="Only this competitor id.")
    ] = None,
    source: Annotated[
        list[int] | None, typer.Option("--source", "-s", help="Only this source id (any schedule).")
    ] = None,
) -> None:
    """Run the pipeline now, in the foreground. By default fetches only sources that are due."""
    settings = _load_settings()
    engine = _open(settings)
    run_id = pipeline.start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        competitor_ids=competitor,
        source_ids=source,
        force=all_sources,
        background=False,
    )
    if run_id is None:
        raise _fail("Another run is in progress; try again when it finishes.")
    _report_run(engine, run_id)


@app.command()
def stage(
    name: Annotated[str, typer.Argument(help="Stage to run, e.g. detect.")],
) -> None:
    """Run a single stage over everything pending for it (e.g. `radar stage detect`)."""
    settings = _load_settings()
    try:
        chosen = stage_named(name)
    except KeyError as exc:
        raise _fail(str(exc.args[0])) from exc
    engine = _open(settings)
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False, stages=[chosen]
    )
    if run_id is None:
        raise _fail("Another run is in progress; try again when it finishes.")
    _report_run(engine, run_id)


@app.command()
def discover(
    competitor_ids: Annotated[list[int], typer.Argument(help="Competitor ids.")],
) -> None:
    """Find sources for competitors. They are proposed; approve them with `radar source
    approve` or on the Competitors page."""
    settings = _load_settings()
    engine = _open(settings)
    try:
        run_id = pipeline.discover(engine, settings, competitor_ids, background=False)
    except repo.RepoError as exc:
        raise _fail(str(exc)) from exc
    if run_id is None:
        raise _fail("Another run is in progress; try again when it finishes.")
    _report_run(engine, run_id)
    with Session(engine) as session:
        for competitor_id in competitor_ids:
            proposed = [
                s for s in repo.sources_for(session, competitor_id)
                if s.status is SourceStatus.PROPOSED
            ]  # fmt: skip
            typer.echo(f"\nCompetitor {competitor_id}: {len(proposed)} proposed")
            for s in proposed:
                typer.echo(f"{s.id:>4}  {s.label.value:<12} {s.kind.value:<8} {s.url}")
                typer.echo(f"      {s.reason}")
    typer.echo("\nApprove with: radar source approve <ids>")


def _report_run(engine: Engine, run_id: int) -> None:
    progress = pipeline.run_progress(engine, run_id)
    assert progress is not None
    for row in progress.stages:
        line = f"{row.stage:<10} {row.done}/{row.total} done, {row.failed} failed"
        if row.note:
            line += f" ({row.note})"
        typer.echo(line)
    cost = f", OpenAI cost ${progress.run.cost_usd:.4f}" if progress.run.cost_usd else ""
    typer.echo(f"Run {run_id}: {progress.run.status.value}{cost}")
    if progress.run.error:
        typer.echo(progress.run.error, err=True)
    if progress.run.status in (RunStatus.FAILED, RunStatus.PARTIAL):
        raise typer.Exit(1)


def _ui_args(port: int, host: str) -> list[str]:
    args = [sys.executable, "-m", "streamlit", "run", str(UI_SCRIPT)]
    args += ["--server.port", str(port), "--server.address", host]
    args += ["--server.headless", "true", "--browser.gatherUsageStats", "false"]
    for key, value in UI_THEME.items():
        args += [f"--{key}", value]
    return args


@app.command()
def ui(
    port: Annotated[int, typer.Option(help="Port for the web UI.")] = 8501,
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "localhost",
) -> None:
    """Open the web UI (Streamlit) on localhost."""
    settings = _load_settings()
    _open(settings).dispose()  # migrate before the UI starts
    raise typer.Exit(subprocess.call(_ui_args(port, host)))


@app.command()
def serve(
    host: Annotated[
        str, typer.Option(help="Interface for the UI and link service (0.0.0.0 in Docker).")
    ] = "127.0.0.1",
    ui_port: Annotated[int, typer.Option(help="Port for the web UI.")] = 8501,
    links_port: Annotated[int, typer.Option(help="Port for the link service.")] = 8600,
    no_ui: Annotated[bool, typer.Option("--no-ui", help="Do not start the web UI.")] = False,
) -> None:
    """Run Radar: the scheduler, the link service and the web UI, until stopped."""
    settings = _load_settings()
    engine = _open(settings)  # migrate once, before the children start
    links_cmd = [sys.executable, "-m", "radar", "links", "--host", host]
    commands: dict[str, list[str]] = {}
    if Secrets().link_secret is None:
        typer.secho("LINK_SECRET is not set in .env: not starting the link service, so links "
                    "in emails will not work.", fg=typer.colors.YELLOW, err=True)  # fmt: skip
    else:
        commands["link service"] = [*links_cmd, "--port", str(links_port)]
    if not no_ui:
        commands["web UI"] = _ui_args(ui_port, host)
    children = {name: subprocess.Popen(cmd) for name, cmd in commands.items()}

    def stop(*_: object) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    sched = scheduler.build(engine, settings, blocking=False)
    sched.start()
    every = settings.schedule.tick_minutes
    typer.echo(f"Scheduler: checking for due sources and digests every {every} minutes")
    if "link service" in commands:
        typer.echo(f"Link service on http://{host}:{links_port}")
    if not no_ui:
        typer.echo(f"Web UI on http://{host}:{ui_port}")
    code = 0
    try:
        while True:
            exited = [(n, p.returncode) for n, p in children.items() if p.poll() is not None]
            if exited:
                name, rc = exited[0]
                typer.secho(f"The {name} stopped (exit code {rc}); stopping Radar.",
                            fg=typer.colors.RED, err=True)  # fmt: skip
                code = 1
                break
            time.sleep(1)
    except KeyboardInterrupt:
        typer.echo("Stopping Radar…")
    finally:
        sched.shutdown(wait=False)
        for p in children.values():
            if p.poll() is None:
                p.terminate()
        for p in children.values():
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
    raise typer.Exit(code)


@app.command(name="eval")
def eval_(
    cases: Annotated[Path, typer.Option(help="Folder with the labelled cases.")] = Path(
        "evals/cases"
    ),
    out: Annotated[Path, typer.Option(help="Where to write the results.")] = Path(
        "evals/results.md"
    ),
    only: Annotated[
        list[str] | None,
        typer.Option("--only", help="Run only this section: detect, classify, cluster, relevance."),
    ] = None,
) -> None:
    """Run the evals on the labelled cases and write a results table. Classify, cluster
    and relevance call OpenAI (they cost a little; see the cost line in the results)."""
    from radar import evals
    from radar.llm.client import default_llm

    settings = _load_settings()
    sections = only or list(evals.SECTIONS)
    unknown = sorted(set(sections) - set(evals.SECTIONS))
    if unknown:
        raise _fail(f"Unknown section {', '.join(unknown)}; sections: {', '.join(evals.SECTIONS)}")
    if not cases.is_dir():
        raise _fail(f"No cases folder at {cases} (run from the repository root, or pass --cases)")
    ready = Secrets().openai_api_key is not None and bool(settings.models.small)
    report = evals.run_evals(
        cases, settings, llm_factory=default_llm if ready else None, only=sections,
        progress=lambda name: typer.echo(f"Running {name}..."),
    )  # fmt: skip
    text = evals.to_markdown(report, date=f"{utcnow():%Y-%m-%d}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    typer.echo("")
    for section in report.sections:
        if section.skipped:
            typer.echo(f"{section.name:<10} skipped: {section.skipped}")
        for metric, value in section.metrics:
            typer.echo(f"{section.name:<10} {metric}: {value}")
    typer.echo(f"\nOpenAI cost: ${report.cost_usd:.4f}. Results in {out}")


@app.command()
def demo(
    directory: Annotated[
        Path, typer.Option("--dir", help="Folder for the demo data (rebuilt on each run).")
    ] = Path("data-demo"),
    port: Annotated[int, typer.Option(help="Port for the web UI.")] = 8501,
    no_ui: Annotated[bool, typer.Option("--no-ui", help="Only build the data.")] = False,
) -> None:
    """Try Radar without keys: build a synthetic dataset (fictional competitors, events,
    runs) in its own folder and open the web UI on it. Your real data is not touched."""
    from radar import demo as demo_data

    settings = _load_settings()
    try:
        engine = demo_data.build(directory, settings, utcnow())
    except demo_data.DemoError as exc:
        raise _fail(str(exc)) from exc
    engine.dispose()
    typer.echo(
        f"Demo data in {directory}/: {len(demo_data.COMPETITORS)} fictional competitors, "
        f"{len(demo_data.SOURCES)} sources, {len(demo_data.EVENTS)} events."
    )
    if no_ui:
        typer.echo(f"Open it with: RADAR_DATA_DIR={directory} radar ui")
        return
    env = {**os.environ, "RADAR_DATA_DIR": str(directory.resolve())}
    raise typer.Exit(subprocess.call(_ui_args(port, "localhost"), env=env))


@app.command()
def purge() -> None:
    """Apply retention now: delete old snapshots and events (the scheduler does this daily)."""
    settings = _load_settings()
    engine = _open(settings)
    done = pipeline.purge(engine, settings, utcnow())
    r = settings.retention
    typer.echo(
        f"Deleted {done.snapshots} snapshots older than {r.snapshot_days} days "
        f"({done.files} files) and {done.events} events older than {r.event_days} days."
    )


RUN_STATUS = {
    RunStatus.RUNNING: "running",
    RunStatus.DONE: "done",
    RunStatus.PARTIAL: "partial",
    RunStatus.FAILED: "failed",
    RunStatus.CANCELLED: "cancelled",
    RunStatus.STOPPED_BUDGET: "stopped: budget",
    RunStatus.INTERRUPTED: "interrupted",
    RunStatus.SKIPPED: "skipped",
}


def _duration(d: timedelta | None) -> str:
    if d is None:
        return "-"
    seconds = int(d.total_seconds())
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


@app.command()
def runs(
    limit: Annotated[int, typer.Option("--limit", "-n", help="How many runs to list.")] = 15,
) -> None:
    """List recent runs with what they did, and this month's cost."""
    settings = _load_settings()
    engine = _open(settings)
    now = utcnow()
    totals = pipeline.month_totals(engine, settings.limits.max_usd_per_month, now)
    typer.echo(f"This month: OpenAI ${totals.cost_usd:.2f} of ${totals.budget_usd:.2f}, "
               f"{totals.emails_sent} emails sent")  # fmt: skip
    if not scheduler.is_running(settings, now):
        typer.echo("The scheduler is not running (start it with `radar serve`).")
    rows = pipeline.recent_runs(engine, limit)
    if not rows:
        typer.echo("No runs yet.")
        return
    typer.echo(
        f"{'id':>5}  {'started (UTC)':<16} {'trigger':<9} {'took':>7} {'fetched':>7} "
        f"{'changes':>7} {'events':>7} {'emails':>6} {'cost':>7}  status"
    )
    for r in rows:
        events = f"{r.events_new}/{r.events_merged}"
        typer.echo(
            f"{r.run.id:>5}  {r.run.started_at:%Y-%m-%d %H:%M} {r.run.trigger.value:<9} "
            f"{_duration(r.duration):>7} {r.sources_fetched:>7} {r.changes:>7} {events:>7} "
            f"{r.emails:>6} {r.run.cost_usd:>7.4f}  {RUN_STATUS.get(r.run.status, r.run.status)}"
        )


@app.command()
def links(
    port: Annotated[int, typer.Option(help="Port for the link service.")] = 8600,
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "127.0.0.1",
) -> None:
    """Serve the pages behind email links (confirm, unsubscribe) on email.public_base_url."""
    import uvicorn

    from radar.links.app import create_app

    settings = _load_settings()
    engine = _open(settings)
    try:
        web = create_app(settings, engine)
    except RuntimeError as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"Link service on http://{host}:{port} (links in emails use "
               f"{settings.email.public_base_url})")  # fmt: skip
    uvicorn.run(web, host=host, port=port, log_level="warning", proxy_headers=True)


# --- recipients ----------------------------------------------------------------------------

RECIPIENT_STATUS = {
    RecipientStatus.PENDING: "pending confirmation",
    RecipientStatus.ACTIVE: "active",
    RecipientStatus.UNSUBSCRIBED: "unsubscribed",
    RecipientStatus.BOUNCED: "bounced",
}


@recipient_app.command("add")
def recipient_add(email: str) -> None:
    """Add an address and email it a confirmation link (double opt-in)."""
    settings = _load_settings()
    engine = _open(settings)
    try:
        added = pipeline.add_recipient(engine, settings, email)
    except repo.RepoError as exc:
        raise _fail(str(exc)) from exc
    if added.confirmation_sent:
        typer.echo(f"Added {added.email} (id {added.recipient_id}); confirmation email sent.")
    else:
        typer.echo(f"Added {added.email} (id {added.recipient_id}), but the confirmation was "
                   f"not sent: {added.problem}")  # fmt: skip
        typer.echo(f"Fix it, then run `radar recipient resend {added.recipient_id}`.")


@recipient_app.command("list")
def recipient_list() -> None:
    """List recipients with status, owner and digest schedule."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        recipients = repo.list_recipients(session)
        if not recipients:
            typer.echo("No recipients yet. Add one with `radar recipient add you@example.com`.")
            return
        for r in recipients:
            owner = " (owner)" if r.is_owner else ""
            schedule = notify.schedule_label(r) or "digest off"
            typer.echo(f"{r.id:>3}  {r.email}{owner}  {RECIPIENT_STATUS[r.status]}  {schedule}")


@recipient_app.command("resend")
def recipient_resend(recipient_id: int) -> None:
    """Send the confirmation email again."""
    settings = _load_settings()
    engine = _open(settings)
    try:
        pipeline.resend_confirmation(engine, settings, recipient_id)
    except (repo.RepoError, MailerNotConfigured, TransportError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo("Confirmation email sent.")


@recipient_app.command("owner")
def recipient_owner(recipient_id: int) -> None:
    """Make a confirmed recipient the owner (gets system emails)."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            repo.set_owner(session, recipient_id)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Recipient {recipient_id} is now the owner.")


@recipient_app.command("test")
def recipient_test(
    recipient_id: int,
    instant: Annotated[
        bool, typer.Option("--instant", help="Send a test instant alert instead of a digest")
    ] = False,
) -> None:
    """Email a test digest (or instant alert) to a confirmed recipient."""
    settings = _load_settings()
    engine = _open(settings)
    send = pipeline.send_test_instant if instant else pipeline.send_test_digest
    try:
        subject = send(engine, settings, recipient_id)
    except (repo.RepoError, MailerNotConfigured, TransportError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"Sent: {subject}")


@recipient_app.command("remove")
def recipient_remove(
    recipient_id: int,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation.")] = False,
) -> None:
    """Remove a recipient and their email history."""
    if not yes:
        typer.confirm(f"Remove recipient {recipient_id}?", abort=True)
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            repo.remove_recipient(session, recipient_id)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Removed recipient {recipient_id}")


# --- competitors ---------------------------------------------------------------------------


@competitor_app.command("add")
def competitor_add(
    name: str,
    domain: str,
    priority: Annotated[Priority, typer.Option(help="high, normal or low.")] = Priority.NORMAL,
    notes: Annotated[str, typer.Option()] = "",
) -> None:
    """Add a competitor by name and domain, e.g. `radar competitor add Acme acme.io`."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            c = repo.add_competitor(
                session,
                name=name,
                domain=domain,
                priority=priority,
                notes=notes,
                max_competitors=settings.limits.max_competitors,
            )
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Added competitor {c.id}: {c.name} ({c.domain}, {c.priority.value})")
    typer.echo(f"Find its sources with: radar discover {c.id}")


@competitor_app.command("list")
def competitor_list() -> None:
    """List competitors with source counts and health."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        rows = repo.competitors_overview(session)
    if not rows:
        typer.echo("No competitors yet. Add one: radar competitor add <name> <domain>")
        return
    for o in rows:
        c = o.competitor
        typer.echo(
            f"{c.id:>3}  {c.name:<20} {c.domain:<24} {c.priority.value:<7} {c.status.value:<7}"
            f" {o.sources} sources ({o.broken} broken, {o.proposed} proposed)  health: {o.health}"
        )


def _set_competitor_status(competitor_id: int, status: CompetitorStatus) -> None:
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            repo.set_competitor_status(session, competitor_id, status)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Competitor {competitor_id}: {status.value}")


@competitor_app.command("pause")
def competitor_pause(competitor_id: int) -> None:
    """Stop fetching a competitor's sources until resumed."""
    _set_competitor_status(competitor_id, CompetitorStatus.PAUSED)


@competitor_app.command("resume")
def competitor_resume(competitor_id: int) -> None:
    """Fetch a paused competitor's sources again."""
    _set_competitor_status(competitor_id, CompetitorStatus.ACTIVE)


@competitor_app.command("remove")
def competitor_remove(
    competitor_id: int,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation.")] = False,
) -> None:
    """Remove a competitor with its sources, snapshots and events."""
    if not yes:
        typer.confirm(f"Remove competitor {competitor_id} and all its data?", abort=True)
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            repo.remove_competitor(session, competitor_id)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Removed competitor {competitor_id}")


# --- sources -------------------------------------------------------------------------------


@source_app.command("add")
def source_add(
    competitor_id: int,
    url: str,
    label: Annotated[
        SourceLabel, typer.Option("--type", "-t", help="What the page is.")
    ] = SourceLabel.OTHER,
) -> None:
    """Add a source by hand. Radar checks it is reachable, allowed and readable."""
    settings = _load_settings()
    engine = _open(settings)
    try:
        source, note = pipeline.add_source(
            engine, settings, competitor_id=competitor_id, url=url, label=label
        )
    except (pipeline.SourceRejected, repo.RepoError) as exc:
        raise _fail(str(exc)) from exc
    typer.echo(f"Added source {source.id}: {source.url} ({source.kind.value}, approved)")
    if note:
        typer.echo(note)


@source_app.command("list")
def source_list(competitor_id: int) -> None:
    """List a competitor's sources."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            repo.get_competitor(session, competitor_id)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
        sources = repo.sources_for(session, competitor_id)
    if not sources:
        typer.echo("No sources yet. Add one: radar source add <competitor id> <url> --type blog")
    for s in sources:
        fetched = s.last_fetched_at.strftime("%Y-%m-%d %H:%M") if s.last_fetched_at else "never"
        typer.echo(
            f"{s.id:>4}  {s.status.value:<9} {s.label.value:<12} {s.kind.value:<8}"
            f" {s.url}  (fetched {fetched})"
        )
        if s.last_error:
            typer.echo(f"      last error: {s.last_error}")


@source_app.command("approve")
def source_approve(source_ids: list[int]) -> None:
    """Approve proposed sources (robots.txt is checked first)."""
    settings = _load_settings()
    engine = _open(settings)
    try:
        refused = pipeline.approve_sources(engine, settings, source_ids)
    except repo.RepoError as exc:
        raise _fail(str(exc)) from exc
    for message in refused:
        typer.secho(message, fg=typer.colors.YELLOW)
    typer.echo(f"Approved {len(source_ids) - len(refused)} of {len(source_ids)}")


@source_app.command("reject")
def source_reject(source_ids: list[int]) -> None:
    """Reject sources so they are never fetched."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            n = repo.set_source_status(session, source_ids, SourceStatus.REJECTED)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Rejected {n}")


@source_app.command("remove")
def source_remove(source_ids: list[int]) -> None:
    """Remove sources with their snapshots."""
    settings = _load_settings()
    with Session(_open(settings)) as session:
        try:
            n = repo.remove_sources(session, source_ids)
        except repo.RepoError as exc:
            raise _fail(str(exc)) from exc
    typer.echo(f"Removed {n}")
