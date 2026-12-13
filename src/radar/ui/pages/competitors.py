"""Competitors page (DESIGN.md, "Page 2: Competitors")."""

from __future__ import annotations

import streamlit as st
from sqlmodel import Session

from radar import pipeline
from radar.db import repo
from radar.db.models import Competitor, Source
from radar.enums import CompetitorStatus, Priority, RunTrigger, SourceLabel, SourceStatus
from radar.labels import LABEL_NAMES
from radar.sources.inspect import NOT_YET_LABELS
from radar.ui import state
from radar.ui.components.badges import (
    STATUS_TEXT,
    health_dot,
    priority_pill,
    relative_time,
    short_date,
)

SELECTED = "competitors.selected"
ACTIVE_RUN = "competitors.active_run"
FLASH = "competitors.flash"

ADDABLE_LABELS = [label for label in SourceLabel if label not in NOT_YET_LABELS]

settings = state.settings()
engine = state.engine()


def flash(kind: str, message: str) -> None:
    """Show a message after the next rerun."""
    st.session_state[FLASH] = (kind, message)


def show_flash() -> None:
    kind, message = st.session_state.pop(FLASH, (None, None))
    if kind == "success":
        st.success(message)
    elif kind == "warning":
        st.warning(message)
    elif kind == "error":
        st.error(message)


def start_discovery(competitor_id: int) -> None:
    run_id = pipeline.discover(engine, settings, [competitor_id])
    if run_id is None:
        flash(
            "warning",
            "A check is running, so Radar could not look for sources now. "
            "Use Find more sources when it finishes.",
        )
    else:
        st.session_state[ACTIVE_RUN] = run_id


def start_check(
    source_ids: list[int] | None = None, competitor_ids: list[int] | None = None
) -> None:
    run_id = pipeline.start_run(
        engine,
        settings,
        trigger=RunTrigger.MANUAL,
        source_ids=source_ids,
        competitor_ids=competitor_ids,
        force=True,
        background=True,
    )
    if run_id is None:
        flash("warning", "A check is already running. Try again when it finishes.")
    else:
        st.session_state[ACTIVE_RUN] = run_id


# --- run status ----------------------------------------------------------------------------


@st.fragment(run_every=2)
def run_status() -> None:
    progress = pipeline.latest_run(engine)
    mine = st.session_state.get(ACTIVE_RUN)
    if progress is None:
        return
    finding = pipeline.discovering(engine)
    if progress.running and finding:
        with Session(engine) as session:
            domains = [repo.get_competitor(session, i).domain for i in finding
                       if session.get(Competitor, i) is not None]  # fmt: skip
        st.info(f"Looking for sources on {', '.join(domains)}…")
    elif progress.running:
        fetch = next((s for s in progress.stages if s.stage == "fetch"), None)
        counts = f" {fetch.done + fetch.failed}/{fetch.total} sources" if fetch else ""
        st.info(f"Checking sources…{counts}")
    elif mine == progress.run.id and any(s.stage == "discover" for s in progress.stages):
        del st.session_state[ACTIVE_RUN]
        found = next(s for s in progress.stages if s.stage == "discover")
        if found.failed:
            flash("warning", "Could not finish looking for sources. Try Find more sources.")
        else:
            flash("success", "Found sources to propose. Approve the ones Radar should watch.")
        st.rerun(scope="app")
    elif mine == progress.run.id:
        del st.session_state[ACTIVE_RUN]
        fetch = next((s for s in progress.stages if s.stage == "fetch"), None)
        failed = fetch.failed if fetch else 0
        done = fetch.done if fetch else 0
        if failed:
            flash("warning", f"Check finished: {done} sources fetched, {failed} failed.")
        else:
            flash("success", f"Check finished: {done} sources fetched.")
        st.rerun(scope="app")


# --- add competitor ------------------------------------------------------------------------


def add_competitor_form() -> None:
    with (
        st.popover("Add competitor", type="primary"),
        st.form("add_competitor", clear_on_submit=True, border=False),
    ):
        name = st.text_input("Name", placeholder="Acme")
        domain = st.text_input("Domain", placeholder="acme.io")
        priority = st.selectbox(
            "Priority",
            list(Priority),
            index=1,
            format_func=lambda p: p.value.capitalize(),
            help="High-priority competitors are checked every "
            f"{settings.schedule.high_priority_hours:g} hours, others every "
            f"{settings.schedule.default_hours:g} hours.",
        )
        notes = st.text_area("Notes (optional)", height=80)
        if st.form_submit_button("Save", type="primary"):
            with Session(engine) as session:
                try:
                    c = repo.add_competitor(
                        session,
                        name=name,
                        domain=domain,
                        priority=priority or Priority.NORMAL,
                        notes=notes,
                        max_competitors=settings.limits.max_competitors,
                    )
                except repo.RepoError as exc:
                    st.error(str(exc))
                    return
            st.session_state[SELECTED] = c.id
            flash("success", f"Added {c.name}. Radar is looking for its sources.")
            assert c.id is not None
            start_discovery(c.id)
            st.rerun()


# --- competitor cards ----------------------------------------------------------------------


@st.dialog("Remove competitor")
def confirm_remove(competitor_id: int, name: str) -> None:
    st.write(
        f"Remove **{name}** with all its sources, snapshots and events? This cannot be undone."
    )
    left, right = st.columns(2)
    if left.button("Remove", type="primary", use_container_width=True):
        with Session(engine) as session:
            repo.remove_competitor(session, competitor_id)
        if st.session_state.get(SELECTED) == competitor_id:
            del st.session_state[SELECTED]
        flash("success", f"Removed {name}.")
        st.rerun()
    if right.button("Cancel", use_container_width=True):
        st.rerun()


def competitor_cards(overview: list[repo.CompetitorOverview]) -> None:
    for start in range(0, len(overview), 3):
        columns = st.columns(3)
        for column, item in zip(columns, overview[start : start + 3], strict=False):
            c = item.competitor
            assert c.id is not None
            with column.container(border=True):
                st.html(
                    f"<div style='font-size:16px;font-weight:700'>{_esc(c.name)} "
                    f"{priority_pill(c.priority)}</div>"
                    f"<div class='radar-muted'>{_esc(c.domain)}</div>"
                )
                st.html(
                    f"<div style='font-size:13px'>{item.sources} sources · "
                    f"{item.events_30d} events in 30 days"
                    + (f" · {item.proposed} proposed" if item.proposed else "")
                    + "</div>"
                    f"<div class='radar-muted'>Last change: "
                    f"{short_date(item.last_change_at) if item.last_change_at else '—'}</div>"
                    f"<div style='font-size:13px'>{health_dot(item.health)}</div>"
                )
                b1, b2, b3 = st.columns(3)
                if b1.button("Sources", key=f"sources-{c.id}", use_container_width=True):
                    st.session_state[SELECTED] = c.id
                    st.rerun()
                paused = c.status is CompetitorStatus.PAUSED
                if b2.button(
                    "Resume" if paused else "Pause", key=f"pause-{c.id}", use_container_width=True
                ):
                    with Session(engine) as session:
                        repo.set_competitor_status(
                            session,
                            c.id,
                            CompetitorStatus.ACTIVE if paused else CompetitorStatus.PAUSED,
                        )
                    st.rerun()
                if b3.button("Remove", key=f"remove-{c.id}", use_container_width=True):
                    confirm_remove(c.id, c.name)


# --- sources view --------------------------------------------------------------------------


def add_source_form(competitor_id: int) -> None:
    with (
        st.popover("Add source"),
        st.form(f"add_source_{competitor_id}", clear_on_submit=True, border=False),
    ):
        label = st.selectbox("Type", ADDABLE_LABELS, format_func=lambda lbl: LABEL_NAMES[lbl])
        url = st.text_input("URL", placeholder="https://acme.io/changelog")
        st.caption(
            "If the page has an RSS feed, Radar uses it: feeds are more reliable. For a job "
            "board, give the Greenhouse or Lever board, or the careers page that links to it."
        )
        if st.form_submit_button("Add", type="primary"):
            with st.spinner("Checking the page…"):
                try:
                    source, note = pipeline.add_source(
                        engine, settings, competitor_id=competitor_id, url=url, label=label
                    )
                except (pipeline.SourceRejected, repo.RepoError) as exc:
                    st.error(str(exc))
                    return
            flash("success", note or f"Added {source.url}. Radar will check it shortly.")
            start_check(source_ids=[source.id] if source.id else None)
            st.rerun()


def last_change_text(source: Source) -> str:
    if source.last_change_at:
        return relative_time(source.last_change_at)
    if source.baseline_at:
        return f"Baseline {short_date(source.baseline_at)}"
    return "—"


def sources_view(competitor_id: int) -> None:
    with Session(engine) as session:
        try:
            competitor = repo.get_competitor(session, competitor_id)
        except repo.RepoError:
            st.session_state.pop(SELECTED, None)
            return
        sources = repo.sources_for(session, competitor_id)
        proposed = repo.proposed_source_ids(session, competitor_id)

    st.subheader(f"Sources: {competitor.name}")
    toolbar = st.columns([1.4, 1.2, 1.3, 1.2, 3])
    if proposed and toolbar[0].button(f"Approve all proposed ({len(proposed)})"):
        refused = pipeline.approve_sources(engine, settings, proposed)
        if refused:
            flash("warning", "Not approved: " + "; ".join(refused))
        st.rerun()
    with toolbar[1]:
        add_source_form(competitor_id)
    finding = competitor_id in pipeline.discovering(engine)
    if toolbar[2].button(
        "Find more sources",
        disabled=finding,
        help="Look again for the competitor's changelog, blog, pricing page, newsroom, "
        "job board and news",
    ):
        start_discovery(competitor_id)
        st.rerun()
    if sources and toolbar[3].button("Check all now", help="Fetch every approved source now"):
        start_check(competitor_ids=[competitor_id])
        st.rerun()

    if not sources:
        st.info(
            "No sources yet. Use Find more sources, or add the competitor's changelog, blog, "
            "pricing page or newsroom."
        )
        return

    rows = [
        {
            "Type": LABEL_NAMES[s.label],
            "URL": s.url,
            "Method": s.method.value.upper() if s.method.value != "page" else "Page",
            "Status": STATUS_TEXT[s.status],
            "Last fetched": relative_time(s.last_fetched_at, empty="never"),
            "Last change": last_change_text(s),
            "Why proposed": s.reason,
            "Last error": s.last_error or "",
        }
        for s in sources
    ]
    event = st.dataframe(
        rows,
        hide_index=True,
        on_select="rerun",
        selection_mode="multi-row",
        key=f"sources-table-{competitor_id}",
        column_config={
            "URL": st.column_config.LinkColumn("URL", width="large"),
            "Why proposed": st.column_config.TextColumn("Why proposed", width="medium"),
            "Last error": st.column_config.TextColumn("Last error", width="medium"),
        },
    )
    selected_rows: list[int] = list(event.selection.rows) if event else []
    chosen = [sources[i] for i in selected_rows]
    ids = [s.id for s in chosen if s.id is not None]

    actions = st.columns([1, 1, 1, 1, 4])
    disabled = not ids
    if actions[0].button("Approve", disabled=disabled, key="act-approve"):
        refused = pipeline.approve_sources(engine, settings, ids)
        if refused:
            flash("warning", "Not approved: " + "; ".join(refused))
        st.rerun()
    if actions[1].button("Reject", disabled=disabled, key="act-reject"):
        with Session(engine) as session:
            repo.set_source_status(session, ids, SourceStatus.REJECTED)
        st.rerun()
    fetchable = [s.id for s in chosen if s.status in (SourceStatus.APPROVED, SourceStatus.BROKEN)]
    if actions[2].button("Run now", disabled=not fetchable, key="act-run"):
        start_check(source_ids=[i for i in fetchable if i is not None])
        st.rerun()
    if actions[3].button("Remove", disabled=disabled, key="act-remove"):
        with Session(engine) as session:
            repo.remove_sources(session, ids)
        st.rerun()
    st.caption(
        "Select rows to act on them. The first fetch of a source records what is already there; "
        "only later changes become events, plus a catch-up of the last "
        f"{settings.baseline.catch_up_days} days of posts for your first digest."
    )


def _esc(text: str) -> str:
    from html import escape

    return escape(text)


# --- page ----------------------------------------------------------------------------------

st.title("Competitors")
st.caption("Radar only fetches sources you approve.")
show_flash()
run_status()

with Session(engine) as session:
    overview = repo.competitors_overview(session)

top = st.columns([1, 5])
with top[0]:
    add_competitor_form()

if not overview:
    st.info("No competitors yet. Add one by name and domain to start.")
else:
    competitor_cards(overview)
    selected = st.session_state.get(SELECTED)
    if selected is not None:
        st.divider()
        sources_view(int(selected))
