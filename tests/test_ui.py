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
    assert list(df["Event"]) == ["Pro plan: $39 per month"]
    assert list(df["Type"]) == ["Not classified"]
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


def test_events_page_shows_type_summary_and_evidence(tmp_path: Path) -> None:
    from radar.db.models import CandidateEvent, Change
    from radar.enums import ChangeOutcome, EventType

    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        src = repo.add_source(
            s, competitor_id=c.id, url="https://acme.io/pricing", kind=SourceKind.PRICING,
            method=FetchMethod.PAGE, label=SourceLabel.PRICING,
        )  # fmt: skip
        assert src.id is not None
        kept = Change(source_id=src.id, added_text="Pro plan: $39 per month",
                      removed_text="Pro plan: $29 per month", size=2,
                      outcome=ChangeOutcome.EVENT)  # fmt: skip
        noise = Change(source_id=src.id, added_text="Menu: Docs", size=4,
                       outcome=ChangeOutcome.NOISE)  # fmt: skip
        s.add_all([kept, noise])
        s.commit()
        assert kept.id is not None
        s.add(
            CandidateEvent(
                change_id=kept.id,
                event_type=EventType.PRICING,
                title="Raised Pro plan to $39 a month",
                summary="The Pro plan now costs $39 a month, up from $29.",
                evidence_quote="Pro plan: $39 per month",
                prompt_version="classify.v1",
            )
        )
        s.commit()

    at = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df["Type"]) == ["Pricing"]
    assert list(df["Event"]) == ["Raised Pro plan to $39 a month"]
    assert list(df["Summary"]) == ["The Pro plan now costs $39 a month, up from $29."]

    show_dropped = next(t for t in at.toggle if t.label == "Show dropped")
    show_dropped.set_value(True).run()
    df = at.dataframe[0].value
    assert sorted(df["Type"]) == ["Dropped: noise", "Pricing"]


ALERTS = str(Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "pages" / "alerts.py")


def test_alerts_page_empty_with_setup_warning() -> None:
    at = AppTest.from_file(ALERTS, default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "Email alerts"
    assert any("Email is not set up yet" in str(w.value) for w in at.warning)
    assert "No recipients yet" in page_text(at)


def test_alerts_page_lists_recipients_and_saves_digest(tmp_path: Path) -> None:
    from radar.enums import DigestFrequency
    from radar.settings import Settings

    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        r = repo.add_recipient(s, "a@example.com", Settings())
        assert r.id is not None
        repo.confirm_recipient(s, r.id, r.created_at)
        rid = r.id

    at = AppTest.from_file(ALERTS, default_timeout=30).run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df["Email"]) == ["a@example.com"]
    assert list(df["Status"]) == ["Active"] and list(df["Owner"]) == ["Owner"]
    assert any(b.label == "Send test digest" for b in at.button)

    at.segmented_control[0].set_value(DigestFrequency.DAILY)
    next(b for b in at.button if b.label == "Save digest settings").click().run()
    assert not at.exception
    with Session(engine) as s:
        assert repo.get_recipient(s, rid).digest_frequency is DigestFrequency.DAILY
