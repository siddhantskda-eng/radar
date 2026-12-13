"""Alerts page (DESIGN.md, "Page 3: Alerts").

Recipients (double opt-in, owner), instant alert and digest settings, mutes, test emails
and the sent-email log. Settings in the cards apply to the selected recipient.
"""

from __future__ import annotations

from datetime import time
from zoneinfo import available_timezones

import streamlit as st
from sqlmodel import Session

from radar import pipeline
from radar.db import repo
from radar.db.models import Recipient
from radar.enums import DigestFrequency, EmailKind, EmailStatus, RecipientStatus, Weekday
from radar.mail.mailer import MailerNotConfigured, mailer_problem
from radar.mail.transport import TransportError
from radar.stages.notify import DAY_NAMES
from radar.ui import state
from radar.ui.components.badges import short_date

FLASH = "alerts.flash"
TABLE_VERSION = "alerts.table_version"

STATUS_LABELS = {
    RecipientStatus.PENDING: "Pending confirmation",
    RecipientStatus.ACTIVE: "Active",
    RecipientStatus.UNSUBSCRIBED: "Unsubscribed",
    RecipientStatus.BOUNCED: "Bounced",
}
KIND_LABELS = {
    EmailKind.INSTANT: "Instant",
    EmailKind.DIGEST: "Digest",
    EmailKind.CONFIRM: "Confirmation",
    EmailKind.TEST: "Test",
    EmailKind.SYSTEM: "System",
}
SEND_STATUS = {
    EmailStatus.SENT: "Sent",
    EmailStatus.FAILED: "Failed",
    EmailStatus.BOUNCED: "Bounced",
    EmailStatus.SKIPPED: "Skipped (nothing new)",
}
FREQUENCIES = {
    DigestFrequency.DAILY: "Daily",
    DigestFrequency.WEEKLY: "Weekly",
    DigestFrequency.OFF: "Off",
}

settings = state.settings()
engine = state.engine()


def flash(kind: str, message: str) -> None:
    st.session_state[FLASH] = (kind, message)


def show_flash() -> None:
    kind, message = st.session_state.pop(FLASH, (None, None))
    if kind == "success":
        st.success(message)
    elif kind == "warning":
        st.warning(message)
    elif kind == "error":
        st.error(message)


@st.dialog("Remove recipient")
def confirm_remove(recipient_id: int, email: str) -> None:
    st.write(f"Remove {email}? Their email history is removed too.")
    if st.button("Remove", type="primary"):
        with Session(engine) as session:
            repo.remove_recipient(session, recipient_id)
        flash("success", f"Removed {email}")
        st.rerun()


def add_form() -> None:
    with st.form("add-recipient", clear_on_submit=True, border=False):
        cols = st.columns([4, 1])
        email = cols[0].text_input(
            "Email address", placeholder="you@company.com", label_visibility="collapsed"
        )
        if cols[1].form_submit_button("Add", type="primary", width="stretch"):
            try:
                added = pipeline.add_recipient(engine, settings, email)
            except repo.RepoError as exc:
                flash("error", str(exc))
            else:
                if added.confirmation_sent:
                    flash("success", f"Confirmation email sent to {added.email}.")
                else:
                    flash("warning", f"Added {added.email}, but the confirmation email was "
                          f"not sent: {added.problem}")  # fmt: skip
            st.rerun()


def recipients_card(recipients: list[Recipient]) -> Recipient | None:
    """The recipients table; returns the selected recipient."""
    with st.container(border=True):
        st.subheader("Recipients")
        st.caption("The owner also gets system emails (budget warnings, broken sources).")
        add_form()
        if not recipients:
            st.info("No recipients yet. Add an address to start getting digests.")
            return None
        event = st.dataframe(
            [
                {
                    "Email": r.email,
                    "Status": STATUS_LABELS[r.status],
                    "Owner": "Owner" if r.is_owner else "",
                    "Added": short_date(r.created_at),
                }
                for r in recipients
            ],
            hide_index=True,
            on_select="rerun",
            selection_mode="single-row",
            key=f"recipients-{st.session_state.get(TABLE_VERSION, 0)}",
            width="stretch",
        )
        rows = list(event.selection.rows) if event else []
        chosen = recipients[rows[0]] if rows else recipients[0]
        if not rows:
            st.caption(f"Settings below are for {chosen.email}. Select a row to change.")
        assert chosen.id is not None
        actions = st.columns(4)
        if (
            chosen.status is RecipientStatus.ACTIVE
            and not chosen.is_owner
            and actions[0].button("Make owner")
        ):
            with Session(engine) as session:
                repo.set_owner(session, chosen.id)
            flash("success", f"{chosen.email} is now the owner.")
            st.rerun()
        if chosen.status in (
            RecipientStatus.PENDING,
            RecipientStatus.UNSUBSCRIBED,
        ) and actions[1].button("Resend confirmation"):
            try:
                pipeline.resend_confirmation(engine, settings, chosen.id)
            except (repo.RepoError, MailerNotConfigured, TransportError) as exc:
                flash("error", str(exc))
            else:
                flash("success", f"Confirmation email sent to {chosen.email}.")
            st.rerun()
        if actions[3].button("Remove", key="remove-recipient"):
            confirm_remove(chosen.id, chosen.email)
        return chosen


def instant_card(recipient: Recipient) -> None:
    assert recipient.id is not None
    with st.container(border=True):
        st.subheader("Instant alerts")
        with st.form(f"instant-{recipient.id}", border=False):
            on = st.toggle("Instant alerts on", value=recipient.instant_on)
            threshold = st.slider(
                "Threshold",
                0,
                100,
                recipient.instant_threshold,
                help="New events scoring at least this are emailed within the hour",
            )
            cap = st.number_input(
                "Daily cap",
                min_value=0,
                max_value=50,
                value=recipient.daily_cap,
                step=1,
                help="Maximum events per day; up to 3 events share one email",
            )
            if st.form_submit_button("Save instant settings", type="primary"):
                with Session(engine) as session:
                    try:
                        repo.update_recipient(
                            session,
                            recipient.id,
                            instant_on=on,
                            instant_threshold=int(threshold),
                            daily_cap=int(cap),
                        )
                    except repo.RepoError as exc:
                        flash("error", str(exc))
                    else:
                        flash("success", "Instant alert settings saved.")
                st.rerun()


def digest_card(recipient: Recipient) -> None:
    assert recipient.id is not None
    with st.container(border=True):
        st.subheader("Digest")
        with st.form(f"digest-{recipient.id}", border=False):
            frequency = st.segmented_control(
                "Frequency",
                list(FREQUENCIES),
                format_func=lambda f: FREQUENCIES[f],
                default=recipient.digest_frequency,
            )
            cols = st.columns(3)
            day = cols[0].selectbox(
                "Day (weekly)",
                list(Weekday),
                index=list(Weekday).index(recipient.digest_day),
                format_func=lambda d: DAY_NAMES[d].removesuffix("s"),
            )
            hour, minute = (int(x) for x in recipient.digest_time.split(":"))
            at = cols[1].time_input("Time", value=time(hour, minute), step=900)
            zones = sorted(available_timezones())
            zone = cols[2].selectbox(
                "Time zone",
                zones,
                index=zones.index(recipient.timezone) if recipient.timezone in zones else 0,
            )
            floor = st.slider(
                "Digest floor",
                0,
                100,
                recipient.digest_floor,
                help="Events below this stay in the app only",
            )
            send_empty = st.toggle(
                "Send a short note when nothing changed", value=recipient.send_empty
            )
            if st.form_submit_button("Save digest settings", type="primary"):
                with Session(engine) as session:
                    try:
                        repo.update_recipient(
                            session,
                            recipient.id,
                            digest_frequency=frequency or recipient.digest_frequency,
                            digest_day=day,
                            digest_time=f"{at:%H:%M}",
                            timezone=zone,
                            digest_floor=floor,
                            send_empty=send_empty,
                        )
                    except repo.RepoError as exc:
                        flash("error", str(exc))
                    else:
                        flash("success", "Digest settings saved.")
                st.rerun()
        if recipient.digest_frequency is DigestFrequency.OFF:
            st.caption("Events over the daily cap are sent with the next day's instant alerts.")


def mutes_card(recipient: Recipient) -> None:
    assert recipient.id is not None
    with st.container(border=True):
        st.subheader("Mutes")
        with Session(engine) as session:
            mutes = repo.mutes_for(session, recipient.id)
        if mutes:
            st.caption("Muted updates are never emailed to this address. Click one to unmute.")
            chips = st.columns(3)
            for i, (mute, label) in enumerate(mutes):
                if chips[i % 3].button(f"{label}  \u00d7", key=f"unmute-{mute.id}"):
                    assert mute.id is not None
                    with Session(engine) as session:
                        repo.remove_mute(session, mute.id)
                    flash("success", f"Unmuted {label}.")
                    st.rerun()
        else:
            st.caption("No mutes. Mute a type for a competitor from an email or the Events page.")
        with st.form(f"mute-keyword-{recipient.id}", clear_on_submit=True, border=False):
            cols = st.columns([4, 1])
            keyword = cols[0].text_input(
                "Keyword", placeholder="Mute a keyword, e.g. webinar", label_visibility="collapsed"
            )
            if cols[1].form_submit_button("Mute", width="stretch"):
                with Session(engine) as session:
                    try:
                        repo.add_mute(session, recipient.id, keyword=keyword)
                    except repo.RepoError as exc:
                        flash("error", str(exc))
                    else:
                        flash("success", f"Muted keyword \u201c{keyword.strip()}\u201d.")
                st.rerun()


def test_card(recipient: Recipient) -> None:
    assert recipient.id is not None
    with st.container(border=True):
        st.subheader("Test")
        st.caption("Uses events from the last 30 days, or examples if there are none yet.")
        disabled = recipient.status is not RecipientStatus.ACTIVE
        if st.button("Send test instant alert", disabled=disabled):
            try:
                subject = pipeline.send_test_instant(engine, settings, recipient.id)
            except (repo.RepoError, MailerNotConfigured, TransportError) as exc:
                flash("error", str(exc))
            else:
                flash("success", f"Sent \u201c{subject}\u201d to {recipient.email}.")
            st.rerun()
        if st.button("Send test digest", disabled=disabled):
            try:
                subject = pipeline.send_test_digest(engine, settings, recipient.id)
            except (repo.RepoError, MailerNotConfigured, TransportError) as exc:
                flash("error", str(exc))
            else:
                flash("success", f"Sent \u201c{subject}\u201d to {recipient.email}.")
            st.rerun()
        if disabled:
            st.caption("Available once this address has confirmed.")


def history_card() -> None:
    with st.container(border=True):
        st.subheader("Sent emails")
        with Session(engine) as session:
            sent = repo.email_history(session)
        if not sent:
            st.caption("Nothing sent yet.")
            return
        st.dataframe(
            [
                {
                    "Date": f"{s.send.sent_at:%-d %b %H:%M}",
                    "Type": KIND_LABELS[s.send.kind]
                    + (" (first)" if s.send.is_first_digest else ""),
                    "Recipient": s.recipient,
                    "Subject": s.send.subject,
                    "Events": s.events or "",
                    "Status": SEND_STATUS[s.send.status],
                }
                for s in sent
            ],
            hide_index=True,
            width="stretch",
        )


# --- page ----------------------------------------------------------------------------------

st.title("Email alerts")
st.caption("Radar only sends email. Every address must confirm before it receives anything.")
show_flash()

problem = mailer_problem(settings)
if problem:
    st.warning(
        f"Email is not set up yet: {problem}. Radar keeps your recipients and sends once it "
        "is. Run `radar doctor` to check your email settings."
    )

with Session(engine) as session:
    recipients = repo.list_recipients(session)
    for r in recipients:
        session.expunge(r)

left, right = st.columns([3, 2])
with left:
    selected = recipients_card(recipients)
    if selected is not None:
        instant_card(selected)
        digest_card(selected)
with right:
    if selected is not None:
        mutes_card(selected)
        test_card(selected)
    history_card()
