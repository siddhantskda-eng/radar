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
