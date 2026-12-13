"""A fake LLM backend: answers come from a function of the input, no network."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from pydantic import BaseModel
from sqlalchemy import Engine

from radar.llm.client import LLM, Usage
from radar.llm.schemas import ChangeClassification, Entities
from radar.settings import Settings

T = TypeVar("T", bound=BaseModel)

Answer = BaseModel | dict[str, Any] | Exception
Responder = Callable[[str], Answer]


@dataclass
class FakeBackend:
    responder: Responder
    usage: Usage = field(default_factory=lambda: Usage(1000, 200, 100))
    calls: list[dict[str, str]] = field(default_factory=list)
    closed: bool = False

    async def parse(
        self, *, model: str, instructions: str, input: str, schema: type[T], cache_key: str
    ) -> tuple[T, Usage]:
        self.calls.append({"model": model, "input": input, "cache_key": cache_key})
        answer = self.responder(input)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict):
            # Validated like the SDK does, so a bad dict raises pydantic's ValidationError.
            return schema.model_validate(answer), self.usage
        return schema.model_validate(answer.model_dump()), self.usage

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
