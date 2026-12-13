"""Render emails to subject, HTML and plain text (DESIGN.md, "Email 2: Digest", "Email 3").

Templates use inline styles only (email clients drop <style> blocks), a system font stack,
a 600 px single column and no images, so they read the same with images off and in dark
mode. HTML is autoescaped; the plain-text twin lists the same content with full URLs.
"""

from __future__ import annotations

from dataclasses import dataclass

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from radar.labels import TYPE_COLORS, TYPE_LABELS
from radar.mail.content import (
    BudgetWarningContent,
    ConfirmContent,
    DigestContent,
    InstantContent,
)

EN_DASH = "\u2013"


@dataclass(frozen=True)
class Rendered:
    subject: str
    html: str
    text: str


def _env() -> Environment:
    env = Environment(
        loader=PackageLoader("radar.mail", "templates"),
        autoescape=select_autoescape(["html"]),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.globals.update(type_label=TYPE_LABELS, type_color=TYPE_COLORS)
    return env


_ENV = _env()


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def digest_subject(content: DigestContent) -> str:
    n = content.total
    prefix = "[Radar test]" if content.test else "[Radar]"
    if content.kind == "first":
        days = content.catch_up_days
        return f"{prefix} Your first digest: {_plural(n, 'update')} from the last {days} days"
    name = "Weekly digest" if content.kind == "weekly" else "Daily digest"
    if n == 0:
        return f"{prefix} {name}: no new updates ({content.period_label})"
    if content.kind == "weekly":
        return f"{prefix} {name}: {_plural(n, 'update')} worth your time ({content.period_label})"
    return f"{prefix} {name}: {_plural(n, 'update')} ({content.period_label})"


def render_digest(content: DigestContent) -> Rendered:
    subject = digest_subject(content)
    data = {"c": content, "subject": subject, "plural": _plural}
    return Rendered(
        subject=subject,
        html=_ENV.get_template("digest.html").render(**data),
        text=_ENV.get_template("digest.txt").render(**data),
    )


def render_confirm(content: ConfirmContent) -> Rendered:
    subject = "Confirm your Radar alerts"
    data = {"c": content, "subject": subject}
    return Rendered(
        subject=subject,
        html=_ENV.get_template("confirm.html").render(**data),
        text=_ENV.get_template("confirm.txt").render(**data),
    )


def instant_subject(content: InstantContent) -> str:
    prefix = "[Radar test]" if content.test else "[Radar]"
    events = content.events
    if len(events) == 1:
        return f"{prefix} {events[0].competitor}: {events[0].title}"
    names = list(dict.fromkeys(e.competitor for e in events))
    return f"{prefix} {len(events)} updates: {', '.join(names)}"


def render_instant(content: InstantContent) -> Rendered:
    subject = instant_subject(content)
    data = {"c": content, "subject": subject}
    return Rendered(
        subject=subject,
        html=_ENV.get_template("instant.html").render(**data),
        text=_ENV.get_template("instant.txt").render(**data),
    )


def render_budget_warning(content: BudgetWarningContent) -> Rendered:
    subject = "[Radar] Monthly AI budget reached"
    data = {"c": content, "subject": subject}
    return Rendered(
        subject=subject,
        html=_ENV.get_template("budget.html").render(**data),
        text=_ENV.get_template("budget.txt").render(**data),
    )
