"""Step 8 operations: Resend transport, the owner's budget warning, retention, stage counts
on runs, and the serve, runs and purge commands."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select
from typer.testing import CliRunner

from radar import pipeline
from radar.cli import app
from radar.db.models import (
    CandidateEvent,
    Change,
    EmailSend,
    Event,
    EventSource,
    LLMCall,
    Run,
    Snapshot,
)
from radar.db.session import open_db
from radar.db.types import utcnow
from radar.enums import EmailKind, RunStatus, RunTrigger
from radar.llm.client import month_start
from radar.mail.transport import (
    OutgoingEmail,
    ResendTransport,
    SmtpTransport,
    TransportError,
    default_transport,
    transport_problem,
)
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from tests import fakellm, fakemail
from tests.fakellm import FakeBackend, classification
from tests.fakemail import FakeTransport
from tests.fakeweb import FakeWeb
from tests.test_mail import email_settings
from tests.test_notify import competitor_with_source, event, recipient
from tests.test_scheduler import page

MSG = OutgoingEmail(to="r@example.org", subject="Hi", html="<p>Hi</p>", text="Hi",
                    unsubscribe_url="https://links.example.com/u/one-click/t")  # fmt: skip


# --- Resend --------------------------------------------------------------------------------


def resend(tmp_path: Path, handler: Any) -> ResendTransport:
    return ResendTransport(email_settings(tmp_path, transport="resend"), "re_test_key",
                           http_transport=httpx.MockTransport(handler))  # fmt: skip


def test_resend_sends_json_with_headers(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"})

    result = asyncio.run(resend(tmp_path, handler).send(MSG))
    assert result.accepted and result.provider_message_id == "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"
    [request] = seen
    assert str(request.url) == "https://api.resend.com/emails"
    assert request.headers["Authorization"] == "Bearer re_test_key"
    body = json.loads(request.content)
    assert body["from"] == "Asha via Radar <alerts@radar.example.com>"
    assert body["to"] == ["r@example.org"] and body["reply_to"] == "asha@example.com"
    assert (body["subject"], body["html"], body["text"]) == ("Hi", "<p>Hi</p>", "Hi")
    assert body["headers"] == {
        "List-Unsubscribe": "<https://links.example.com/u/one-click/t>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        "Auto-Submitted": "auto-generated",
    }


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(422, json={"name": "validation_error", "message": "Invalid `to`"}),
         "HTTP 422: Invalid `to`"),
        (httpx.Response(429, text="slow down"), "HTTP 429: slow down"),
    ],
)  # fmt: skip
def test_resend_errors_raise(tmp_path: Path, response: httpx.Response, message: str) -> None:
    with pytest.raises(TransportError, match=message):
        asyncio.run(resend(tmp_path, lambda _: response).send(MSG))


def test_resend_connection_error_raises(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(TransportError, match="Resend: ConnectError"):
        asyncio.run(resend(tmp_path, handler).send(MSG))


def test_transport_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = email_settings(tmp_path, transport="resend")
    assert transport_problem(settings) == "RESEND_API_KEY is not set in .env"
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    assert transport_problem(settings) is None
    assert isinstance(default_transport(settings), ResendTransport)
    smtp = email_settings(tmp_path, smtp={"host": "smtp.example.com"})
    assert isinstance(default_transport(smtp), SmtpTransport)


# --- budget warning ------------------------------------------------------------------------


def classify_run(engine: Engine, settings: Settings, transport: FakeTransport) -> Run:
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, background=False,
        stages=[stage_named("classify")], fetcher_factory=FakeWeb().factory(),
        llm_factory=fakellm.factory(FakeBackend(lambda _: classification())),
        mailer_factory=fakemail.factory(transport),
    )  # fmt: skip
    assert run_id is not None
    with Session(engine) as s:
        run = s.get(Run, run_id)
        assert run is not None
        return run


def spend(engine: Engine, usd: float) -> None:
    with Session(engine) as s:
        s.add(LLMCall(stage="classify", model="small-model", prompt_version="classify.v1",
                      cost_usd=usd, created_at=utcnow()))  # fmt: skip
        s.commit()


def test_owner_warned_once_a_month_when_budget_is_spent(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data", models={"small": "small-model"},  # type: ignore[arg-type]
                        email={"ui_url": "https://radar.example.com"})  # fmt: skip
    recipient(engine, settings, "owner@example.com")  # first confirmed: the owner
    recipient(engine, settings, "other@example.com")
    transport = FakeTransport()

    spend(engine, 1.0)  # under the monthly budget: nothing to warn about
    assert classify_run(engine, settings, transport).status is RunStatus.DONE
    assert transport.sent == []

    spend(engine, settings.limits.max_usd_per_month)
    run = classify_run(engine, settings, transport)
    assert run.status is RunStatus.STOPPED_BUDGET
    [msg] = transport.sent
    assert msg.to == "owner@example.com"
    assert msg.subject == "[Radar] Monthly AI budget reached"
    assert "USD 26.00 of its USD 25.00" in msg.text
    assert "Runs page: https://radar.example.com/runs" in msg.text

    classify_run(engine, settings, transport)  # stopped again: no second warning
    assert len(transport.sent) == 1
    with Session(engine) as s:
        [send] = s.exec(select(EmailSend)).all()
    assert send.kind is EmailKind.SYSTEM
    assert send.slot == f"budget:{month_start(utcnow()):%Y-%m}"


# --- retention -----------------------------------------------------------------------------


def test_purge_keeps_recent_and_two_newest_snapshots(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    now = utcnow()
    sid = competitor_with_source(engine)
    ages = [200, 150, 120, 100, 95]  # days; all older than 90
    with Session(engine) as s:
        for i, days in enumerate(ages):
            path = Path("snapshots") / str(sid) / f"{i}.txt"
            (settings.data_dir / path).parent.mkdir(parents=True, exist_ok=True)
            (settings.data_dir / path).write_text(f"text {i}")
            s.add(Snapshot(source_id=sid, fetched_at=now - timedelta(days=days),
                           content_hash=str(i), text_path=str(path)))  # fmt: skip
        s.commit()
        first = s.exec(select(Snapshot).where(Snapshot.content_hash == "0")).one()
        s.add(Change(source_id=sid, after_snapshot_id=first.id, added_text="kept text"))
        s.commit()

    done = pipeline.purge(engine, settings, now)
    assert (done.snapshots, done.files) == (3, 3)
    with Session(engine) as s:
        assert sorted(x.content_hash for x in s.exec(select(Snapshot)).all()) == ["3", "4"]
        change = s.exec(select(Change)).one()
    assert change.after_snapshot_id is None and change.added_text == "kept text"
    assert sorted(p.name for p in (settings.data_dir / "snapshots" / str(sid)).iterdir()) == [
        "3.txt",
        "4.txt",
    ]


def test_purge_old_events_and_their_candidates(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    now = utcnow()
    sid = competitor_with_source(engine)
    old = event(engine, sid, "Old launch", at=now - timedelta(days=800))
    new = event(engine, sid, "New launch", at=now - timedelta(days=3))
    done = pipeline.purge(engine, settings, now)
    assert done.events == 1
    with Session(engine) as s:
        assert [e.id for e in s.exec(select(Event)).all()] == [new]
        assert [c.event_id for c in s.exec(select(CandidateEvent)).all()] == [new]
        assert {e.event_id for e in s.exec(select(EventSource)).all()} == {new}
        assert len(s.exec(select(Change)).all()) == 2  # changes stay: no re-reporting
    assert old != new


# --- run counts ----------------------------------------------------------------------------


def test_stage_counts_are_stored_for_the_runs_page(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    web = FakeWeb()
    competitor_with_source(engine, fetched=None)
    for text in ("Acme", "Acme launches a brand new payments product"):
        web.html("https://acme.io/changelog", page(text))
        pipeline.start_run(engine, settings, trigger=RunTrigger.MANUAL, force=True,
                           background=False, fetcher_factory=web.factory())  # fmt: skip
    [latest, first] = pipeline.recent_runs(engine)
    assert (first.sources_fetched, first.changes) == (1, 0)
    assert (latest.sources_fetched, latest.changes) == (1, 1)
    detect = next(s for s in latest.stages if s.stage == "detect")
    assert detect.counts == {"changes": 1}


# --- commands ------------------------------------------------------------------------------

runner = CliRunner()


def test_runs_and_purge_commands(tmp_path: Path) -> None:
    empty = runner.invoke(app, ["runs"])
    assert empty.exit_code == 0, empty.output
    assert "No runs yet." in empty.output
    assert "The scheduler is not running" in empty.output
    assert runner.invoke(app, ["run"]).exit_code == 0
    listed = runner.invoke(app, ["runs"])
    assert "manual" in listed.output and "done" in listed.output
    assert "This month: OpenAI $0.00 of $25.00, 0 emails sent" in listed.output

    purged = runner.invoke(app, ["purge"])
    assert purged.exit_code == 0, purged.output
    assert "Deleted 0 snapshots older than 90 days (0 files) and 0 events" in purged.output


class StoppedChild:
    returncode = 3

    def __init__(self, cmd: list[str]) -> None:
        self.cmd = cmd

    def poll(self) -> int:
        return self.returncode

    def terminate(self) -> None: ...
    def wait(self, timeout: float) -> int:
        return self.returncode

    def kill(self) -> None: ...


def test_serve_stops_when_a_part_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[list[str]] = []

    def popen(cmd: list[str]) -> StoppedChild:
        started.append(cmd)
        return StoppedChild(cmd)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setenv("LINK_SECRET", fakemail.SECRET)
    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--ui-port", "9501"])
    assert result.exit_code == 1
    assert "stopped (exit code 3); stopping Radar" in result.output
    links, ui = started
    assert links[-6:] == ["radar", "links", "--host", "0.0.0.0", "--port", "8600"]
    assert "streamlit" in ui and "9501" in ui and "0.0.0.0" in ui
    assert open_db(tmp_path / "data" / "radar.db") is not None  # migrated before starting


def test_serve_without_link_secret_skips_the_link_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd: started.append(cmd) or StoppedChild(cmd))
    result = runner.invoke(app, ["serve"])
    assert "not starting the link service" in result.output
    assert len(started) == 1 and "streamlit" in started[0]
