"""Link service: the pages behind email links (DESIGN.md, "Landing pages for email links").

No GET changes anything: email security scanners open every link, so each GET renders a
page with one button, and only the POST (with a form token bound to the link token)
applies the action. The exception is RFC 8058 one-click unsubscribe, which mail clients
send as a POST without a page.

Routes: /c (confirm), /u (unsubscribe, resubscribe), /u/one-click, /f (feedback on an
event), /m (mute a type for a competitor, with undo).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import structlog
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from jinja2 import Environment, PackageLoader, select_autoescape
from sqlalchemy import Engine
from sqlmodel import Session, col, select
from starlette.middleware.base import RequestResponseEndpoint

from radar.db import repo
from radar.db.models import Competitor, Event, Mute, Recipient
from radar.db.types import utcnow
from radar.enums import EventType, FeedbackVia, RecipientStatus
from radar.labels import TYPE_LABELS
from radar.mail import tokens
from radar.mail.mailer import MailerFactory, default_mailer
from radar.mail.transport import TransportError
from radar.settings import Secrets, Settings

log = structlog.get_logger(__name__)

_ENV = Environment(
    loader=PackageLoader("radar.links", "templates"), autoescape=select_autoescape(["html"])
)

EXPIRED = "This link has expired. Open Radar to change your settings."

SECURITY_HEADERS = {
    # Tokens are in the URL: never send them on as a referrer, never frame the page.
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "Cache-Control": "no-store",
}


def _page(
    title: str,
    *lines: str,
    status: int = 200,
    button: str | None = None,
    action: str = "",
    csrf: str = "",
    do: str = "",
    secondary: bool = False,
    note: str | None = None,
) -> HTMLResponse:
    html = _ENV.get_template("page.html").render(
        title=title,
        lines=lines,
        button=button,
        action=action,
        csrf=csrf,
        do=do,
        secondary=secondary,
        note=note,
    )
    return HTMLResponse(html, status_code=status)


def create_app(
    settings: Settings,
    engine: Engine,
    *,
    link_secret: str | None = None,
    mailer_factory: MailerFactory = default_mailer,
    now: Callable[[], datetime] = utcnow,
) -> FastAPI:
    secret = link_secret
    if secret is None:
        value = Secrets().link_secret
        if value is None:
            raise RuntimeError("LINK_SECRET is not set in .env; email links cannot be checked")
        secret = value.get_secret_value()

    app = FastAPI(title="Radar links", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    def recipient_for(token: str, action: tokens.Action) -> Recipient | None:
        """The recipient a genuine, unexpired token names, if the address still matches."""
        found = recipient_and_detail(token, action)
        return None if found is None or found[1] else found[0]

    def recipient_and_detail(token: str, action: tokens.Action) -> tuple[Recipient, str] | None:
        """As `recipient_for`, for targets "<address>|<detail>" (feedback, mute)."""
        try:
            parsed = tokens.read(secret, token, action=action, now=now())
        except tokens.InvalidToken:
            return None
        address, sep, detail = parsed.target.rpartition("|")
        if not sep:
            address, detail = parsed.target, ""
        with Session(engine) as session:
            recipient = session.get(Recipient, parsed.recipient_id)
            if recipient is None or recipient.email.lower() != address.lower():
                return None
            session.expunge(recipient)
            return recipient, detail

    def form_ok(token: str, csrf: str) -> bool:
        return tokens.csrf_ok(secret, token, csrf)

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz() -> str:
        return "ok"

    # --- confirm ----------------------------------------------------------------------------

    @app.get("/c/{token}")
    def confirm_page(token: str) -> HTMLResponse:
        recipient = recipient_for(token, tokens.Action.CONFIRM)
        if recipient is None:
            return _page("Link expired", EXPIRED, status=400)
        if recipient.status is RecipientStatus.ACTIVE:
            return _page("Already confirmed", f"{recipient.email} already gets Radar alerts.")
        return _page(
            f"Confirm Radar alerts for {recipient.email}?",
            "You'll get digests of competitors' product, pricing and partnership changes.",
            button="Confirm",
            action=f"/c/{token}",
            csrf=tokens.csrf(secret, token),
            do="confirm",
        )

    @app.post("/c/{token}")
    def confirm(token: str, csrf: str = Form("")) -> HTMLResponse:
        recipient = recipient_for(token, tokens.Action.CONFIRM)
        if recipient is None or not form_ok(token, csrf):
            return _page("Link expired", EXPIRED, status=400)
        assert recipient.id is not None
        if recipient.status is RecipientStatus.BOUNCED:
            return _page("Can't confirm", "Email to this address bounced.", status=409)
        with Session(engine) as session:
            repo.confirm_recipient(session, recipient.id, now())
        log.info("recipient_confirmed", recipient_id=recipient.id)
        return _page("Confirmed", "Your first digest arrives after Radar's first check.")

    # --- unsubscribe ------------------------------------------------------------------------

    @app.get("/u/{token}")
    def unsubscribe_page(token: str) -> HTMLResponse:
        recipient = recipient_for(token, tokens.Action.UNSUBSCRIBE)
        if recipient is None:
            return _page("Link expired", EXPIRED, status=400)
        if recipient.status is RecipientStatus.UNSUBSCRIBED:
            return _unsubscribed(recipient, token)
        return _page(
            f"Stop all Radar emails to {recipient.email}?",
            button="Unsubscribe",
            action=f"/u/{token}",
            csrf=tokens.csrf(secret, token),
            do="unsubscribe",
        )

    def _unsubscribed(recipient: Recipient, token: str) -> HTMLResponse:
        return _page(
            "You're unsubscribed",
            f"You won't get any more Radar emails at {recipient.email}.",
            button="Resubscribe",
            action=f"/u/{token}",
            csrf=tokens.csrf(secret, token),
            do="resubscribe",
            secondary=True,
            note="Resubscribing sends a new confirmation email.",
        )

    @app.post("/u/{token}")
    async def unsubscribe(token: str, csrf: str = Form(""), do: str = Form("")) -> HTMLResponse:
        recipient = recipient_for(token, tokens.Action.UNSUBSCRIBE)
        if recipient is None or not form_ok(token, csrf):
            return _page("Link expired", EXPIRED, status=400)
        assert recipient.id is not None
        if do == "resubscribe":
            return await _resubscribe(recipient)
        with Session(engine) as session:
            recipient = repo.unsubscribe_recipient(session, recipient.id)
            session.expunge(recipient)
        log.info("recipient_unsubscribed", recipient_id=recipient.id, via="page")
        return _unsubscribed(recipient, token)

    async def _resubscribe(recipient: Recipient) -> HTMLResponse:
        assert recipient.id is not None
        if recipient.status is RecipientStatus.ACTIVE:
            return _page("Already subscribed", f"{recipient.email} already gets Radar alerts.")
        mailer = mailer_factory(settings)
        if mailer is None:
            return _page(
                "Couldn't send the confirmation",
                "Radar's email is not set up. Ask the person who runs Radar to add you again.",
                status=503,
            )
        with Session(engine) as session:
            row = repo.get_recipient(session, recipient.id)
            row.status = RecipientStatus.PENDING
            session.add(row)
            session.commit()
            session.refresh(row)
            session.expunge(row)
        try:
            await mailer.send_confirmation(engine, row)
        except TransportError as exc:
            log.warning("resubscribe_send_failed", recipient_id=row.id, error=str(exc))
            return _page("Couldn't send the confirmation", "Please try again later.", status=503)
        return _page(
            "Check your inbox",
            f"We sent a confirmation link to {row.email}. Alerts start once you confirm.",
        )

    @app.post("/u/one-click/{token}", response_class=PlainTextResponse)
    def one_click(token: str) -> PlainTextResponse:
        recipient = recipient_for(token, tokens.Action.UNSUBSCRIBE)
        if recipient is None:
            return PlainTextResponse("invalid link", status_code=400)
        assert recipient.id is not None
        if recipient.status is not RecipientStatus.UNSUBSCRIBED:
            with Session(engine) as session:
                repo.unsubscribe_recipient(session, recipient.id)
            log.info("recipient_unsubscribed", recipient_id=recipient.id, via="one-click")
        return PlainTextResponse("unsubscribed")

    # --- feedback ---------------------------------------------------------------------------

    def feedback_target(token: str) -> tuple[Recipient, Event, int] | None:
        found = recipient_and_detail(token, tokens.Action.FEEDBACK)
        if found is None:
            return None
        recipient, detail = found
        event_id, _, value = detail.partition(":")
        if not event_id.isdigit() or value not in ("1", "-1"):
            return None
        with Session(engine) as session:
            event = session.get(Event, int(event_id))
            if event is None:
                return None
            session.expunge(event)
        return recipient, event, int(value)

    @app.get("/f/{token}")
    def feedback_page(token: str) -> HTMLResponse:
        found = feedback_target(token)
        if found is None:
            return _page("Link expired", EXPIRED, status=400)
        _, event, value = found
        return _page(
            "Was this update useful?",
            event.title,
            button="Yes, useful" if value > 0 else "Not useful",
            action=f"/f/{token}",
            csrf=tokens.csrf(secret, token),
            do="vote",
        )

    @app.post("/f/{token}")
    def feedback(token: str, csrf: str = Form("")) -> HTMLResponse:
        found = feedback_target(token)
        if found is None or not form_ok(token, csrf):
            return _page("Link expired", EXPIRED, status=400)
        recipient, event, value = found
        assert event.id is not None
        with Session(engine) as session:
            repo.record_feedback(session, event_id=event.id, value=value, via=FeedbackVia.EMAIL,
                                 recipient_id=recipient.id)  # fmt: skip
        log.info("feedback_recorded", event_id=event.id, value=value, via="email")
        more_or_fewer = "more" if value > 0 else "fewer"
        return _page("Thanks", f"We'll show you {more_or_fewer} updates like this.")

    # --- mute -------------------------------------------------------------------------------

    def mute_target(token: str) -> tuple[Recipient, Competitor, EventType] | None:
        found = recipient_and_detail(token, tokens.Action.MUTE)
        if found is None:
            return None
        recipient, detail = found
        competitor_id, _, kind = detail.partition(":")
        if not competitor_id.isdigit() or kind not in {t.value for t in EventType}:
            return None
        with Session(engine) as session:
            competitor = session.get(Competitor, int(competitor_id))
            if competitor is None:
                return None
            session.expunge(competitor)
        return recipient, competitor, EventType(kind)

    def _mute_text(competitor: Competitor, kind: EventType) -> str:
        return f"{TYPE_LABELS[kind]} updates from {competitor.name}"

    @app.get("/m/{token}")
    def mute_page(token: str) -> HTMLResponse:
        found = mute_target(token)
        if found is None:
            return _page("Link expired", EXPIRED, status=400)
        _, competitor, kind = found
        return _page(
            f"Mute {_mute_text(competitor, kind)}?",
            "You won't get these in alerts or digests. You can undo this in Radar.",
            button="Mute",
            action=f"/m/{token}",
            csrf=tokens.csrf(secret, token),
            do="mute",
        )

    @app.post("/m/{token}")
    def mute(token: str, csrf: str = Form(""), do: str = Form("")) -> HTMLResponse:
        found = mute_target(token)
        if found is None or not form_ok(token, csrf):
            return _page("Link expired", EXPIRED, status=400)
        recipient, competitor, kind = found
        assert recipient.id is not None and competitor.id is not None
        with Session(engine) as session:
            if do == "undo":
                for row in session.exec(
                    select(Mute).where(
                        Mute.recipient_id == recipient.id,
                        Mute.competitor_id == competitor.id,
                        Mute.event_type == kind,
                        col(Mute.keyword).is_(None),
                    )
                ).all():
                    session.delete(row)
                session.commit()
                log.info("mute_removed", recipient_id=recipient.id, via="email")
                return _page("Mute undone", f"You'll get {_mute_text(competitor, kind)} again.")
            repo.add_mute(session, recipient.id, competitor_id=competitor.id, event_type=kind)
        log.info("mute_added", recipient_id=recipient.id, via="email")
        return _page(
            "Muted",
            f"You won't get {_mute_text(competitor, kind)}.",
            button="Undo",
            action=f"/m/{token}",
            csrf=tokens.csrf(secret, token),
            do="undo",
            secondary=True,
        )

    return app
