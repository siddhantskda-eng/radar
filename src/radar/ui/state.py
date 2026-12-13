"""Settings and the database engine for the Streamlit process."""

from __future__ import annotations

from pathlib import Path

import streamlit as st
from sqlalchemy import Engine

from radar.db.session import open_db
from radar.settings import Settings


def settings() -> Settings:
    return Settings()


@st.cache_resource(show_spinner=False)
def _engine_for(db_path: str) -> Engine:
    return open_db(Path(db_path))


def engine() -> Engine:
    """One engine per database file for the life of the Streamlit process."""
    return _engine_for(str(settings().db_path.resolve()))
