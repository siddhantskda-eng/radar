"""The only module that talks to OpenAI (ARCHITECTURE.md, "LLM layer").

- `LLM.parse` returns a validated Pydantic object (structured outputs), or raises a typed
  error: `LLMNotConfigured`, `BudgetExceeded`, `LLMRefusal`, `LLMIncomplete`.
- Before every call the run and monthly budgets are checked; after every call an
  `llm_call` row records tokens, cost and latency, and the run's totals are updated.
- A schema validation failure is retried once with the error appended.
- 429 and 5xx responses are retried by the SDK (3 attempts, jittered backoff).
- Requests are sent with `store=False`, so OpenAI does not keep them for later retrieval.
- `LLM.agent` runs a function-calling loop over read-only tools until the model calls the
  final tool, whose arguments are validated against a schema. Tool calls are capped; after
  the cap only the final tool is offered. Every turn is budget-checked and logged.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, TypeVar

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine, func, update
from sqlmodel import Session, col, select

from radar.db.models import LLMCall, Run
from radar.db.types import utcnow
from radar.llm.prompts import Prompt
from radar.settings import Secrets, Settings

log = structlog.get_logger(__name__)

T = TypeVar("T", bound=BaseModel)


class Tier(StrEnum):
    SMALL = "small"
    BALANCED = "balanced"


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class LLMError(Exception):
    def __init__(self, message: str, *, usage: Usage | None = None) -> None:
        super().__init__(message)
        self.usage = usage or Usage()


class LLMNotConfigured(LLMError):
    """No API key, or no model set for the tier."""


def month_start(now: datetime) -> datetime:
    """The 1st of the month (UTC) that `now` falls in: the monthly budget's start."""
    return now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_cost(session: Session, now: datetime) -> float:
    """OpenAI cost since the 1st of the month (UTC)."""
    total = session.exec(
        select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
            LLMCall.created_at >= month_start(now)
        )
    ).one()
    return float(total)


class BudgetExceeded(LLMError):
    """The run or monthly budget is spent; LLM work stops until there is budget again."""


class LLMRefusal(LLMError):
    """The model refused. Not retried."""


class LLMIncomplete(LLMError):
    """The answer was cut off or did not parse. Retried on the next run."""


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str  # JSON text


@dataclass(frozen=True)
class Turn:
    """One model answer in an agent loop: tool calls, and any text it wrote."""

    calls: list[ToolCall] = field(default_factory=list)
    text: str = ""


@dataclass(frozen=True)
class Tool:
    """A function the agent may call. `run` gets the parsed arguments and returns the text
    the model sees; errors it raises are returned to the model as text."""

    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema, strict: every property required, no extras
    run: Callable[[dict[str, Any]], Awaitable[str]] | None = None  # None: the final tool

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "strict": True,
        }


class Backend(Protocol):
    async def parse(
        self, *, model: str, instructions: str, input: str, schema: type[T], cache_key: str
    ) -> tuple[T, Usage]: ...

    async def embed(self, *, model: str, texts: list[str]) -> tuple[list[list[float]], Usage]: ...

    async def respond(
        self,
        *,
        model: str,
        instructions: str,
        items: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: str | None,
        cache_key: str,
    ) -> tuple[Turn, Usage]: ...

    async def aclose(self) -> None: ...


class OpenAIBackend:
    """OpenAI Responses API with structured outputs."""

    def __init__(self, api_key: str, *, max_retries: int = 3, timeout: float = 90.0) -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(api_key=api_key, max_retries=max_retries, timeout=timeout)

    async def parse(
        self, *, model: str, instructions: str, input: str, schema: type[T], cache_key: str
    ) -> tuple[T, Usage]:
        import openai

        try:
            response = await self._client.responses.parse(
                model=model,
                instructions=instructions,
                input=input,
                text_format=schema,
                prompt_cache_key=cache_key,
                store=False,
            )
        except openai.LengthFinishReasonError as exc:
            raise LLMIncomplete("the answer was cut off (output token limit)") from exc
        except openai.ContentFilterFinishReasonError as exc:
            raise LLMRefusal("the answer was blocked by the content filter") from exc

        usage = _usage(response.usage)
        for item in response.output:
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    raise LLMRefusal(f"the model refused: {part.refusal}", usage=usage)
        if response.status == "incomplete":
            reason = getattr(response.incomplete_details, "reason", None) or "unknown"
            raise LLMIncomplete(f"incomplete answer ({reason})", usage=usage)
        parsed = response.output_parsed
        if parsed is None:
            raise LLMIncomplete("no structured output in the answer", usage=usage)
        return parsed, usage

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
        """One turn of function calling. The conversation is resent each turn (store=False)
        without reasoning items, which the API does not require."""
        choice: Any = {"type": "function", "name": tool_choice} if tool_choice else "auto"
        response = await self._client.responses.create(
            model=model,
            instructions=instructions,
            input=items,  # type: ignore[arg-type]
            tools=tools,  # type: ignore[arg-type]
            tool_choice=choice,
            prompt_cache_key=cache_key,
            store=False,
        )
        usage = _usage(response.usage)
        calls: list[ToolCall] = []
        for item in response.output:
            if getattr(item, "type", None) == "function_call":
                calls.append(
                    ToolCall(
                        call_id=str(getattr(item, "call_id", "")),
                        name=str(getattr(item, "name", "")),
                        arguments=str(getattr(item, "arguments", "") or "{}"),
                    )
                )
            for part in getattr(item, "content", None) or []:
                if getattr(part, "type", None) == "refusal":
                    raise LLMRefusal(f"the model refused: {part.refusal}", usage=usage)
        if response.status == "incomplete" and not calls:
            reason = getattr(response.incomplete_details, "reason", None) or "unknown"
            raise LLMIncomplete(f"incomplete answer ({reason})", usage=usage)
        return Turn(calls=calls, text=response.output_text or ""), usage

    async def embed(self, *, model: str, texts: list[str]) -> tuple[list[list[float]], Usage]:
        response = await self._client.embeddings.create(model=model, input=texts)
        vectors = [d.embedding for d in sorted(response.data, key=lambda d: d.index)]
        tokens = int(getattr(response.usage, "prompt_tokens", 0) or 0)
        return vectors, Usage(input_tokens=tokens)

    async def aclose(self) -> None:
        await self._client.close()


def _usage(raw: object) -> Usage:
    if raw is None:
        return Usage()
    details = getattr(raw, "input_tokens_details", None)
    return Usage(
        input_tokens=int(getattr(raw, "input_tokens", 0) or 0),
        cached_input_tokens=int(getattr(details, "cached_tokens", 0) or 0),
        output_tokens=int(getattr(raw, "output_tokens", 0) or 0),
    )


class LLM:
    def __init__(
        self,
        backend: Backend,
        *,
        settings: Settings,
        engine: Engine,
        run_id: int | None = None,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.backend = backend
        self.settings = settings
        self.engine = engine
        self.run_id = run_id
        self.now = now

    def model_for(self, tier: Tier) -> str:
        model = getattr(self.settings.models, tier.value)
        if not model:
            raise LLMNotConfigured(f"models.{tier.value} is not set in config.yaml")
        return str(model)

    async def parse(
        self, *, tier: Tier, prompt: Prompt, input: str, schema: type[T], stage: str
    ) -> T:
        model = self.model_for(tier)
        text = input
        for attempt in (1, 2):
            self.check_budget()
            started = time.monotonic()
            try:
                result, usage = await self.backend.parse(
                    model=model,
                    instructions=prompt.text,
                    input=text,
                    schema=schema,
                    cache_key=prompt.id,
                )
            except LLMError as exc:
                self._record(stage, model, prompt.id, exc.usage, started)
                raise
            except ValidationError as exc:
                self._record(stage, model, prompt.id, Usage(), started)
                if attempt == 2:
                    raise LLMIncomplete(f"answer did not match the schema: {exc}") from exc
                log.info("llm_schema_retry", stage=stage, errors=exc.error_count())
                text = (
                    f"{input}\n\nYour previous answer did not match the required format:\n"
                    f"{exc}\nAnswer again, following the format exactly."
                )
                continue
            self._record(stage, model, prompt.id, usage, started)
            return result
        raise AssertionError("unreachable")

    async def agent(
        self,
        *,
        tier: Tier,
        prompt: Prompt,
        input: str,
        tools: list[Tool],
        final: Tool,
        schema: type[T],
        stage: str,
        max_tool_calls: int = 10,
    ) -> T:
        """Run the tools the model asks for until it calls `final`; return its validated
        arguments. Raises LLMIncomplete if it never submits a valid answer."""
        model = self.model_for(tier)
        by_name = {t.name: t for t in tools}
        items: list[dict[str, Any]] = [{"role": "user", "content": input}]
        used = 0
        invalid = 0
        force = max_tool_calls == 0
        for _ in range(max_tool_calls + 4):
            self.check_budget()
            offered = [final] if force else [*tools, final]
            started = time.monotonic()
            try:
                turn, usage = await self.backend.respond(
                    model=model,
                    instructions=prompt.text,
                    items=items,
                    tools=[t.spec() for t in offered],
                    tool_choice=final.name if force else None,
                    cache_key=prompt.id,
                )
            except LLMError as exc:
                self._record(stage, model, prompt.id, exc.usage, started)
                raise
            self._record(stage, model, prompt.id, usage, started)
            if not turn.calls:
                if force:
                    raise LLMIncomplete("the agent did not submit an answer")
                if turn.text:
                    items.append({"role": "assistant", "content": turn.text})
                force = True
                continue
            for call in turn.calls:
                items.append(
                    {"type": "function_call", "call_id": call.call_id, "name": call.name,
                     "arguments": call.arguments}
                )  # fmt: skip
                if call.name == final.name:
                    try:
                        return schema.model_validate_json(call.arguments)
                    except ValidationError as exc:
                        invalid += 1
                        if invalid > 1:
                            raise LLMIncomplete(f"the agent's answer is invalid: {exc}") from exc
                        output = f"Invalid answer, fix it and submit again: {exc}"
                elif call.name not in by_name:
                    output = f"Unknown tool {call.name!r}."
                elif used >= max_tool_calls:
                    output = f"Tool limit reached. Call {final.name} now with what you have."
                else:
                    used += 1
                    output = await _run_tool(by_name[call.name], call.arguments)
                items.append(
                    {"type": "function_call_output", "call_id": call.call_id, "output": output}
                )
            force = force or used >= max_tool_calls
        raise LLMIncomplete("the agent used too many turns without submitting")

    @property
    def can_embed(self) -> bool:
        return bool(self.settings.models.embedding)

    async def embed(self, texts: list[str], *, stage: str) -> list[list[float]]:
        """Embedding vectors for `texts`, in order. Budget-checked and logged like parse."""
        model = self.settings.models.embedding
        if not model:
            raise LLMNotConfigured("models.embedding is not set in config.yaml")
        if not texts:
            return []
        self.check_budget()
        started = time.monotonic()
        vectors, usage = await self.backend.embed(model=model, texts=texts)
        self._record(stage, model, "embedding", usage, started)
        return vectors

    # --- budget and cost --------------------------------------------------------------------

    def check_budget(self) -> None:
        limits = self.settings.limits
        with Session(self.engine) as session:
            if self.run_id is not None:
                run_cost = session.exec(
                    select(func.coalesce(func.sum(LLMCall.cost_usd), 0.0)).where(
                        LLMCall.run_id == self.run_id
                    )
                ).one()
                if run_cost >= limits.max_usd_per_run:
                    raise BudgetExceeded(
                        f"this run spent ${run_cost:.2f} of its "
                        f"${limits.max_usd_per_run:.2f} budget (limits.max_usd_per_run)"
                    )
            month_cost = self.month_cost(session)
        if month_cost >= limits.max_usd_per_month:
            raise BudgetExceeded(
                f"this month's OpenAI cost is ${month_cost:.2f} of the "
                f"${limits.max_usd_per_month:.2f} budget (limits.max_usd_per_month)"
            )

    def month_cost(self, session: Session) -> float:
        return month_cost(session, self.now())

    def cost(self, model: str, usage: Usage) -> float:
        price = self.settings.prices_usd_per_1m_tokens.get(model)
        if price is None:
            return 0.0
        cached_price = price.cached_input if price.cached_input is not None else price.input
        uncached = max(usage.input_tokens - usage.cached_input_tokens, 0)
        return (
            uncached * price.input
            + usage.cached_input_tokens * cached_price
            + usage.output_tokens * price.output
        ) / 1_000_000

    def _record(
        self, stage: str, model: str, prompt_version: str, usage: Usage, started: float
    ) -> None:
        cost = self.cost(model, usage)
        if model not in self.settings.prices_usd_per_1m_tokens:
            log.warning("llm_price_missing", model=model)
        with Session(self.engine) as session:
            session.add(
                LLMCall(
                    run_id=self.run_id,
                    stage=stage,
                    model=model,
                    prompt_version=prompt_version,
                    input_tokens=usage.input_tokens,
                    cached_input_tokens=usage.cached_input_tokens,
                    output_tokens=usage.output_tokens,
                    cost_usd=cost,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    created_at=self.now(),
                )
            )
            if self.run_id is not None:
                session.exec(
                    update(Run)
                    .where(col(Run.id) == self.run_id)
                    .values(
                        cost_usd=Run.cost_usd + cost,
                        input_tokens=Run.input_tokens + usage.input_tokens,
                        output_tokens=Run.output_tokens + usage.output_tokens,
                    )
                )
            session.commit()

    async def aclose(self) -> None:
        await self.backend.aclose()


async def _run_tool(tool: Tool, arguments: str) -> str:
    assert tool.run is not None
    try:
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            return "Error: arguments must be a JSON object."
        return await tool.run(args)
    except Exception as exc:  # a tool failure is information for the model, not a crash
        log.info("agent_tool_error", tool=tool.name, error=f"{exc.__class__.__name__}: {exc}")
        return f"Error: {exc.__class__.__name__}: {exc}"


LLMFactory = Callable[[Settings, Engine, int], "LLM | None"]


def default_llm(settings: Settings, engine: Engine, run_id: int) -> LLM | None:
    """An OpenAI-backed client, or None when no API key or no small model is set (LLM
    stages are then skipped with a note)."""
    key = Secrets().openai_api_key
    if key is None or not settings.models.small:
        return None
    backend = OpenAIBackend(key.get_secret_value())
    return LLM(backend, settings=settings, engine=engine, run_id=run_id)
