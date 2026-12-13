"""Sending: builds signed links, delivers through the transport, and logs each send.

The send log (`email_send`, plus `email_event` for the events a digest listed) is written
in one transaction after the transport accepts the message, so a failure leaves nothing
recorded and the email goes out on the next attempt.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

import structlog
from sqlalchemy import Engine
from sqlmodel import Session

from radar.db.models import EmailEvent, EmailSend, Recipient
from radar.db.types import utcnow
from radar.enums import EmailKind, EmailStatus, EventType
from radar.labels import TYPE_LABELS
from radar.mail import tokens
from radar.mail.content import ConfirmContent, FeedbackLinks
from radar.mail.render import Rendered, render_confirm
from radar.mail.transport import OutgoingEmail, Transport, default_transport, transport_problem
from radar.settings import Secrets, Settings

log = structlog.get_logger(__name__)

MIN_SECRET_CHARS = 32


class MailerNotConfigured(Exception):
    pass


class Mailer:
    def __init__(
        self,
        settings: Settings,
        transport: Transport,
        link_secret: str,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.link_secret = link_secret
        self.now = now

    # --- links ------------------------------------------------------------------------------

    def link(
        self,
        action: tokens.Action,
        recipient: Recipient,
        *,
        target: str = "",
        ttl: timedelta | None = None,
        one_click: bool = False,
    ) -> str:
        assert recipient.id is not None
        token = tokens.make(
            self.link_secret,
            recipient_id=recipient.id,
            action=action,
            target=target,
            ttl=ttl,
            now=self.now(),
        )
        path = f"u/one-click/{token}" if one_click else f"{action.value}/{token}"
        return f"{self.settings.email.public_base_url}/{path}"

    def unsubscribe_urls(self, recipient: Recipient) -> tuple[str, str]:
        """The footer link (a page with a button) and the RFC 8058 one-click URL. Bound to
        the address, and never expiring, as unsubscribe links must keep working."""
        page = self.link(tokens.Action.UNSUBSCRIBE, recipient, target=recipient.email)
        one_click = self.link(
            tokens.Action.UNSUBSCRIBE, recipient, target=recipient.email, one_click=True
        )
        return page, one_click

    def event_links(
        self,
        recipient: Recipient,
        *,
        event_id: int,
        competitor_id: int,
        competitor: str,
        event_type: EventType,
    ) -> FeedbackLinks:
        """Feedback and mute links for one event block (valid 30 days). Targets are
        "<address>|<event_id>:<±1>" and "<address>|<competitor_id>:<type>": bound to the
        address like the other links, because SQLite reuses ids."""

        def feedback(value: int) -> str:
            return self.link(
                tokens.Action.FEEDBACK, recipient, target=f"{recipient.email}|{event_id}:{value}",
                ttl=tokens.FEEDBACK_TTL,
            )  # fmt: skip

        return FeedbackLinks(
            useful=feedback(1),
            not_useful=feedback(-1),
            mute=self.link(
                tokens.Action.MUTE,
                recipient,
                target=f"{recipient.email}|{competitor_id}:{event_type.value}",
                ttl=tokens.MUTE_TTL,
            ),
            mute_label=f"Mute {TYPE_LABELS[event_type]} for {competitor}",
        )

    # --- sending ----------------------------------------------------------------------------

    async def deliver(
        self,
        engine: Engine,
        recipient: Recipient,
        rendered: Rendered,
        *,
        kind: EmailKind,
        slot: str | None = None,
        is_first_digest: bool = False,
        event_ids: Sequence[int] = (),
        unsubscribe_url: str | None = None,
    ) -> EmailSend:
        """Send, then log. Raises TransportError (nothing logged) if not accepted."""
        assert recipient.id is not None
        result = await self.transport.send(
            OutgoingEmail(
                to=recipient.email,
                subject=rendered.subject,
                html=rendered.html,
                text=rendered.text,
                unsubscribe_url=unsubscribe_url,
            )
        )
        log.info("email_sent", recipient_id=recipient.id, kind=kind.value, slot=slot)
        return self.record(
            engine,
            recipient.id,
            kind=kind,
            subject=rendered.subject,
            slot=slot,
            is_first_digest=is_first_digest,
            event_ids=event_ids,
            provider_message_id=result.provider_message_id,
        )

    def record(
        self,
        engine: Engine,
        recipient_id: int,
        *,
        kind: EmailKind,
        subject: str,
        slot: str | None = None,
        is_first_digest: bool = False,
        event_ids: Sequence[int] = (),
        provider_message_id: str | None = None,
        status: EmailStatus = EmailStatus.SENT,
    ) -> EmailSend:
        with Session(engine) as session:
            send = EmailSend(
                recipient_id=recipient_id,
                kind=kind,
                subject=subject,
                slot=slot,
                is_first_digest=is_first_digest,
                provider_message_id=provider_message_id,
                status=status,
                sent_at=self.now(),
            )
            session.add(send)
            session.flush()
            assert send.id is not None
            event_kind = EmailKind.INSTANT if kind is EmailKind.INSTANT else EmailKind.DIGEST
            for event_id in dict.fromkeys(event_ids):
                session.add(
                    EmailEvent(
                        email_send_id=send.id,
                        event_id=event_id,
                        recipient_id=recipient_id,
                        kind=event_kind,
                    )
                )
            session.commit()
            session.refresh(send)
            return send

    async def send_confirmation(self, engine: Engine, recipient: Recipient) -> EmailSend:
        sender = self.settings.email.sender
        content = ConfirmContent(
            recipient=recipient.email,
            confirm_url=self.link(
                tokens.Action.CONFIRM, recipient, target=recipient.email, ttl=tokens.CONFIRM_TTL
            ),
            sender_name=sender.name,
            sender_contact=sender.contact,
            postal_address=sender.postal_address,
        )
        return await self.deliver(
            engine, recipient, render_confirm(content), kind=EmailKind.CONFIRM
        )


def mailer_problem(settings: Settings) -> str | None:
    """Why Radar cannot send email with this setup, or None if it can."""
    problem = transport_problem(settings)
    if problem is not None:
        return problem
    secret = Secrets().link_secret
    if secret is None or len(secret.get_secret_value()) < MIN_SECRET_CHARS:
        return f"LINK_SECRET in .env must be at least {MIN_SECRET_CHARS} characters"
    return None


MailerFactory = Callable[[Settings], "Mailer | None"]


def default_mailer(settings: Settings) -> Mailer | None:
    """A mailer for this setup, or None when email is not configured (see mailer_problem)."""
    if mailer_problem(settings) is not None:
        return None
    transport = default_transport(settings)
    secret = Secrets().link_secret
    assert transport is not None and secret is not None
    return Mailer(settings, transport, secret.get_secret_value())


def require_mailer(settings: Settings, factory: MailerFactory = default_mailer) -> Mailer:
    mailer = factory(settings)
    if mailer is None:
        raise MailerNotConfigured(
            f"Email is not set up: {mailer_problem(settings) or 'no transport'}. "
            "Run `radar doctor` for details."
        )
    return mailer
