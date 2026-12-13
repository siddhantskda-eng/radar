from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import structlog
from sqlalchemy import Engine

from radar.db.session import make_engine, migrate

SECRET_VARS = ("OPENAI_API_KEY", "LINK_SECRET", "SMTP_PASSWORD", "RESEND_API_KEY", "IMAP_PASSWORD")


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run every test in an empty folder with no Radar env vars or secrets from the host."""
    for name in list(os.environ):
        if name.startswith("RADAR_") or name in SECRET_VARS:
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RADAR_CONFIG", str(tmp_path / "config.yaml"))
    return tmp_path


def _offline(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"tests do not use the network ({request.url})", request=request)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fetcher built without a fake transport (for example by a page that starts a run in
    the background) gets one that refuses every request instead of reaching the internet."""
    monkeypatch.setattr(
        "radar.sources.web.fetcher.default_transport", lambda: httpx.MockTransport(_offline)
    )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_engine(tmp_path / "data" / "radar.db")
    migrate(eng)
    yield eng
    eng.dispose()


@pytest.fixture(autouse=True)
def reset_logging() -> Iterator[None]:
    """CLI tests configure logging to a temp folder; undo it so later tests are unaffected."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers, root.level = handlers, level
    structlog.reset_defaults()
