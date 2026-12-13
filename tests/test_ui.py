"""Competitors page in Streamlit's AppTest: loads, adds a competitor, shows its sources."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

from sqlmodel import Session, select
from streamlit.testing.v1 import AppTest

from radar.db import repo
from radar.db.models import LLMCall, Run, RunStage, StageItem
from radar.db.session import open_db
from radar.db.types import utcnow
from radar.enums import (
    FetchMethod,
    ItemStatus,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
)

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


def raw_changes(at: AppTest) -> AppTest:
    next(t for t in at.toggle if t.label == "Raw changes").set_value(True).run()
    return at


def test_events_page_raw_changes_view(tmp_path: Path) -> None:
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

    at = raw_changes(AppTest.from_file(EVENTS, default_timeout=30).run())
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
    assert "No events yet" in page_text(at)
    assert any(b.label == "Run now" for b in at.button)


def test_events_page_raw_changes_show_type_summary_and_dropped(tmp_path: Path) -> None:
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

    at = raw_changes(AppTest.from_file(EVENTS, default_timeout=30).run())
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


# --- step 6: events, instant settings, mutes, profile --------------------------------------


def scored_events(tmp_path: Path) -> tuple[int, int]:
    """Two events: one scored 85 (instant), one 20 (below the digest floor)."""
    import json

    from radar.db.models import Event
    from radar.db.types import utcnow
    from radar.enums import EventType
    from tests.test_notify import competitor_with_source, event

    engine = open_db(tmp_path / "data" / "radar.db")
    sid = competitor_with_source(engine, fetched=None)
    now = utcnow()
    hot = event(engine, sid, "Launched Stripe Connect", at=now, score=85,
                reason="You list marketplace payouts as a key feature.")  # fmt: skip
    cold = event(engine, sid, "Hiring in Berlin", event_type=EventType.HIRING,
                 at=now - timedelta_days(2), score=20)  # fmt: skip
    with Session(engine) as s:
        ev = s.get(Event, hot)
        assert ev is not None
        ev.score_parts_json = json.dumps(
            {"parts": {"type": 0.35, "overlap": 0.28, "credibility": 0.1, "priority": 0.06,
                       "novelty": 0.1}, "matched_profile_terms": ["marketplace payouts"]}
        )  # fmt: skip
        s.add(ev)
        s.commit()
    return hot, cold


def timedelta_days(n: int) -> object:
    from datetime import timedelta

    return timedelta(days=n)


def test_events_page_lists_scored_events_with_filters_and_detail(tmp_path: Path) -> None:
    scored_events(tmp_path)
    at = AppTest.from_file(EVENTS, default_timeout=30).run()
    assert not at.exception
    df = at.dataframe[0].value
    assert list(df["Event"]) == ["Launched Stripe Connect", "Hiring in Berlin"]
    assert list(df["Score"]) == [85, 20]
    assert list(df["Sources"]) == ["1 source", "1 source"]
    assert "2 events from 1 competitors" in page_text(at)

    at.selectbox[0].set_value("Instant").run()
    assert list(at.dataframe[0].value["Event"]) == ["Launched Stripe Connect"]
    at.selectbox[0].set_value("Below digest").run()
    assert list(at.dataframe[0].value["Event"]) == ["Hiring in Berlin"]


def test_events_detail_actions(tmp_path: Path) -> None:
    from radar.db.models import Event, Feedback, Mute
    from radar.settings import Settings

    hot, _ = scored_events(tmp_path)
    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        r = repo.add_recipient(s, "a@example.com", Settings())
        assert r.id is not None
        repo.confirm_recipient(s, r.id, r.created_at)

    at = AppTest.from_file(EVENTS, default_timeout=30)
    at.session_state["events.selected"] = hot  # AppTest can't click a dataframe row
    at.run()
    assert not at.exception
    text = "\n".join(str(h.body) for h in at.get("html"))
    assert "<mark>marketplace payouts</mark>" in text and "Profile overlap" in text

    next(b for b in at.button if b.label == "\U0001f44e Not useful").click().run()
    assert "fewer updates like this" in page_text(at)
    next(b for b in at.button if b.label == "Mute Feature for Acme").click().run()
    assert "Muted Feature updates from Acme for 1 recipients" in page_text(at)
    with Session(engine) as s:
        [fb] = s.exec(select(Feedback)).all()
        [mute] = s.exec(select(Mute)).all()
    assert fb.value == -1 and fb.recipient_id is None and mute.competitor_id == 1

    next(b for b in at.button if b.label == "Mark as noise").click().run()
    assert not at.exception
    with Session(engine) as s:
        ev = s.get(Event, hot)
        assert ev is not None and ev.noise_flag
    assert list(at.dataframe[0].value["Event"]) == ["Hiring in Berlin"]


def test_alerts_page_instant_settings_mutes_and_test_alert(tmp_path: Path) -> None:
    from radar.enums import EventType
    from radar.settings import Settings

    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        r = repo.add_recipient(s, "a@example.com", Settings())
        assert r.id is not None and c.id is not None
        repo.confirm_recipient(s, r.id, r.created_at)
        repo.add_mute(s, r.id, competitor_id=c.id, event_type=EventType.HIRING)
        rid = r.id

    at = AppTest.from_file(ALERTS, default_timeout=30).run()
    assert not at.exception
    assert any(b.label == "Send test instant alert" for b in at.button)
    assert any(b.label.startswith("Acme · Hiring") for b in at.button)

    next(t for t in at.toggle if t.label == "Instant alerts on").set_value(False)
    next(sl for sl in at.slider if sl.label == "Threshold").set_value(80)
    at.number_input[0].set_value(2)
    next(b for b in at.button if b.label == "Save instant settings").click().run()
    assert not at.exception
    with Session(engine) as s:
        got = repo.get_recipient(s, rid)
    assert (got.instant_on, got.instant_threshold, got.daily_cap) == (False, 80, 2)

    next(b for b in at.button if b.label.startswith("Acme · Hiring")).click().run()
    at.text_input[1].input("webinar")
    next(b for b in at.button if b.label == "Mute").click().run()
    assert not at.exception
    with Session(engine) as s:
        assert [label for _, label in repo.mutes_for(s, rid)] == ["keyword: webinar"]


PROFILE = str(Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "pages" / "profile.py")


def test_profile_page_saves_text_weights_and_restores(tmp_path: Path) -> None:
    from radar.enums import EventType
    from radar.profile import store
    from radar.settings import Settings

    at = AppTest.from_file(PROFILE, default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "Your product"
    assert "## Key features" in at.text_area[0].value

    at.text_area[0].input("# Payouts\n\nMarketplace payouts.\n")
    next(b for b in at.button if b.label == "Save").click().run()
    assert not at.exception and "Saved." in page_text(at)
    settings = Settings()
    assert settings.profile_path.read_text() == "# Payouts\n\nMarketplace payouts.\n"

    hiring = next(sc for sc in at.segmented_control if sc.label == "Hiring")
    hiring.set_value(3)
    next(b for b in at.button if b.label == "Save weights").click().run()
    engine = open_db(tmp_path / "data" / "radar.db")
    assert store.current(engine, settings).weight(EventType.HIRING) == 3

    restore = [b for b in at.button if b.label == "Restore"]
    assert restore
    restore[-1].click().run()  # the oldest: the template
    assert not at.exception and "Restored" in page_text(at)
    assert "## Key features" in settings.profile_path.read_text()


def test_app_shell_has_profile_page() -> None:
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    at.switch_page(PROFILE).run()  # type: ignore[attr-defined]
    assert at.title[0].value == "Your product"


def test_find_more_sources_button_and_discovery_progress(tmp_path: Path) -> None:
    engine = open_db(tmp_path / "data" / "radar.db")
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        competitor_id = c.id

    at = AppTest.from_file(PAGE, default_timeout=30)
    at.session_state["competitors.selected"] = competitor_id
    at.run()
    assert not at.exception
    find = next(b for b in at.button if b.label == "Find more sources")
    assert not find.disabled
    assert "Use Find more sources" in page_text(at)

    # A discovery for this competitor is running: progress shows, the button waits.
    with Session(engine) as s:
        s.add(
            Run(
                trigger=RunTrigger.MANUAL, params_json=json.dumps({"discover_ids": [competitor_id]})
            )
        )
        s.commit()
    at.run()
    assert not at.exception
    assert "Looking for sources on acme.io…" in page_text(at)
    assert next(b for b in at.button if b.label == "Find more sources").disabled


RUNS = str(Path(__file__).resolve().parents[1] / "src" / "radar" / "ui" / "pages" / "runs.py")


def test_runs_page_empty() -> None:
    at = AppTest.from_file(RUNS, default_timeout=30).run()
    assert not at.exception
    assert at.title[0].value == "Runs"
    assert "No runs yet" in page_text(at)
    assert "The scheduler is not running" in page_text(at)
    assert [m.value for m in at.metric] == ["No sources", "USD 0.00", "0"]
    assert any(b.label == "Run now" for b in at.button)


def test_runs_page_table_details_and_budget(tmp_path: Path) -> None:
    engine = open_db(tmp_path / "data" / "radar.db")
    now = utcnow()
    with Session(engine) as s:
        c = repo.add_competitor(s, name="Acme", domain="acme.io")
        assert c.id is not None
        src = repo.add_source(s, competitor_id=c.id, url="https://acme.io/changelog",
                              kind=SourceKind.PAGE, method=FetchMethod.PAGE,
                              label=SourceLabel.CHANGELOG)  # fmt: skip
        run = Run(trigger=RunTrigger.SCHEDULED, status=RunStatus.STOPPED_BUDGET,
                  started_at=now - timedelta(minutes=3), finished_at=now,
                  cost_usd=0.0123)  # fmt: skip
        s.add(run)
        s.flush()
        assert run.id is not None
        s.add(RunStage(run_id=run.id, stage="discover", status=RunStatus.DONE))
        s.add(RunStage(run_id=run.id, stage="fetch", status=RunStatus.PARTIAL, total=2,
                       done=1, failed=1, counts_json='{"snapshots": 1}'))  # fmt: skip
        s.add(RunStage(run_id=run.id, stage="detect", status=RunStatus.DONE, total=1, done=1,
                       counts_json='{"changes": 1}'))  # fmt: skip
        s.add(RunStage(run_id=run.id, stage="classify", status=RunStatus.SKIPPED,
                       note="Stopped: this month's OpenAI cost is $26.00"))  # fmt: skip
        s.add(StageItem(run_id=run.id, stage="fetch", stage_version="1",
                        item_key=f"{src.id}:{run.id}", status=ItemStatus.FAILED,
                        error="HTTP 503"))  # fmt: skip
        s.add(LLMCall(stage="classify", model="m", prompt_version="v", cost_usd=26.0))
        s.commit()
        run_id = run.id

    at = AppTest.from_file(RUNS, default_timeout=30).run()
    assert not at.exception
    assert "budget (USD 25.00) is spent" in at.warning[0].value
    assert at.metric[0].value == "Due now"
    [table] = at.dataframe
    row = table.value.iloc[0]
    assert (row["Trigger"], row["Duration"], row["Sources fetched"], row["Changes"]) == (
        "Scheduled",
        "3m 00s",
        1,
        1,
    )
    assert row["Status"].endswith("Stopped: budget")

    at.session_state["runs.selected"] = run_id  # AppTest can't click a dataframe row
    at.run()
    text = page_text(at)
    assert f"Run {run_id}" in [h.value for h in at.subheader]
    assert "**Fetch** 1/2, 1 failed" in text and "Discover" not in text
    assert "Stopped: this month's OpenAI cost is $26.00" in text
    assert "changes 1" in text
    failures = at.dataframe[1].value
    assert list(failures["Item"]) == ["https://acme.io/changelog"]
    assert list(failures["Error"]) == ["HTTP 503"]
