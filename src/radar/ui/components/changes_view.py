"""The raw changes view of the Events page: each classified change on its own, before
clustering. Changes not classified yet show their raw headline; changes classify dropped
as noise or without evidence show when "Show dropped" is on."""

from __future__ import annotations

from datetime import datetime
from html import escape

import streamlit as st
from sqlalchemy import Engine
from sqlmodel import Session

from radar.db import repo
from radar.enums import ChangeOutcome, EventType, SourceKind
from radar.labels import LABEL_NAMES, TYPE_LABELS
from radar.ui.components.badges import short_date, type_pill
from radar.ui.components.diff_view import diff_html

TABLE_VERSION = "changes.table_version"  # bumped to clear the table's selection
TEXT_PREVIEW_CHARS = 1500
OUTCOME_LABELS = {
    ChangeOutcome.PENDING: "Not classified",
    ChangeOutcome.REFUSED: "Not classified",
    ChangeOutcome.NOISE: "Dropped: noise",
    ChangeOutcome.NO_EVIDENCE: "Dropped: no evidence",
}
ENTITY_LABELS = {
    "features": "Features",
    "partners": "Partners",
    "regions": "Regions",
    "plans": "Plans",
    "prices": "Prices",
}


def type_text(row: repo.ChangeRow) -> str:
    if row.candidate is not None:
        return TYPE_LABELS[row.candidate.event_type]
    return OUTCOME_LABELS.get(row.change.outcome, "")


def evidence_box(row: repo.ChangeRow) -> None:
    candidate = row.candidate
    assert candidate is not None
    removed = candidate.evidence_side.value == "removed"
    style = "text-decoration:line-through;color:#991B1B" if removed else ""
    label = "Removed" if removed else LABEL_NAMES[row.source.label]
    st.caption("Evidence")
    st.html(
        "<div style='border-left:3px solid #CBD5E1;padding:6px 10px;background:#F8FAFC'>"
        f"<div style='font-style:italic;{style}'>\u201c{escape(candidate.evidence_quote)}"
        "\u201d</div>"
        f"<div class='radar-muted' style='font-size:12px;margin-top:4px'>{escape(label)}"
        f" · <a href='{escape(row.url, quote=True)}' target='_blank' rel='noopener'>"
        "Open source</a></div></div>"
    )


def detail_panel(row: repo.ChangeRow) -> None:
    badge = type_pill(row.candidate.event_type) + " " if row.candidate is not None else ""
    with st.container(border=True):
        top = st.columns([6, 1])
        top[0].html(
            f"<div style='font-weight:700'>{escape(row.competitor.name)} {badge}</div>"
            f"<div class='radar-muted'>{escape(LABEL_NAMES[row.source.label])} · "
            f"{row.when:%-d %b %Y, %H:%M} UTC"
            + (" · <span title='Published before Radar watched this source'>Catch-up</span>"
               if row.change.catch_up else "")
            + "</div>"
        )  # fmt: skip
        if top[1].button("\u00d7", key="close-change", help="Close", type="tertiary"):
            st.session_state[TABLE_VERSION] = st.session_state.get(TABLE_VERSION, 0) + 1
            st.rerun()
        st.markdown(f"#### {escape(row.title)}")
        if row.candidate is not None:
            st.write(row.candidate.summary)
            if row.candidate.effective_date is not None:
                st.caption(f"Effective {row.candidate.effective_date:%-d %b %Y}")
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
            evidence_box(row)
        else:
            if row.change.outcome in OUTCOME_LABELS:
                st.caption(OUTCOME_LABELS[row.change.outcome])
            st.link_button("Open source", row.url)

        if row.feed_item is not None:
            text = row.change.added_text
            body = text.split("\n", 1)[1] if "\n" in text else ""
            if body:
                preview = body[:TEXT_PREVIEW_CHARS]
                more = "…" if len(body) > TEXT_PREVIEW_CHARS else ""
                with st.expander("Show text", expanded=row.candidate is None):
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
            with st.expander(label, expanded=row.candidate is None):
                st.html(diff_html(row.change.added_text, row.change.removed_text))
            st.caption(f"{row.change.size} meaningful characters changed")


def render(
    engine: Engine,
    *,
    competitor_ids: list[int] | None,
    event_types: list[EventType] | None,
    since: datetime | None,
    until: datetime | None,
    search: str,
    include_catch_up: bool,
) -> None:
    dropped = st.toggle(
        "Show dropped", value=False, help="Changes judged noise, or without evidence in the text"
    )
    with Session(engine) as session:
        rows = repo.list_changes(
            session,
            competitor_ids=competitor_ids,
            since=since,
            until=until,
            search=search,
            include_catch_up=include_catch_up,
            event_types=event_types,
            include_dropped=dropped,
        )
    st.caption(f"{len(rows)} changes from {len({r.competitor.id for r in rows})} competitors")
    unclassified = sum(1 for r in rows if r.change.outcome is ChangeOutcome.PENDING)
    if unclassified:
        st.caption(
            f"{unclassified} not classified yet: they are classified on the next run "
            "(needs an OpenAI key and models.small in config.yaml)."
        )
    if not rows:
        st.info("No changes match these filters.")
        return
    table_col, panel_col = st.columns([3, 2])
    with table_col:
        event = st.dataframe(
            [
                {
                    "Date": short_date(r.when),
                    "Competitor": r.competitor.name,
                    "Type": type_text(r),
                    "Event": r.title,
                    "Summary": r.candidate.summary if r.candidate is not None else "",
                    "Source": LABEL_NAMES[r.source.label]
                    + (" · catch-up" if r.change.catch_up else ""),
                }
                for r in rows
            ],
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=f"changes-table-{st.session_state.get(TABLE_VERSION, 0)}",
            column_config={
                "Event": st.column_config.TextColumn("Event", width="medium"),
                "Summary": st.column_config.TextColumn("Summary", width="large"),
            },
        )
    selection = list(event.selection.rows) if event else []
    with panel_col:
        if selection:
            detail_panel(rows[selection[0]])
        else:
            st.caption("Select a change to see its details.")
