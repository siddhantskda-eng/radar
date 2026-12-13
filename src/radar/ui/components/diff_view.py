"""Added text in green, removed text in red strikethrough (DESIGN.md, "Change")."""

from __future__ import annotations

from html import escape

_STYLE = (
    "font-size:13px;line-height:1.5;padding:6px 10px;margin:2px 0;border-radius:6px;"
    "white-space:pre-wrap;word-break:break-word;"
)
ADDED = "background:#F0FDF4;color:#166534;border-left:3px solid #16A34A;"
REMOVED = (
    "background:#FEF2F2;color:#991B1B;border-left:3px solid #DC2626;text-decoration:line-through;"
)


def diff_html(added_text: str, removed_text: str, *, max_lines: int = 60) -> str:
    """HTML for a change: removed lines first, then added lines, each line a row."""
    rows: list[str] = []
    for text, style, sign, label in (
        (removed_text, REMOVED, "\u2212", "Removed"),  # minus sign
        (added_text, ADDED, "+", "Added"),
    ):
        for line in [ln for ln in text.splitlines() if ln.strip()][:max_lines]:
            rows.append(
                f'<div style="{_STYLE}{style}" aria-label="{label}">'
                f"<span aria-hidden='true'>{sign} </span>{escape(line)}</div>"
            )
    if not rows:
        return "<div class='radar-muted'>No text changes to show.</div>"
    return "".join(rows)
