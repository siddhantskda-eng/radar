"""Alembic environment.

At runtime `radar.db.session.migrate` passes an open connection in
`config.attributes["connection"]`. From the command line (`uv run alembic ...`, using
alembic.ini at the repo root) the database comes from the Radar settings.
"""

from alembic import context
from sqlalchemy import Connection
from sqlmodel import SQLModel

import radar.db.models  # noqa: F401  (registers the tables on SQLModel.metadata)

target_metadata = SQLModel.metadata


def _run(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,  # SQLite cannot ALTER most things; batch mode rebuilds tables
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return

    from radar.db.session import make_engine
    from radar.settings import Settings

    url = context.config.get_main_option("sqlalchemy.url")
    if url:
        from sqlalchemy import create_engine

        engine = create_engine(url)
    else:
        engine = make_engine(Settings().db_path)
    with engine.begin() as conn:
        _run(conn)


if context.is_offline_mode():
    raise SystemExit("Offline (SQL script) migrations are not supported; run them online.")
run_migrations_online()
