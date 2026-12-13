"""Command line: `radar <command>`.

Available: init, doctor, run, stage, ui, competitor, source, version. The other commands in
ARCHITECTURE.md (serve, discover, eval, demo, purge) arrive with the steps that
build them.
"""

from __future__ import annotations

import os
import subprocess
import sys
from importlib.resources import files
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError
from sqlalchemy import Engine
from sqlmodel import Session

from radar import __version__, pipeline
from radar.db import repo
from radar.db.session import current_revision, make_engine, migrate, open_db
from radar.doctor import Status, load_context, run_checks
from radar.enums import CompetitorStatus, Priority, RunStatus, RunTrigger, SourceLabel, SourceStatus
from radar.logs import configure_logging
from radar.pipeline.registry import stage_named
from radar.settings import CONFIG_PATH_ENV, Settings

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Radar: email alerts when your competitors ship something that matters.",
)

competitor_app = typer.Typer(no_args_is_help=True, help="Add, list, pause and remove competitors.")
source_app = typer.Typer(no_args_is_help=True, help="Add, list, approve and remove sources.")
app.add_typer(competitor_app, name="competitor")
app.add_typer(source_app, name="source")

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


@app.command()
def ui(
    port: Annotated[int, typer.Option(help="Port for the web UI.")] = 8501,
) -> None:
    """Open the web UI (Streamlit) on localhost."""
    settings = _load_settings()
    _open(settings).dispose()  # migrate before the UI starts
    args = [sys.executable, "-m", "streamlit", "run", str(UI_SCRIPT)]
    args += ["--server.port", str(port), "--server.address", "localhost"]
    args += ["--browser.gatherUsageStats", "false"]
    for key, value in UI_THEME.items():
        args += [f"--{key}", value]
    raise typer.Exit(subprocess.call(args))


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
