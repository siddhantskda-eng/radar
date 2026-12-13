"""Email transports (ARCHITECTURE.md, "Transport"). SMTP in this step; Resend in step 8.

Headers follow the design: `From: "<sender> via Radar" <email.from>`, `Reply-To` the
sender contact when it is an address, a `Message-ID` on the sending domain, and the
RFC 8058 one-click `List-Unsubscribe` pair when the email has an unsubscribe link.
No open or click tracking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, formataddr, make_msgid
from typing import Protocol

from radar.db.types import utcnow
from radar.settings import Secrets, Settings

EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

# RFC 5322 allows 998-character lines. With the default 78, Python RFC 2047-encodes
# headers that hold one long unbreakable token, which turns the List-Unsubscribe URL into
# "=?utf-8?q?...?=" that mail clients cannot use.
POLICY = SMTP.clone(max_line_length=998)


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    html: str
    text: str
    unsubscribe_url: str | None = None  # one-click URL for the List-Unsubscribe header
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SendResult:
    accepted: bool
    provider_message_id: str | None = None
    error: str | None = None


class TransportError(Exception):
    """The transport did not accept the message. Retried by the runner, then next run."""


class Transport(Protocol):
    async def send(self, msg: OutgoingEmail) -> SendResult: ...


def build_message(settings: Settings, msg: OutgoingEmail) -> EmailMessage:
    email = settings.email
    domain = email.from_address.rsplit("@", 1)[1]
    m = EmailMessage(policy=POLICY)
    m["From"] = formataddr((f"{email.sender.name} via Radar", email.from_address))
    m["To"] = msg.to
    m["Subject"] = msg.subject
    m["Date"] = format_datetime(utcnow())
    m["Message-ID"] = make_msgid(idstring="radar", domain=domain)
    if EMAIL_RE.fullmatch(email.sender.contact or ""):
        m["Reply-To"] = email.sender.contact
    if msg.unsubscribe_url:
        m["List-Unsubscribe"] = f"<{msg.unsubscribe_url}>"
        m["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    m["Auto-Submitted"] = "auto-generated"
    for name, value in msg.headers.items():
        m[name] = value
    m.set_content(msg.text)
    m.add_alternative(msg.html, subtype="html")
    return m


class SmtpTransport:
    """SMTP with STARTTLS (port 587) or implicit TLS (port 465)."""

    def __init__(self, settings: Settings, password: str | None, *, timeout: float = 30) -> None:
        self.settings = settings
        self.password = password
        self.timeout = timeout

    async def send(self, msg: OutgoingEmail) -> SendResult:
        import aiosmtplib

        smtp = self.settings.email.smtp
        message = build_message(self.settings, msg)
        implicit_tls = smtp.port == 465
        try:
            # Sent as bytes we serialized: aiosmtplib would re-serialize a message object
            # with the default 78-character policy and encode List-Unsubscribe again.
            await aiosmtplib.send(
                message.as_bytes(policy=POLICY),
                sender=self.settings.email.from_address,
                recipients=[msg.to],
                hostname=smtp.host,
                port=smtp.port,
                username=smtp.username or None,
                password=self.password if smtp.username else None,
                use_tls=implicit_tls,
                start_tls=smtp.starttls and not implicit_tls,
                timeout=self.timeout,
            )
        except (aiosmtplib.SMTPException, OSError) as exc:
            raise TransportError(f"SMTP {smtp.host}:{smtp.port}: {exc}") from exc
        return SendResult(accepted=True, provider_message_id=message["Message-ID"])


def transport_problem(settings: Settings) -> str | None:
    """Why email cannot be sent with this config, or None if it can."""
    email = settings.email
    if email.transport == "resend":
        return "the Resend transport arrives in a later build step; use email.transport: smtp"
    if not email.smtp.host:
        return "email.smtp.host is not set in config.yaml"
    if email.smtp.username and Secrets().smtp_password is None:
        return "SMTP_PASSWORD is not set in .env"
    return None


def default_transport(settings: Settings) -> Transport | None:
    if transport_problem(settings) is not None:
        return None
    password = Secrets().smtp_password
    return SmtpTransport(settings, password.get_secret_value() if password else None)
