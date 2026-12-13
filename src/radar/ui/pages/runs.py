"""Runs page (DESIGN.md, "Page 5: Runs"): cost and schedule at a glance, Run now with live
stage progress and Cancel, and the runs table with per-stage details and failures."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import streamlit as st

from radar import pipeline, scheduler
from radar.db.types import utcnow
from radar.enums import RunStatus, RunTrigger
from radar.pipeline.runs import RunSummary, StageSummary
from radar.ui import state

SELECTED = "runs.selected"
ACTIVE_RUN = "runs.active_run"
FLASH = "runs.flash"
TABLE_VERSION = "runs.table_version"

STAGE_NAMES = {
    "discover": "Discover",
    "fetch": "Fetch",
    "detect": "Detect",
    "classify": "Classify",
    "cluster": "Cluster",
    "score": "Score",
    "notify": "Notify",
}
STATUS_LABELS = {
    RunStatus.RUNNING: "\U0001f535 Running",
    RunStatus.DONE: "\U0001f7e2 Done",
    RunStatus.PARTIAL: "\U0001f7e0 Partial",
    RunStatus.FAILED: "\U0001f534 Failed",
    RunStatus.STOPPED_BUDGET: "\U0001f7e0 Stopped: budget",
    RunStatus.CANCELLED: "\u26aa Cancelled",
    RunStatus.INTERRUPTED: "\u26aa Interrupted",
    RunStatus.SKIPPED: "\u26aa Skipped",
}
TRIGGER_LABELS = {RunTrigger.SCHEDULED: "Scheduled", RunTrigger.MANUAL: "Manual"}
EM_DASH = "\u2014"

settings = state.settings()
engine = state.engine()
tz = ZoneInfo(settings.schedule.timezone)


def flash(kind: str, message: str) -> None:
    st.session_state[FLASH] = (kind, message)


def show_flash() -> None:
    kind, message = st.session_state.pop(FLASH, (None, None))
    if kind == "success":
        st.success(message)
    elif kind == "warning":
        st.warning(message)


def when(at: datetime | None) -> str:
    return at.astimezone(tz).strftime("%-d %b %H:%M") if at else EM_DASH


def duration(d: timedelta | None) -> str:
    if d is None:
        return EM_DASH
    seconds = int(d.total_seconds())
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def stage_line(s: StageSummary) -> str:
    name = STAGE_NAMES.get(s.stage, s.stage.capitalize())
    text = f"{STATUS_LABELS.get(s.status, s.status.value)} **{name}** {s.done}/{s.total}"
    if s.failed:
        text += f", {s.failed} failed"
    if s.note:
        text += f" \u00b7 {s.note}"
    return text


def visible_stages(summary: RunSummary) -> list[StageSummary]:
    # Every run has a discover stage row; it only matters when it had competitors.
    return [s for s in summary.stages if s.stage != "discover" or s.total]


# --- header --------------------------------------------------------------------------------

st.title("Runs")
show_flash()
now = utcnow()

if not scheduler.is_running(settings, now):
    st.caption(
        "The scheduler is not running, so nothing is checked on its own. Start Radar with "
        "`radar serve`, or use Run now."
    )

totals = pipeline.month_totals(engine, settings.limits.max_usd_per_month, now)
next_at = pipeline.next_fetch_at(engine, now)
cards = st.columns(3)
if next_at is None:
    cards[0].metric("Next check", "No sources")
elif next_at <= now:
    cards[0].metric("Next check", "Due now")
else:
    cards[0].metric("Next check", when(next_at))
cards[1].metric(
    "This month's OpenAI cost",
    f"USD {totals.cost_usd:.2f}",
    f"of {totals.budget_usd:.2f} budget",
    delta_color="off",
)
cards[2].metric("Emails sent this month", totals.emails_sent)
if totals.cost_usd >= totals.budget_usd:
    st.warning(
        f"This month's OpenAI budget (USD {totals.budget_usd:.2f}) is spent. Sources are "
        "still checked and changes kept; classifying, scoring and summaries wait until next "
        "month, or until you raise `limits.max_usd_per_month` in config.yaml."
    )


# --- run now and live progress -------------------------------------------------------------


@st.fragment(run_every=1)
def live() -> None:
    progress = pipeline.latest_run(engine)
    running = progress is not None and progress.running
    left, right = st.columns([1, 4])
    if not running:
        if left.button("Run now", type="primary", help="Check every competitor now"):
            run_id = pipeline.start_run(
                engine, settings, trigger=RunTrigger.MANUAL, force=True, background=True
            )
            if run_id is None:
                flash("warning", "A run is in progress. Try again when it finishes.")
            else:
                st.session_state[ACTIVE_RUN] = run_id
            st.rerun(scope="app")
        mine = st.session_state.get(ACTIVE_RUN)
        if progress is not None and mine == progress.run.id:
            del st.session_state[ACTIVE_RUN]
            status = STATUS_LABELS.get(progress.run.status, progress.run.status.value)
            flash("success", f"Run {progress.run.id} finished: {status}.")
            st.rerun(scope="app")
        return
    assert progress is not None
    run = progress.run
    if run.cancel_requested:
        left.button("Cancelling\u2026", disabled=True)
    elif left.button("Cancel", help="Stop after the items already started"):
        pipeline.cancel(engine, run.id)  # type: ignore[arg-type]
        st.rerun(scope="fragment")
    right.markdown(
        f"Run {run.id} ({TRIGGER_LABELS[run.trigger].lower()}) started {when(run.started_at)}"
    )
    summary = pipeline.run_summary(engine, run.id)  # type: ignore[arg-type]
    for s in visible_stages(summary) if summary else []:
        st.markdown(stage_line(s))


live()


# --- runs table and details ----------------------------------------------------------------

rows = pipeline.recent_runs(engine, 50)
if not rows:
    st.info("No runs yet. Use Run now, or start Radar with `radar serve`.")
    st.stop()

st.subheader("Recent runs")
selected = st.dataframe(
    [
        {
            "Started": when(r.run.started_at),
            "Trigger": TRIGGER_LABELS[r.run.trigger],
            "Duration": duration(r.duration),
            "Sources fetched": r.sources_fetched,
            "Changes": r.changes,
            "Events new / merged": f"{r.events_new} / {r.events_merged}",
            "Emails": r.emails,
            "Cost (USD)": r.run.cost_usd,
            "Status": STATUS_LABELS.get(r.run.status, r.run.status.value),
        }
        for r in rows
    ],
    hide_index=True,
    on_select="rerun",
    selection_mode="single-row",
    key=f"runs-table-{st.session_state.get(TABLE_VERSION, 0)}",
    column_config={"Cost (USD)": st.column_config.NumberColumn("Cost (USD)", format="%.4f")},
)
picked = list(selected.selection.rows) if selected else []
if picked:
    st.session_state[SELECTED] = rows[picked[0]].run.id
shown = next((r for r in rows if r.run.id == st.session_state.get(SELECTED)), None)
if shown is None:
    st.caption("Select a run to see each stage and any failures.")
    st.stop()

run = shown.run
st.subheader(f"Run {run.id}")
st.caption(
    f"{TRIGGER_LABELS[run.trigger]} \u00b7 started {when(run.started_at)} \u00b7 "
    f"took {duration(shown.duration)} \u00b7 USD {run.cost_usd:.4f} \u00b7 "
    f"{run.input_tokens:,} input and {run.output_tokens:,} output tokens"
)
if run.error:
    st.error(run.error)
for s in visible_stages(shown):
    st.markdown(stage_line(s))
    if s.counts:
        st.caption(", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(s.counts.items())))
failures = pipeline.run_failures(engine, run.id)  # type: ignore[arg-type]
if failures:
    st.markdown("**Failures**")
    st.dataframe(
        [
            {"Stage": STAGE_NAMES.get(f.stage, f.stage), "Item": f.item, "Error": f.error}
            for f in failures
        ],
        hide_index=True,
    )
