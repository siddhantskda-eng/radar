"""Small HTML pieces shared by pages: pills, dots, relative times. Colours from DESIGN.md."""

from __future__ import annotations

from datetime import datetime
from html import escape

from radar.db.types import utcnow
from radar.enums import EventType, Priority, SourceStatus
from radar.labels import TYPE_COLORS, TYPE_LABELS

PRIORITY_COLORS = {
    Priority.HIGH: ("#FEE2E2", "#991B1B"),
    Priority.NORMAL: ("#F1F5F9", "#334155"),
    Priority.LOW: ("#F3F4F6", "#4B5563"),
}
HEALTH_COLORS = {"green": "#15803D", "amber": "#B45309", "grey": "#6B7280"}
HEALTH_LABELS = {
    "green": "All sources OK",
    "amber": "Some sources broken",
    "grey": "Paused or no sources",
}
STATUS_TEXT = {
    SourceStatus.PROPOSED: "🔵 Proposed",
    SourceStatus.APPROVED: "🟢 Approved",
    SourceStatus.REJECTED: "⚪ Rejected",
    SourceStatus.BROKEN: "🔴 Broken",
}

GLOBAL_CSS = """
<style>
section[data-testid="stSidebar"] { background-color: #111827; }
section[data-testid="stSidebar"] * { color: #E5E7EB; }
section[data-testid="stSidebar"] a[aria-current="page"],
section[data-testid="stSidebar"] [data-testid="stSidebarNavLink"][aria-current="page"] {
  background-color: #1F2937; font-weight: 700;
}
.radar-brand { font-size: 20px; font-weight: 700; color: #FFFFFF !important; margin-bottom: 0; }
.radar-sub { font-size: 13px; color: #9CA3AF !important; margin-top: 0; }
.radar-pill {
  display: inline-block; padding: 1px 8px; border-radius: 999px;
  font-size: 11px; font-weight: 700; line-height: 18px; vertical-align: middle;
}
.radar-dot {
  display: inline-block; width: 9px; height: 9px; border-radius: 50%;
  margin-right: 6px; vertical-align: middle;
}
.radar-muted { color: #5B6270; font-size: 13px; }
div.stButton > button { min-height: 44px; }
</style>
"""


def pill(text: str, background: str, color: str) -> str:
    return (
        f'<span class="radar-pill" style="background:{background};color:{color}">'
        f"{escape(text)}</span>"
    )


def priority_pill(priority: Priority) -> str:
    bg, fg = PRIORITY_COLORS[priority]
    return pill(priority.value.capitalize(), bg, fg)


def type_pill(event_type: EventType) -> str:
    bg, fg = TYPE_COLORS[event_type]
    return pill(TYPE_LABELS[event_type], bg, fg)


def health_dot(health: str) -> str:
    color = HEALTH_COLORS[health]
    label = escape(HEALTH_LABELS[health])
    return f'<span class="radar-dot" style="background:{color}" title="{label}"></span>{label}'


def relative_time(when: datetime | None, *, now: datetime | None = None, empty: str = "—") -> str:
    if when is None:
        return empty
    seconds = int(((now or utcnow()) - when).total_seconds())
    future = seconds < 0
    seconds = abs(seconds)
    if seconds < 60:
        text = "just now" if not future else "in under a minute"
        return text
    for unit_seconds, unit in ((86400, "day"), (3600, "hour"), (60, "minute")):
        if seconds >= unit_seconds:
            n = seconds // unit_seconds
            amount = f"{n} {unit}{'s' if n != 1 else ''}"
            return f"in {amount}" if future else f"{amount} ago"
    return empty


def short_date(when: datetime | None) -> str:
    return when.strftime("%-d %b") if when else "—"


def score_chip(score: int | None, *, threshold: int = 70, floor: int = 30) -> str:
    """Score chip: green at the instant threshold, blue at the digest floor, grey below."""
    if score is None:
        return pill("Not scored", "#F3F4F6", "#6B7280")
    if score >= threshold:
        return pill(str(score), "#DCFCE7", "#166534")
    if score >= floor:
        return pill(str(score), "#E0E7FF", "#3730A3")
    return pill(str(score), "#F3F4F6", "#4B5563")
