"""Profile page (DESIGN.md, "Page 4: Profile"): profile.md, its saved versions, and the
event type weights the score stage uses. Every save is a new profile version; events
are rescored against it on the next run."""

from __future__ import annotations

import streamlit as st

from radar.enums import EventType
from radar.labels import TYPE_LABELS
from radar.profile import store
from radar.ui import state

FLASH = "profile.flash"
LEVELS = {0: "Ignore", 1: "Low", 2: "Medium", 3: "Critical"}
TYPE_HELP = {
    EventType.FEATURE: "New features, integrations and product launches",
    EventType.CAMPAIGN: "Marketing campaigns, webinars, events and promotions",
    EventType.PARTNERSHIP: "New partners, resellers and alliances",
    EventType.PRICING: "Plan, price and packaging changes",
    EventType.EXPANSION: "New regions, markets or customer segments",
    EventType.FUNDING: "Funding rounds, acquisitions and financial news",
    EventType.HIRING: "Notable hires and open roles that hint at plans",
    EventType.OTHER: "Anything else",
}

settings = state.settings()
engine = state.engine()


def show_flash() -> None:
    kind, message = st.session_state.pop(FLASH, (None, None))
    if kind == "success":
        st.success(message)
    elif kind == "error":
        st.error(message)


st.title("Your product")
st.caption("Saved to profile.md. Radar scores every event against this.")
show_flash()

profile = store.current(engine, settings)
left, right = st.columns([3, 2])

with left:
    with st.form("profile", border=False):
        text = st.text_area("profile.md", value=profile.text, height=420)
        if st.form_submit_button("Save", type="primary"):
            try:
                store.save(engine, settings, text)
            except ValueError as exc:
                st.session_state[FLASH] = ("error", str(exc))
            else:
                st.session_state[FLASH] = (
                    "success",
                    "Saved. Events are rescored against it on the next run.",
                )
            st.rerun()

    st.subheader("Saved versions")
    rows = store.versions(engine)
    for row in rows:
        cols = st.columns([4, 1])
        current = row.id == profile.version_id
        cols[0].caption(
            f"{row.saved_at:%-d %b %Y, %H:%M} UTC · {row.sha256[:8]}"
            + (" · current" if current else "")
        )
        if not current and cols[1].button("Restore", key=f"restore-{row.id}", type="tertiary"):
            assert row.id is not None
            try:
                store.restore(engine, settings, row.id)
            except (ValueError, OSError) as exc:
                st.session_state[FLASH] = ("error", f"Couldn't restore: {exc}")
            else:
                st.session_state[FLASH] = ("success", "Restored that version.")
            st.rerun()

with right, st.container(border=True):
    st.subheader("Event type weights")
    st.caption("How much each type matters. Ignored types are never emailed.")
    with st.form("weights", border=False):
        chosen: dict[EventType, int] = {}
        for event_type in EventType:
            value = st.segmented_control(
                TYPE_LABELS[event_type],
                list(LEVELS),
                format_func=lambda v: LEVELS[v],
                default=profile.weight(event_type),
                key=f"weight-{event_type.value}",
                help=TYPE_HELP[event_type],
            )
            chosen[event_type] = profile.weight(event_type) if value is None else int(value)
        if st.form_submit_button("Save weights", type="primary"):
            store.set_weights(engine, settings, chosen)
            st.session_state[FLASH] = ("success", "Weights saved.")
            st.rerun()
