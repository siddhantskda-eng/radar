"""A fake LLM backend: answers come from a function of the input, no network."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel
from sqlalchemy import Engine

from radar.llm.client import LLM, Turn, Usage
from radar.llm.schemas import ChangeClassification, EmailSummary, Entities, Relevance
from radar.settings import Settings

T = TypeVar("T", bound=BaseModel)

Answer = BaseModel | dict[str, Any] | Exception
Responder = Callable[[str], Answer]


def relevance(**overrides: Any) -> Relevance:
    data: dict[str, Any] = {
        "overlap": 0.8,
        "reason": "They launched payouts; you list marketplace payouts as a key feature.",
        "matched_profile_terms": ["marketplace payouts"],
    }
    data.update(overrides)
    return Relevance(**data)


def email_summary(**overrides: Any) -> EmailSummary:
    data: dict[str, Any] = {
        "headline": "Launched Stripe Connect integration",
        "summary": "Acme added Stripe Connect so marketplaces can split payouts.",
        "why_it_matters": "Overlaps with your marketplace payouts feature.",
    }
    data.update(overrides)
    return EmailSummary(**data)


DIMENSIONS = 64


def bag_of_words(text: str) -> list[float]:
    """A deterministic stand-in for embeddings: hashed word counts. Texts sharing most
    words have a high cosine similarity; unrelated texts a low one."""
    vector = [0.0] * DIMENSIONS
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIMENSIONS] += 1.0
    return vector


@dataclass
class FakeBackend:
    """`responder` answers classification; relevance and email summaries have defaults
    that `answers` can override per schema."""

    responder: Responder
    usage: Usage = field(default_factory=lambda: Usage(1000, 200, 100))
    calls: list[dict[str, str]] = field(default_factory=list)
    closed: bool = False
    answers: dict[type[BaseModel], Responder] = field(default_factory=dict)
    embed_calls: list[list[str]] = field(default_factory=list)
    other_calls: list[dict[str, str]] = field(default_factory=list)  # relevance, summaries
    # Agent turns, served in order: a Turn, an exception to raise, or a function of the
    # conversation so far. `agent_calls` records what each turn was sent.
    turns: list[Turn | Exception | Callable[[list[dict[str, Any]]], Turn]] = field(
        default_factory=list
    )
    agent_calls: list[dict[str, Any]] = field(default_factory=list)

    async def parse(
        self, *, model: str, instructions: str, input: str, schema: type[T], cache_key: str
    ) -> tuple[T, Usage]:
        if schema is not ChangeClassification:
            self.other_calls.append(
                {"schema": schema.__name__, "model": model, "instructions": instructions,
                 "input": input}
            )  # fmt: skip
            defaults: dict[type[BaseModel], Responder] = {
                Relevance: lambda _: relevance(),
                EmailSummary: lambda _: email_summary(),
            }
            answer = {**defaults, **self.answers}[schema](input)
            if isinstance(answer, Exception):
                raise answer
            return schema.model_validate(answer.model_dump()), self.usage  # type: ignore[union-attr]
        self.calls.append({"model": model, "input": input, "cache_key": cache_key})
        answer = self.responder(input)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            # Validated like the SDK does, so a bad dict raises pydantic's ValidationError.
            return schema.model_validate(answer), self.usage
        return schema.model_validate(answer.model_dump()), self.usage

    async def respond(
        self,
        *,
        model: str,
        instructions: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None,
        cache_key: str,
    ) -> tuple[Turn, Usage]:
        self.agent_calls.append(
            {"model": model, "items": [dict(i) for i in items],
             "tools": [t["name"] for t in tools], "tool_choice": tool_choice}
        )  # fmt: skip
        if not self.turns:
            raise AssertionError("FakeBackend has no agent turn left")
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        if callable(turn):
            turn = turn(items)
        return turn, Usage(500, 0, 50)

    async def embed(self, *, model: str, texts: list[str]) -> tuple[list[list[float]], Usage]:
        self.embed_calls.append(list(texts))
        return [bag_of_words(t) for t in texts], Usage(10 * len(texts), 0, 0)

    async def aclose(self) -> None:
        self.closed = True


def factory(backend: FakeBackend) -> Callable[[Settings, Engine, int], LLM]:
    def make(settings: Settings, engine: Engine, run_id: int) -> LLM:
        return LLM(backend, settings=settings, engine=engine, run_id=run_id)

    return make


def classification(**overrides: Any) -> ChangeClassification:
    data: dict[str, Any] = {
        "event_type": "feature",
        "title": "Launched Stripe Connect integration",
        "summary": "Acme added a Stripe Connect integration for marketplaces.",
        "entities": Entities(
            features=["Stripe Connect"], partners=["Stripe"], regions=[], plans=[], prices=[]
        ),
        "effective_date": None,
        "evidence_quote": "Stripe Connect integration lets marketplaces split payouts",
        "evidence_side": "added",
        "is_announcement": True,
    }
    data.update(overrides)
    return ChangeClassification(**data)
