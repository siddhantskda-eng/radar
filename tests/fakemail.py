"""A fake email transport and a mailer factory for tests; no network."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from radar.db.types import utcnow
from radar.mail.mailer import Mailer
from radar.mail.transport import OutgoingEmail, SendResult, TransportError
from radar.settings import Settings

SECRET = "test-link-secret-0123456789-abcdefghij"


@dataclass
class FakeTransport:
    sent: list[OutgoingEmail] = field(default_factory=list)
    fail: bool = False

    async def send(self, msg: OutgoingEmail) -> SendResult:
        if self.fail:
            raise TransportError("SMTP test: connection refused")
        self.sent.append(msg)
        return SendResult(accepted=True, provider_message_id=f"<{len(self.sent)}@test>")

    def to(self, address: str) -> list[OutgoingEmail]:
        return [m for m in self.sent if m.to == address]


def factory(
    transport: FakeTransport, now: Callable[[], datetime] = utcnow
) -> Callable[[Settings], Mailer]:
    def make(settings: Settings) -> Mailer:
        return Mailer(settings, transport, SECRET, now=now)

    return make


def no_mailer(settings: Settings) -> None:
    return None
