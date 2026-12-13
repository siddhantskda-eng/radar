"""Radar web UI entry point: `radar ui` runs `streamlit run` on this file.

Pages: Events, Competitors, Alerts, Profile and Runs (DESIGN.md).
"""

from pathlib import Path

import streamlit as st

from radar.ui.components.badges import GLOBAL_CSS

PAGES = Path(__file__).parent / "pages"

st.set_page_config(page_title="Radar", page_icon="📡", layout="wide")
st.html(GLOBAL_CSS)

with st.sidebar:
    st.html('<p class="radar-brand">Radar</p><p class="radar-sub">Competitor alerts</p>')

page = st.navigation(
    [
        st.Page(PAGES / "events.py", title="Events", default=True),
        st.Page(PAGES / "competitors.py", title="Competitors"),
        st.Page(PAGES / "alerts.py", title="Alerts"),
        st.Page(PAGES / "profile.py", title="Profile"),
        st.Page(PAGES / "runs.py", title="Runs"),
    ],
    position="sidebar",
)
page.run()
