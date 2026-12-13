"""Command line: `radar <command>`.

Build step 1 provides `init`, `doctor` and `version`. The other commands in ARCHITECTURE.md
(serve, ui, run, stage, discover, eval, demo, purge) arrive with the steps that build them.
"""

from __future__ import annotations

import os
from importlib.resources import files
from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from radar import __version__
from radar.db.session import current_revision, make_engine, migrate
from radar.doctor import Status, load_context, run_checks
from radar.logs import configure_logging
from radar.settings import CONFIG_PATH_ENV, Settings

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    help="Radar: email alerts when your competitors ship something that matters.",
)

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
