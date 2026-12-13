"""What an email says, as plain data. Built from stored, validated fields only (PRD
guardrail): templates never see raw page text or model output that skipped validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from radar.enums import EventType

DigestKind = Literal["daily", "weekly", "first"]


@dataclass(frozen=True)
class EventItem:
    event_id: int
    competitor: str
    event_type: EventType
    title: str
    summary: str
    date_label: str  # "11 Dec", in the recipient's time zone
    url: str
    source_name: str  # "Changelog", "Pricing"
    evidence_quote: str
    evidence_removed: bool = False
    more_sources: int = 0
    reason: str | None = None  # "why it matters", from scoring
    score: int | None = None
    links: FeedbackLinks | None = None


@dataclass(frozen=True)
class FeedbackLinks:
    useful: str
    not_useful: str
    mute: str
    mute_label: str  # "Mute Hiring for Acme"


@dataclass(frozen=True)
class CompetitorGroup:
    name: str
    events: list[EventItem]


@dataclass(frozen=True)
class Footer:
    recipient: str
    watched: list[str]  # competitor names: "You get this because you added ..."
    sender_name: str
    sender_contact: str
    postal_address: str
    unsubscribe_url: str
    schedule_label: str = ""  # "Weekly, Mondays 08:00 (Asia/Kolkata)"


@dataclass(frozen=True)
class DigestContent:
    kind: DigestKind
    period_label: str  # "8-14 Dec" (en dash) or "14 Dec"
    changes: int  # changes detected in the period
    competitors_changed: int
    top: list[EventItem]
    groups: list[CompetitorGroup]
    already_sent: list[EventItem]
    quiet: list[str]  # competitors with no events
    broken_sources: list[str]  # owner only: "Acme, Pricing page"
    footer: Footer
    catch_up_days: int = 30
    frequency_label: str = "weekly"  # for the first digest's intro line
    test: bool = False
    type_counts: list[tuple[EventType, int]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.top) + sum(len(g.events) for g in self.groups)

    @property
    def event_ids(self) -> list[int]:
        """Every event the digest lists, including "already sent" lines."""
        ids = [e.event_id for e in self.top]
        ids += [e.event_id for g in self.groups for e in g.events]
        return ids + [e.event_id for e in self.already_sent]


@dataclass(frozen=True)
class ConfirmContent:
    recipient: str
    confirm_url: str
    sender_name: str
    sender_contact: str
    postal_address: str


@dataclass(frozen=True)
class InstantContent:
    events: list[EventItem]
    footer: Footer
    cap_notice: str | None = None
    test: bool = False

    @property
    def event_ids(self) -> list[int]:
        return [e.event_id for e in self.events]


@dataclass(frozen=True)
class BudgetWarningContent:
    month_cost: float
    budget: float
    month_label: str  # "December 2026"
    runs_url: str
    sender_name: str
    sender_contact: str
    postal_address: str
