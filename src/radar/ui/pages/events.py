"""Events page (DESIGN.md, "Page 1: Events").

Events are what the cluster stage makes of classified changes: one row per real-world
event, with its score, "why it matters", sources, email status and feedback. The "Raw
changes" view shows each classified change on its own, as before clustering.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from html import escape

import streamlit as st
from sqlmodel import Session

from radar import pipeline
from radar.db import repo
from radar.enums import EventType, FeedbackVia, RecipientStatus, RunTrigger, SourceKind
from radar.labels import LABEL_NAMES, TYPE_LABELS
from radar.ui import state
from radar.ui.components import changes_view
from radar.ui.components.badges import relative_time, score_chip, short_date, type_pill
from radar.ui.components.diff_view import diff_html

TABLE_VERSION = "events.table_version"  # bumped to clear the table's selection
SELECTED = "events.selected"  # the event id shown in the detail panel
SCORE_FILTERS = ("All", "Instant", "Digest", "Below digest")
PART_LABELS = {
    "type": "Type weight",
    "overlap": "Profile overlap",
    "credibility": "Source credibility",
    "priority": "Competitor priority",
    "novelty": "Novelty",
}
ENTITY_LABELS = changes_view.ENTITY_LABELS

settings = state.settings()
engine = state.engine()
THRESHOLD = settings.alerts.instant_threshold
FLOOR = settings.alerts.digest_floor


def check_interval() -> str:
    hours = settings.schedule.default_hours
    return f"{hours:g} hours" if hours != 24 else "day"


def date_bounds(value: object) -> tuple[datetime | None, datetime | None]:
    """The date_input value as a UTC [since, until) range."""
    if isinstance(value, tuple | list) and len(value) == 2:
        start, end = value
    elif isinstance(value, date):
        start = end = value
    else:
        return None, None
    since = datetime.combine(start, time.min, tzinfo=UTC) if start else None
    until = datetime.combine(end, time.min, tzinfo=UTC) + timedelta(days=1) if end else None
    return since, until


def score_band(score: int | None, band: str) -> bool:
    if band == "Instant":
        return score is not None and score >= THRESHOLD
    if band == "Digest":
        return score is not None and FLOOR <= score < THRESHOLD
    if band == "Below digest":
        return score is None or score < FLOOR
    return True


def feedback_text(row: repo.EventRow) -> str:
    parts = []
    if row.useful:
        parts.append(f"\U0001f44d {row.useful}" if row.useful > 1 else "\U0001f44d")
    if row.not_useful:
        parts.append(f"\U0001f44e {row.not_useful}" if row.not_useful > 1 else "\U0001f44e")
    return " ".join(parts)


def highlight(reason: str, terms: list[str]) -> str:
    html = escape(reason)
    for term in sorted({t for t in terms if t.strip()}, key=len, reverse=True):
        html = html.replace(escape(term), f"<mark>{escape(term)}</mark>")
    return html


def bump_table() -> None:
    st.session_state[TABLE_VERSION] = st.session_state.get(TABLE_VERSION, 0) + 1
    st.session_state.pop(SELECTED, None)


def evidence_boxes(row: repo.EventRow) -> None:
    st.caption("Evidence")
    for src in row.sources:
        removed = src.evidence_side.value == "removed"
        style = "text-decoration:line-through;color:#991B1B" if removed else ""
        name = LABEL_NAMES[src.label] if src.label else src.source.source_kind.value.title()
        if removed:
            name = f"Removed · {name}"
        quote = escape(src.source.evidence_quote)
        st.html(
            "<div style='border-left:3px solid #CBD5E1;padding:6px 10px;background:#F8FAFC;"
            "margin-bottom:6px'>"
            f"<div style='font-style:italic;{style}'>\u201c{quote}\u201d</div>"
            f"<div class='radar-muted' style='font-size:12px;margin-top:4px'>{escape(name)}"
            f" · <a href='{escape(src.source.url, quote=True)}' target='_blank' "
            "rel='noopener'>Open source</a></div></div>"
        )


def score_table(row: repo.EventRow) -> None:
    data = row.score_parts
    parts = data.get("parts")
    if not isinstance(parts, dict):
        return
    lines = [
        f"<tr><td>{escape(PART_LABELS.get(str(k), str(k)))}</td>"
        f"<td style='text-align:right'>{round(100 * float(v))}</td></tr>"
        for k, v in parts.items()
    ]
    total = row.event.score if row.event.score is not None else ""
    st.caption("Score breakdown")
    st.html(
        "<table style='font-size:13px;border-collapse:collapse;min-width:220px'>"
        + "".join(lines)
        + f"<tr style='font-weight:700;border-top:1px solid #E2E5EA'><td>Total</td>"
        f"<td style='text-align:right'>{total}</td></tr></table>"
    )


def page_diffs(row: repo.EventRow) -> None:
    for src in row.sources:
        change = src.change
        if change is None or src.source.source_kind in (SourceKind.FEED, SourceKind.NEWS):
            continue
        pricing = src.source.source_kind is SourceKind.PRICING
        label = "Show price page diff" if pricing else "Show diff"
        with st.expander(label):
            st.html(diff_html(change.added_text, change.removed_text))


def actions(row: repo.EventRow) -> None:
    event = row.event
    assert event.id is not None and row.competitor.id is not None
    cols = st.columns(2)
    message = None
    if cols[0].button("\U0001f44d Useful", key=f"useful-{event.id}"):
        with Session(engine) as session:
            repo.record_feedback(session, event_id=event.id, value=1, via=FeedbackVia.UI)
        message = "Thanks. Radar will show you more updates like this."
    if cols[1].button("\U0001f44e Not useful", key=f"not-useful-{event.id}"):
        with Session(engine) as session:
            repo.record_feedback(session, event_id=event.id, value=-1, via=FeedbackVia.UI)
        message = "Thanks. Radar will show you fewer updates like this."
    type_label = TYPE_LABELS[event.event_type]
    if st.button(f"Mute {type_label} for {row.competitor.name}", key=f"mute-{event.id}"):
        with Session(engine) as session:
            active = [
                r for r in repo.list_recipients(session) if r.status is RecipientStatus.ACTIVE
            ]
            for r in active:
                assert r.id is not None
                repo.add_mute(
                    session, r.id, competitor_id=row.competitor.id, event_type=event.event_type
                )
        message = (
            f"Muted {type_label} updates from {row.competitor.name} for {len(active)} "
            "recipients. Undo on the Alerts page."
        )
    if st.button("Mark as noise", key=f"noise-{event.id}", help="Never email this event"):
        with Session(engine) as session:
            repo.set_noise(session, event.id)
        bump_table()
        st.rerun()
    if message:
        st.success(message)


def detail_panel(row: repo.EventRow) -> None:
    event = row.event
    with st.container(border=True):
        top = st.columns([6, 1])
        catch_up = (
            " · <span title='Published before Radar watched this source'>Catch-up</span>"
            if event.catch_up
            else ""
        )
        top[0].html(
            f"<div style='font-weight:700'>{escape(row.competitor.name)} "
            f"{type_pill(event.event_type)} "
            f"{score_chip(event.score, threshold=THRESHOLD, floor=FLOOR)}</div>"
            f"<div class='radar-muted'>{event.first_seen_at:%-d %b %Y, %H:%M} UTC{catch_up}</div>"
        )
        if top[1].button("\u00d7", key="close-detail", help="Close", type="tertiary"):
            bump_table()
            st.rerun()
        st.markdown(f"#### {escape(event.title)}")
        st.write(event.summary)
        if event.reason:
            terms = row.score_parts.get("matched_profile_terms")
            st.caption("Why it matters to you")
            st.html(
                f"<div style='font-size:14px'>"
                f"{highlight(event.reason, terms if isinstance(terms, list) else [])}</div>"
            )
        entities = row.entities
        if entities:
            st.html(
                "<div style='font-size:13px'>"
                + "<br>".join(
                    f"<b>{ENTITY_LABELS.get(k, k)}:</b> {escape(', '.join(v))}"
                    for k, v in entities.items()
                )
                + "</div>"
            )
        evidence_boxes(row)
        score_table(row)
        page_diffs(row)
        actions(row)


# --- page ----------------------------------------------------------------------------------

st.title("Events")

with Session(engine) as session:
    overview = repo.competitors_overview(session)
    last_check = repo.last_check_at(session)

if not overview:
    st.info("No competitors yet. Add your competitors on the Competitors page to start.")
    st.stop()

names = {o.competitor.id: o.competitor.name for o in overview if o.competitor.id is not None}
controls = st.columns([2, 2, 1.4, 2, 2])
picked = controls[0].multiselect("Competitor", list(names), format_func=lambda i: names[i])
types = controls[1].multiselect("Type", list(EventType), format_func=lambda t: TYPE_LABELS[t])
band = controls[2].selectbox("Score", SCORE_FILTERS)
today = datetime.now(UTC).date()
dates = controls[3].date_input("Date range", value=(today - timedelta(days=30), today))
search = controls[4].text_input("Search", placeholder="Words in the event")
toggles = st.columns([1, 1, 1, 3])
emailed_only = toggles[0].toggle("Emailed only", value=False)
catch_up = toggles[1].toggle(
    "Include catch-up", value=True, help="Posts published before Radar watched the source"
)
raw = toggles[2].toggle(
    "Raw changes", value=False, help="Each classified change on its own, before grouping"
)
since, until = date_bounds(dates)

if raw:
    changes_view.render(
        engine,
        competitor_ids=picked or None,
        event_types=types or None,
        since=since,
        until=until,
        search=search,
        include_catch_up=catch_up,
    )
    st.stop()

with Session(engine) as session:
    rows = [
        r
        for r in repo.list_events(
            session,
            competitor_ids=picked or None,
            event_types=types or None,
            since=since,
            until=until,
            search=search,
            emailed=True if emailed_only else None,
            include_catch_up=catch_up,
        )
        if score_band(r.event.score, band)
    ]

st.caption(
    f"{len(rows)} events from {len({r.competitor.id for r in rows})} competitors · "
    f"last check {relative_time(last_check, empty='never')}"
)

if not rows:
    if search or picked or types or band != "All" or emailed_only:
        st.info("No events match these filters.")
    else:
        st.info(
            f"No events yet. Radar checks your competitors every {check_interval()}. "
            "Run a check now?"
        )
        if st.button("Run now", type="primary"):
            run_id = pipeline.start_run(engine, settings, trigger=RunTrigger.MANUAL, force=True)
            if run_id is None:
                st.warning("A check is already running.")
            else:
                st.success("Checking your competitors. Events appear here when it finishes.")
    st.stop()

table_col, panel_col = st.columns([3, 2])
with table_col:
    selected = st.dataframe(
        [
            {
                "Date": short_date(r.event.first_seen_at),
                "Competitor": r.competitor.name,
                "Type": TYPE_LABELS[r.event.event_type],
                "Event": r.event.title,
                "Why it matters": r.event.reason or "",
                "Score": r.event.score,
                "Sources": f"{len(r.sources)} source{'s' if len(r.sources) != 1 else ''}",
                "Emailed": r.emailed or "\u2014",
                "Feedback": feedback_text(r),
            }
            for r in rows
        ],
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"events-table-{st.session_state.get(TABLE_VERSION, 0)}",
        column_config={
            "Event": st.column_config.TextColumn("Event", width="medium"),
            "Why it matters": st.column_config.TextColumn("Why it matters", width="medium"),
            "Score": st.column_config.NumberColumn("Score", format="%d"),
        },
    )
selection = list(selected.selection.rows) if selected else []
if selection:
    st.session_state[SELECTED] = rows[selection[0]].event.id
shown = next((r for r in rows if r.event.id == st.session_state.get(SELECTED)), None)
with panel_col:
    if shown is not None:
        detail_panel(shown)
    else:
        st.caption("Select an event to see its details.")
