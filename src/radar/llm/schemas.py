"""Structured outputs. Every model answer is parsed into one of these (ARCHITECTURE.md,
"Output schemas").

OpenAI's strict structured outputs require every field to be present, so optional values
are `X | None` without defaults, and lists may be empty. Length limits that the schema
cannot express are enforced in code after parsing.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

ClassifiedType = Literal[
    "feature", "campaign", "partnership", "pricing", "expansion", "funding", "hiring", "other",
    "noise",
]  # fmt: skip


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Entities(_Strict):
    features: list[str]
    partners: list[str]
    regions: list[str]
    plans: list[str]
    prices: list[str]


class ChangeClassification(_Strict):
    event_type: ClassifiedType
    title: str
    summary: str
    entities: Entities
    effective_date: str | None  # YYYY-MM-DD when the text states it
    evidence_quote: str
    evidence_side: Literal["added", "removed"]
    is_announcement: bool


class Relevance(_Strict):
    overlap: float  # 0 to 1: how much the event touches the user's product, per the profile
    reason: str  # one line, "why it matters to you", grounded in the profile
    matched_profile_terms: list[str]  # profile terms the reason relies on, as written there


class EmailSummary(_Strict):
    headline: str
    summary: str  # at most 60 words
    why_it_matters: str  # at most 25 words


class PricePlan(_Strict):
    name: str  # as written on the page
    price: str | None  # as written, e.g. "$39", "39 EUR", "Free", "Contact sales"; None if absent
    currency: str | None  # ISO code or symbol when stated
    period: str | None  # as written, e.g. "per month", "/yr", "billed annually"; None if absent
    key_limits: list[str]  # limits as written, e.g. "Up to 10 users", "5,000 API calls/month"


class PricingTable(_Strict):
    plans: list[PricePlan]


SourceProposalKind = Literal["feed", "page", "pricing"]
SourceProposalLabel = Literal[
    "changelog", "blog", "pricing", "homepage", "newsroom", "partners", "integrations", "docs",
    "other",
]  # fmt: skip


class ProposedSource(_Strict):
    url: str
    kind: SourceProposalKind  # feed (RSS/Atom URL), page, or pricing page
    label: SourceProposalLabel
    reason: str  # one line for the user: where it was found and why it is worth watching
    confidence: float  # 0 to 1


class SourceProposal(_Strict):
    sources: list[ProposedSource]
