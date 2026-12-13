"""Events page (DESIGN.md, "Page 1: Events").

Until classification arrives (build step 4), this lists raw changes: new feed items and
meaningful page edits, with the diff. Types, scores and "why it matters" come next.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from html import escape

import streamlit as st
from sqlmodel import Session

from radar import pipeline
from radar.db import repo
from radar.enums import RunTrigger, SourceKind
from radar.ui import state
from radar.ui.components.badges import relative_time, short_date
from radar.ui.components.diff_view import diff_html
from radar.ui.components.labels import LABEL_NAMES

TABLE_VERSION = "events.table_version"  # bumped to clear the table's selection
TEXT_PREVIEW_CHARS = 1500

settings = state.settings()
engine = state.engine()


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


def detail_panel(row: repo.ChangeRow) -> None:
    with st.container(border=True):
        top = st.columns([6, 1])
        top[0].html(
            f"<div style='font-weight:700'>{escape(row.competitor.name)}</div>"
            f"<div class='radar-muted'>{escape(LABEL_NAMES[row.source.label])} · "
            f"{row.when:%-d %b %Y, %H:%M} UTC"
            + (" · <span title='Published before Radar watched this source'>Catch-up</span>"
               if row.change.catch_up else "")
            + "</div>"
        )  # fmt: skip
        if top[1].button("\u00d7", key="close-detail", help="Close", type="tertiary"):
            st.session_state[TABLE_VERSION] = st.session_state.get(TABLE_VERSION, 0) + 1
            st.rerun()
        st.markdown(f"#### {escape(row.title)}")
        st.link_button("Open source", row.url)

        if row.feed_item is not None:
            text = row.change.added_text
            body = text.split("\n", 1)[1] if "\n" in text else ""
            if body:
                preview = body[:TEXT_PREVIEW_CHARS]
                more = "…" if len(body) > TEXT_PREVIEW_CHARS else ""
                st.caption("Text")
                st.html(
                    "<div style='font-size:13px;white-space:pre-wrap'>"
                    f"{escape(preview)}{more}</div>"
                )
            if row.feed_item.publisher:
                st.caption(f"Publisher: {row.feed_item.publisher}")
        else:
            label = (
                "Show diff" if row.source.kind is not SourceKind.PRICING else "Show price page diff"
            )
            with st.expander(label, expanded=True):
                st.html(diff_html(row.change.added_text, row.change.removed_text))
            st.caption(f"{row.change.size} meaningful characters changed")


# --- page ----------------------------------------------------------------------------------

st.title("Events")

with Session(engine) as session:
    overview = repo.competitors_overview(session)
    last_check = repo.last_check_at(session)

if not overview:
    st.info("No competitors yet. Add your competitors on the Competitors page to start.")
    st.stop()

names = {o.competitor.id: o.competitor.name for o in overview if o.competitor.id is not None}
controls = st.columns([2, 2, 2, 1.4])
picked = controls[0].multiselect("Competitor", list(names), format_func=lambda i: names[i])
today = datetime.now(UTC).date()
dates = controls[1].date_input("Date range", value=(today - timedelta(days=30), today))
search = controls[2].text_input("Search", placeholder="Words in the change")
with controls[3]:
    st.write("")
    catch_up = st.toggle(
        "Include catch-up", value=True, help="Posts published before Radar watched the source"
    )

since, until = date_bounds(dates)
with Session(engine) as session:
    rows = repo.list_changes(
        session,
        competitor_ids=picked or None,
        since=since,
        until=until,
        search=search,
        include_catch_up=catch_up,
    )

competitors_with_changes = len({r.competitor.id for r in rows})
st.caption(
    f"{len(rows)} changes from {competitors_with_changes} competitors · "
    f"last check {relative_time(last_check, empty='never')}"
)
st.caption(
    "These are raw changes. Sorting them into events (feature, pricing, partnership…) "
    "with a score and a reason is the next step."
)

if not rows:
    if search or picked:
        st.info("No changes match these filters.")
    else:
        st.info(
            f"No changes yet. Radar checks your competitors every {check_interval()}. "
            "Run a check now?"
        )
        if st.button("Run now", type="primary"):
            run_id = pipeline.start_run(engine, settings, trigger=RunTrigger.MANUAL, force=True)
            if run_id is None:
                st.warning("A check is already running.")
            else:
                st.success("Checking your competitors. Changes appear here when it finishes.")
    st.stop()

table_col, panel_col = st.columns([3, 2])
with table_col:
    event = st.dataframe(
        [
            {
                "Date": short_date(r.when),
                "Competitor": r.competitor.name,
                "Source": LABEL_NAMES[r.source.label]
                + (" · catch-up" if r.change.catch_up else ""),
                "Change": r.title,
                "Size": "New post" if r.change.feed_item_id else f"{r.change.size} chars",
            }
            for r in rows
        ],
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key=f"events-table-{st.session_state.get(TABLE_VERSION, 0)}",
        column_config={"Change": st.column_config.TextColumn("Change", width="large")},
    )
selection = list(event.selection.rows) if event else []
with panel_col:
    if selection:
        detail_panel(rows[selection[0]])
    else:
        st.caption("Select a change to see its details.")
