"""Demo mode: a synthetic dataset in its own folder, and the UI on it."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlmodel import Session, select
from streamlit.testing.v1 import AppTest
from typer.testing import CliRunner

from radar import demo, pipeline
from radar.cli import app
from radar.db.models import Competitor, Event, Source
from radar.db.session import open_db
from radar.db.types import utcnow
from radar.enums import SourceStatus
from radar.settings import Settings
from tests.test_ui import EVENTS, RUNS, page_text


def test_build_is_synthetic_and_repeatable(tmp_path: Path) -> None:
    folder = tmp_path / "data-demo"
    for _ in range(2):  # a second build replaces the first
        demo.build(folder, Settings(), utcnow()).dispose()
    engine = open_db(folder / "radar.db")
    with Session(engine) as s:
        competitors = s.exec(select(Competitor)).all()
        sources = s.exec(select(Source)).all()
        events = s.exec(select(Event)).all()
    assert len(competitors) == len(demo.COMPETITORS)
    assert all(c.domain.endswith(".example") for c in competitors)
    assert len(events) == len(demo.EVENTS)
    assert all(e.score is not None and e.reason for e in events)
    assert {s.status for s in sources} == {
        SourceStatus.APPROVED, SourceStatus.PROPOSED, SourceStatus.BROKEN,
    }  # fmt: skip
    [latest, *_] = pipeline.recent_runs(engine)
    assert latest.sources_fetched == 11 and latest.changes == 3
    assert [f.error for f in pipeline.run_failures(engine, latest.run.id)] == [  # type: ignore[arg-type]
        "HTTP 403 Forbidden"
    ]
    assert (folder / "profile.md").read_text().startswith("# About my product")


def test_refuses_a_folder_that_is_not_a_demo(tmp_path: Path) -> None:
    real = tmp_path / "data"
    real.mkdir()
    (real / "radar.db").write_text("real data")
    with pytest.raises(demo.DemoError, match="not a demo folder"):
        demo.build(real, Settings(), utcnow())
    assert (real / "radar.db").read_text() == "real data"


def test_demo_command_and_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = CliRunner().invoke(app, ["demo", "--no-ui"])
    assert result.exit_code == 0, result.output
    assert "4 fictional competitors" in result.output
    monkeypatch.setenv("RADAR_DATA_DIR", str(tmp_path / "data-demo"))

    events = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not events.exception
    titles = list(events.dataframe[0].value["Event"])
    assert titles[0] == "Launched usage-based billing with metered pricing"

    runs = AppTest.from_file(RUNS, default_timeout=30).run()
    assert not runs.exception
    assert len(runs.dataframe[0].value) == 4
    assert "No runs yet" not in page_text(runs)
