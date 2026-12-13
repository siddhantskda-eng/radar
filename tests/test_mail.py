"""Mail building blocks: tokens, message headers, rendering, SMTP transport."""

from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
from aiosmtpd.controller import Controller

from radar.enums import EventType
from radar.mail import tokens
from radar.mail.content import CompetitorGroup, DigestContent, EventItem, Footer
from radar.mail.mailer import mailer_problem
from radar.mail.render import render_digest
from radar.mail.transport import OutgoingEmail, SmtpTransport, TransportError, build_message
from radar.settings import Settings

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
LONG_URL = "https://links.example.com/u/one-click/" + "x" * 150 + "." + "y" * 43
SECRET = "s" * 40


# --- tokens --------------------------------------------------------------------------------


def test_token_round_trip() -> None:
    token = tokens.make(SECRET, recipient_id=7, action=tokens.Action.CONFIRM, now=NOW,
                        target="a@b.io", ttl=timedelta(days=7))  # fmt: skip
    parsed = tokens.read(SECRET, token, action=tokens.Action.CONFIRM, now=NOW)
    assert (parsed.recipient_id, parsed.target) == (7, "a@b.io")


def test_token_rejects_tampering_other_actions_and_expiry() -> None:
    token = tokens.make(SECRET, recipient_id=7, action=tokens.Action.CONFIRM, now=NOW,
                        ttl=timedelta(days=7))  # fmt: skip
    payload, sig = token.split(".")
    forged = tokens.make("x" * 40, recipient_id=8, action=tokens.Action.CONFIRM, now=NOW)
    with pytest.raises(tokens.InvalidToken):
        tokens.read(SECRET, f"{forged.split('.')[0]}.{sig}", action=tokens.Action.CONFIRM,
                    now=NOW)  # fmt: skip
    with pytest.raises(tokens.InvalidToken):
        tokens.read(SECRET, payload, action=tokens.Action.CONFIRM, now=NOW)
    with pytest.raises(tokens.InvalidToken):
        tokens.read(SECRET, token, action=tokens.Action.UNSUBSCRIBE, now=NOW)
    with pytest.raises(tokens.ExpiredToken):
        tokens.read(SECRET, token, action=tokens.Action.CONFIRM, now=NOW + timedelta(days=8))


def test_unsubscribe_token_never_expires() -> None:
    token = tokens.make(SECRET, recipient_id=1, action=tokens.Action.UNSUBSCRIBE, now=NOW)
    later = NOW + timedelta(days=3650)
    assert tokens.read(SECRET, token, action=tokens.Action.UNSUBSCRIBE, now=later).recipient_id == 1


def test_csrf_is_bound_to_the_token() -> None:
    a = tokens.make(SECRET, recipient_id=1, action=tokens.Action.CONFIRM, now=NOW)
    b = tokens.make(SECRET, recipient_id=2, action=tokens.Action.CONFIRM, now=NOW)
    assert tokens.csrf_ok(SECRET, a, tokens.csrf(SECRET, a))
    assert not tokens.csrf_ok(SECRET, a, tokens.csrf(SECRET, b))


# --- message -------------------------------------------------------------------------------


def email_settings(tmp_path: Path, **email: Any) -> Settings:
    data: dict[str, Any] = {
        "from": "alerts@radar.example.com",
        "sender": {"name": "Asha", "contact": "asha@example.com", "postal_address": "1 Main St"},
    }
    data.update(email)
    return Settings(data_dir=tmp_path / "data", email=data)  # type: ignore[arg-type]


def test_headers(tmp_path: Path) -> None:
    settings = email_settings(tmp_path)
    msg = build_message(settings, OutgoingEmail(
        to="r@example.org", subject="Hi", html="<p>Hi</p>", text="Hi",
        unsubscribe_url="https://links.example.com/u/one-click/t"))  # fmt: skip
    assert msg["From"] == "Asha via Radar <alerts@radar.example.com>"
    assert msg["Reply-To"] == "asha@example.com"
    assert msg["Message-ID"].endswith("@radar.example.com>")
    assert msg["List-Unsubscribe"] == "<https://links.example.com/u/one-click/t>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    types = [p.get_content_type() for p in msg.iter_parts()]
    assert types == ["text/plain", "text/html"]


def test_mailer_problem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = email_settings(tmp_path)
    assert "smtp.host" in (mailer_problem(settings) or "")
    settings = email_settings(tmp_path, smtp={"host": "smtp.example.com", "username": "u"})
    assert "SMTP_PASSWORD" in (mailer_problem(settings) or "")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    assert "LINK_SECRET" in (mailer_problem(settings) or "")
    monkeypatch.setenv("LINK_SECRET", "short")
    assert "LINK_SECRET" in (mailer_problem(settings) or "")
    monkeypatch.setenv("LINK_SECRET", SECRET)
    assert mailer_problem(settings) is None


# --- rendering -----------------------------------------------------------------------------


def item(title: str, **kw: Any) -> EventItem:
    data: dict[str, Any] = {
        "event_id": 1, "competitor": "Acme", "event_type": EventType.FEATURE, "title": title,
        "summary": "A summary.", "date_label": "11 Dec", "url": "https://acme.io/changelog",
        "source_name": "Changelog", "evidence_quote": "New: Stripe Connect integration",
    }  # fmt: skip
    data.update(kw)
    return EventItem(**data)


def digest(**kw: Any) -> DigestContent:
    data: dict[str, Any] = {
        "kind": "weekly", "period_label": "8\u201314 Dec", "changes": 12,
        "competitors_changed": 5, "top": [item("Launched Stripe Connect")], "groups": [],
        "already_sent": [], "quiet": ["Brightly"], "broken_sources": [],
        "footer": Footer(recipient="r@example.org", watched=["Acme", "Brightly"],
                         sender_name="Asha", sender_contact="asha@example.com",
                         postal_address="1 Main St", unsubscribe_url="https://l/u/tok",
                         schedule_label="Weekly, Mondays 08:00 (UTC)"),
    }  # fmt: skip
    data.update(kw)
    return DigestContent(**data)


def test_digest_subjects() -> None:
    two = [item("A"), item("B")]
    assert render_digest(digest(top=two)).subject == (
        "[Radar] Weekly digest: 2 updates worth your time (8\u201314 Dec)"
    )
    daily = digest(kind="daily", period_label="14 Dec", top=two[:1])
    assert render_digest(daily).subject == "[Radar] Daily digest: 1 update (14 Dec)"
    first = digest(kind="first", top=two)
    assert (
        render_digest(first).subject == "[Radar] Your first digest: 2 updates from the last 30 days"
    )
    assert (
        render_digest(digest(top=[])).subject
        == "[Radar] Weekly digest: no new updates (8\u201314 Dec)"
    )
    assert render_digest(digest(test=True)).subject.startswith("[Radar test] ")


def test_digest_body_html_and_text() -> None:
    content = digest(
        top=[item("Launched <b>Stripe</b> Connect", reason="Matches your payouts feature")],
        groups=[CompetitorGroup("Brightly", [item("Raised prices", competitor="Brightly",
                event_type=EventType.PRICING, score=55, url="https://brightly.io/pricing")])],
        quiet=["Corewise"],
        broken_sources=["Acme: Pricing (https://acme.io/pricing)"],
    )  # fmt: skip
    r = render_digest(content)
    # Escaped, never raw HTML from stored text.
    assert "Launched &lt;b&gt;Stripe&lt;/b&gt; Connect" in r.html
    assert "<b>Stripe</b>" not in r.html
    assert "Matches your payouts feature" in r.html
    assert "No changes: Corewise" in r.html
    assert "stopped working" in r.html
    assert 'lang="en"' in r.html and "https://l/u/tok" in r.html
    # The text twin has the same content with full URLs.
    for expected in (
        "Launched <b>Stripe</b> Connect",
        "https://brightly.io/pricing",
        "Unsubscribe: https://l/u/tok",
        "1 Main St",
        "BY COMPETITOR",
        "Pricing",
    ):
        assert expected in r.text  # fmt: skip


def test_first_digest_intro_and_removed_evidence() -> None:
    removed = item("Removed the free tier", evidence_removed=True)
    r = render_digest(digest(kind="first", frequency_label="daily", top=[removed]))
    assert "From now on you'll get daily digests" in r.html
    assert "line-through" in r.html
    assert "Removed: " in r.text


# --- SMTP ----------------------------------------------------------------------------------


class _Collector:
    def __init__(self) -> None:
        self.messages: list[Message] = []

    async def handle_DATA(self, server: object, session: object, envelope: Any) -> str:
        self.messages.append(message_from_bytes(envelope.content))
        return "250 OK"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_smtp_transport_delivers(tmp_path: Path) -> None:
    collector = _Collector()
    port = _free_port()
    controller = Controller(collector, hostname="127.0.0.1", port=port)
    controller.start()
    try:
        settings = email_settings(tmp_path, smtp={"host": "127.0.0.1", "port": port,
                                                  "starttls": False})  # fmt: skip
        transport = SmtpTransport(settings, None, timeout=5)
        result = asyncio.run(transport.send(OutgoingEmail(
            to="r@example.org", subject="Test", html="<p>Hello</p>", text="Hello",
            unsubscribe_url=LONG_URL)))  # fmt: skip
    finally:
        controller.stop()
    assert result.accepted and result.provider_message_id
    [received] = collector.messages
    assert received["Subject"] == "Test" and received["To"] == "r@example.org"
    # What arrives over the wire keeps the one-click URL usable.
    assert received["List-Unsubscribe"] == f"<{LONG_URL}>"


def test_smtp_transport_error(tmp_path: Path) -> None:
    settings = email_settings(tmp_path, smtp={"host": "127.0.0.1", "port": _free_port(),
                                              "starttls": False})  # fmt: skip
    with pytest.raises(TransportError, match=r"SMTP 127\.0\.0\.1"):
        asyncio.run(SmtpTransport(settings, None, timeout=2).send(OutgoingEmail(
            to="r@example.org", subject="x", html="x", text="x")))  # fmt: skip


def test_long_unsubscribe_url_is_not_encoded(tmp_path: Path) -> None:
    url = LONG_URL
    msg = build_message(email_settings(tmp_path), OutgoingEmail(
        to="r@example.org", subject="Weekly digest: 4 updates (8\u201314 Dec)",
        html="<p>Hi</p>", text="Hi", unsubscribe_url=url))  # fmt: skip
    raw = msg.as_bytes()
    assert f"List-Unsubscribe: <{url}>".encode() in raw
    assert message_from_bytes(raw)["List-Unsubscribe"] == f"<{url}>"
