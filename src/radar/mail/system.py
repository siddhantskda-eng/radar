"""System emails to the owner (DESIGN.md, "Email 3: System emails"): the budget warning.

The warning goes out at most once per month: its `email_send` slot is `budget:<YYYY-MM>`,
which the unique (recipient, slot) constraint guards.
"""

from __future__ import annotations

from datetime import datetime

import structlog
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar.db import repo
from radar.db.models import EmailSend
from radar.enums import EmailKind, RecipientStatus
from radar.llm.client import month_cost, month_start
from radar.mail.content import BudgetWarningContent
from radar.mail.mailer import Mailer
from radar.mail.render import render_budget_warning
from radar.settings import Settings

log = structlog.get_logger(__name__)


def budget_slot(now: datetime) -> str:
    return f"budget:{month_start(now):%Y-%m}"


async def send_budget_warning(engine: Engine, settings: Settings, mailer: Mailer) -> bool:
    """Email the owner that the monthly budget is spent, once per month. Returns True if
    sent. Does nothing when the month's cost is under budget (a per-run cap was hit)."""
    now = mailer.now()
    budget = settings.limits.max_usd_per_month
    slot = budget_slot(now)
    with Session(engine) as session:
        cost = month_cost(session, now)
        if cost < budget:
            return False
        owner = repo.owner(session)
        if owner is None or owner.status is not RecipientStatus.ACTIVE:
            log.warning("budget_warning_no_owner")
            return False
        already = session.exec(
            select(EmailSend.id).where(EmailSend.recipient_id == owner.id, EmailSend.slot == slot)
        ).first()
        if already is not None:
            return False
        session.expunge(owner)
    sender = settings.email.sender
    content = BudgetWarningContent(
        month_cost=cost,
        budget=budget,
        month_label=f"{month_start(now):%B %Y}",
        runs_url=f"{settings.email.ui_url}/runs",
        sender_name=sender.name,
        sender_contact=sender.contact,
        postal_address=sender.postal_address,
    )
    await mailer.deliver(
        engine, owner, render_budget_warning(content), kind=EmailKind.SYSTEM, slot=slot
    )
    return True
