"""Competitors page in Streamlit's AppTest: loads, adds a competitor, shows its sources."""

from __future__ import annotations

from pathlib import Path

from sqlmodel import Session
from streamlit.testing.v1 import AppTest

from radar.db import repo
from radar.db.session import open_db
from radar.enums import FetchMethod, SourceKind, SourceLabel, SourceStatus

PAGE = str(
    Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "pages" / "competitors.py"
)
APP = str(Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "app.py")


def page_text(at: AppTest) -> str:
    parts = [str(e.value) for e in (*at.markdown, *at.info, *at.success, *at.caption, *at.title)]
    return "\n".join(parts)


def test_app_shell_lands_on_events() -> None:
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "Events"


def test_empty_state() -> None:
    at = AppTest.from_file(PAGE, default_timeout=30).run()
    assert not at.exception
    assert "No competitors yet" in page_text(at)


def test_add_competitor_through_the_form(tmp_path: Path) -> None:
    at = AppTest.from_file(PAGE, default_timeout=30).run()
    at.text_input[0].input("Acme")
    at.text_input[1].input("https://www.acme.io/")
    save = next(b for b in at.button if b.label == "Save")
    save.click().run()
    assert not at.exception

    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        [overview] = repo.competitors_overview(s)
    assert overview.competitor.domain == "acme.io"
    assert "Added Acme" in page_text(at)
    # The new competitor is selected, so its (empty) sources view shows.
    assert any("Sources: Acme" in str(h.value) for h in at.subheader)


def test_sources_table_and_reject(tmp_path: Path) -> None:
    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        src = repo.add_source(
            s, competitor_id=c.id, url="https://acme.io/changelog", kind=SourceKind.PAGE,
            method=FetchMethod.PAGE, label=SourceLabel.CHANGELOG, status=SourceStatus.PROPOSED,
            reason="Linked from footer as 'Changelog'",
        )  # fmt: skip
        source_id, competitor_id = src.id, c.id

    at = AppTest.from_file(PAGE, default_timeout=30)
    at.session_state["competitors.selected"] = competitor_id
    at.run()
    assert not at.exception
    assert len(at.dataframe) == 1
    df = at.dataframe[0].value
    assert list(df["Status"]) == ["🔵 Proposed"]
    assert list(df["Why proposed"]) == ["Linked from footer as 'Changelog'"]
    assert any(b.label.startswith("Approve all proposed") for b in at.button)

    with Session(engine) as s:
        repo.set_source_status(s, [source_id], SourceStatus.REJECTED)  # type: ignore[list-item]
    at.run()
    assert list(at.dataframe[0].value["Status"]) == ["⚪ Rejected"]


EVENTS = str(Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "pages" / "events.py")


def test_events_page_without_competitors() -> None:
    at = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not at.exception
    assert "No competitors yet" in page_text(at)


def test_events_page_lists_changes_and_shows_detail(tmp_path: Path) -> None:
    from radar.db.models import Change

    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        src = repo.add_source(
            s, competitor_id=c.id, url="https://acme.io/pricing", kind=SourceKind.PRICING,
            method=FetchMethod.PAGE, label=SourceLabel.PRICING,
        )  # fmt: skip
        s.add(Change(source_id=src.id, added_text="Pro plan: $39 per month",
                     removed_text="Pro plan: $29 per month", size=2))  # fmt: skip
        s.commit()

    at = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df["Change"]) == ["Pro plan: $39 per month"]
    assert list(df["Source"]) == ["Pricing"]
    assert "1 changes from 1 competitors" in page_text(at)
    assert "Select a change" in page_text(at)

    at.text_input[0].input("nothing matches this").run()
    assert "No changes match" in page_text(at)


def test_events_page_empty_state_offers_run_now(tmp_path: Path) -> None:
    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        repo.add_competitor(s, name="Acme", domain="acme.io")
    at = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not at.exception
    assert "No changes yet" in page_text(at)
    assert any(b.label == "Run now" for b in at.button)
