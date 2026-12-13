"""Email transports (ARCHITECTURE.md, "Transport"): SMTP and the Resend HTTP API.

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

import httpx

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


def from_header(settings: Settings) -> str:
    email = settings.email
    return formataddr((f"{email.sender.name} via Radar", email.from_address))


def reply_to(settings: Settings) -> str | None:
    contact = settings.email.sender.contact or ""
    return contact if EMAIL_RE.fullmatch(contact) else None


def extra_headers(msg: OutgoingEmail) -> dict[str, str]:
    """Headers both transports add: one-click unsubscribe, Auto-Submitted, the caller's."""
    headers: dict[str, str] = {}
    if msg.unsubscribe_url:
        headers["List-Unsubscribe"] = f"<{msg.unsubscribe_url}>"
        headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    headers["Auto-Submitted"] = "auto-generated"
    headers.update(msg.headers)
    return headers


def build_message(settings: Settings, msg: OutgoingEmail) -> EmailMessage:
    domain = settings.email.from_address.rsplit("@", 1)[1]
    m = EmailMessage(policy=POLICY)
    m["From"] = from_header(settings)
    m["To"] = msg.to
    m["Subject"] = msg.subject
    m["Date"] = format_datetime(utcnow())
    m["Message-ID"] = make_msgid(idstring="radar", domain=domain)
    if (address := reply_to(settings)) is not None:
        m["Reply-To"] = address
    for name, value in extra_headers(msg).items():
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


RESEND_URL = "https://api.resend.com/emails"


class ResendTransport:
    """Resend's HTTP API. Resend sets the Message-ID; its email id is kept as the provider
    message id. Any answer but 2xx raises TransportError, so the send is retried."""

    def __init__(
        self,
        settings: Settings,
        api_key: str,
        *,
        timeout: float = 30,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.api_key = api_key
        self.timeout = timeout
        self.http_transport = http_transport

    def payload(self, msg: OutgoingEmail) -> dict[str, object]:
        body: dict[str, object] = {
            "from": from_header(self.settings),
            "to": [msg.to],
            "subject": msg.subject,
            "html": msg.html,
            "text": msg.text,
            "headers": extra_headers(msg),
        }
        if (address := reply_to(self.settings)) is not None:
            body["reply_to"] = address
        return body

    async def send(self, msg: OutgoingEmail) -> SendResult:
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, transport=self.http_transport
            ) as client:
                response = await client.post(
                    RESEND_URL,
                    json=self.payload(msg),
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.HTTPError as exc:
            raise TransportError(f"Resend: {exc.__class__.__name__}: {exc}") from exc
        if response.status_code >= 300:
            raise TransportError(f"Resend: HTTP {response.status_code}: {_resend_error(response)}")
        try:
            message_id = str(response.json().get("id") or "") or None
        except ValueError:
            message_id = None
        return SendResult(accepted=True, provider_message_id=message_id)


def _resend_error(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict):
        return str(data.get("message") or data.get("name") or data)[:200]
    return str(data)[:200]


def transport_problem(settings: Settings) -> str | None:
    """Why email cannot be sent with this config, or None if it can."""
    email = settings.email
    if email.transport == "resend":
        if Secrets().resend_api_key is None:
            return "RESEND_API_KEY is not set in .env"
        return None
    if not email.smtp.host:
        return "email.smtp.host is not set in config.yaml"
    if email.smtp.username and Secrets().smtp_password is None:
        return "SMTP_PASSWORD is not set in .env"
    return None


def default_transport(settings: Settings) -> Transport | None:
    if transport_problem(settings) is not None:
        return None
    secrets = Secrets()
    if settings.email.transport == "resend":
        assert secrets.resend_api_key is not None
        return ResendTransport(settings, secrets.resend_api_key.get_secret_value())
    password = secrets.smtp_password
    return SmtpTransport(settings, password.get_secret_value() if password else None)
