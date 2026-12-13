"""LLM client: cost, budget guard, validation retry, typed errors; evidence check; schemas."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from openai.lib._pydantic import to_strict_json_schema
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar.db.models import LLMCall, Run
from radar.enums import RunTrigger
from radar.llm.client import (
    LLM,
    BudgetExceeded,
    LLMIncomplete,
    LLMNotConfigured,
    LLMRefusal,
    OpenAIBackend,
    Tier,
    Usage,
    default_llm,
)
from radar.llm.evidence import normalize, quote_found
from radar.llm.prompts import load_prompt
from radar.llm.schemas import ChangeClassification
from radar.settings import Settings
from tests.fakellm import FakeBackend, classification

MODEL = "small-model"
PRICES = {MODEL: {"input": 1.0, "cached_input": 0.1, "output": 4.0}}


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    data: dict[str, object] = {
        "data_dir": tmp_path / "data",
        "models": {"small": MODEL},
        "prices_usd_per_1m_tokens": PRICES,
    }
    data.update(overrides)
    return Settings(**data)  # type: ignore[arg-type]


def new_run(engine: Engine) -> int:
    with Session(engine) as s:
        run = Run(trigger=RunTrigger.MANUAL)
        s.add(run)
        s.commit()
        assert run.id is not None
        return run.id


def call(llm: LLM) -> ChangeClassification:
    return asyncio.run(
        llm.parse(
            tier=Tier.SMALL,
            prompt=load_prompt("classify.v1"),
            input="text",
            schema=ChangeClassification,
            stage="classify",
        )
    )


def test_call_records_cost_and_run_totals(engine: Engine, tmp_path: Path) -> None:
    run_id = new_run(engine)
    backend = FakeBackend(lambda _: classification(), usage=Usage(1000, 200, 100))
    llm = LLM(backend, settings=make_settings(tmp_path), engine=engine, run_id=run_id)
    result = call(llm)
    assert result.event_type == "feature"
    assert backend.calls[0]["model"] == MODEL
    assert backend.calls[0]["cache_key"] == "classify.v1"
    # 800 uncached x $1 + 200 cached x $0.10 + 100 output x $4, per 1M tokens.
    expected = (800 * 1.0 + 200 * 0.1 + 100 * 4.0) / 1_000_000
    with Session(engine) as s:
        [row] = s.exec(select(LLMCall)).all()
        run = s.get(Run, run_id)
    assert row.cost_usd == pytest.approx(expected)
    assert (row.input_tokens, row.cached_input_tokens, row.output_tokens) == (1000, 200, 100)
    assert row.prompt_version == "classify.v1" and row.stage == "classify"
    assert run is not None and run.cost_usd == pytest.approx(expected)
    assert (run.input_tokens, run.output_tokens) == (1000, 100)


def test_cached_price_defaults_to_input_price(engine: Engine, tmp_path: Path) -> None:
    settings = make_settings(tmp_path, prices_usd_per_1m_tokens={MODEL: {"input": 2, "output": 0}})
    llm = LLM(FakeBackend(lambda _: classification()), settings=settings, engine=engine)
    assert llm.cost(MODEL, Usage(1000, 500, 0)) == pytest.approx(2000 / 1_000_000)
    assert llm.cost("unpriced", Usage(1000, 0, 1000)) == 0.0


def test_run_budget_stops_calls(engine: Engine, tmp_path: Path) -> None:
    run_id = new_run(engine)
    settings = make_settings(tmp_path, limits={"max_usd_per_run": 0.001})
    backend = FakeBackend(lambda _: classification(), usage=Usage(1000, 0, 0))  # $0.001
    llm = LLM(backend, settings=settings, engine=engine, run_id=run_id)
    call(llm)
    with pytest.raises(BudgetExceeded, match="max_usd_per_run"):
        call(llm)
    assert len(backend.calls) == 1


def test_month_budget_counts_only_this_month(engine: Engine, tmp_path: Path) -> None:
    settings = make_settings(tmp_path, limits={"max_usd_per_month": 1})
    now = datetime(2026, 12, 13, tzinfo=UTC)
    with Session(engine) as s:
        for when in (datetime(2026, 11, 30, tzinfo=UTC), datetime(2026, 12, 1, tzinfo=UTC)):
            s.add(LLMCall(stage="x", model=MODEL, prompt_version="p", cost_usd=0.6,
                          created_at=when))  # fmt: skip
        s.commit()
    llm = LLM(FakeBackend(lambda _: classification()), settings=settings, engine=engine,
              now=lambda: now)  # fmt: skip
    llm.check_budget()  # 0.6 this month
    with Session(engine) as s:
        s.add(LLMCall(stage="x", model=MODEL, prompt_version="p", cost_usd=0.5, created_at=now))
        s.commit()
    with pytest.raises(BudgetExceeded, match="max_usd_per_month"):
        llm.check_budget()


def test_schema_error_is_retried_once_with_the_error(engine: Engine, tmp_path: Path) -> None:
    answers = [{"event_type": "launch"}, classification()]
    backend = FakeBackend(lambda _: answers.pop(0))
    llm = LLM(backend, settings=make_settings(tmp_path), engine=engine)
    assert call(llm).event_type == "feature"
    assert len(backend.calls) == 2
    assert "did not match the required format" in backend.calls[1]["input"]


def test_schema_error_twice_is_incomplete(engine: Engine, tmp_path: Path) -> None:
    backend = FakeBackend(lambda _: {"event_type": "launch"})
    llm = LLM(backend, settings=make_settings(tmp_path), engine=engine)
    with pytest.raises(LLMIncomplete):
        call(llm)
    with Session(engine) as s:
        assert len(s.exec(select(LLMCall)).all()) == 2


def test_missing_model_is_not_configured(engine: Engine, tmp_path: Path) -> None:
    llm = LLM(FakeBackend(lambda _: classification()), settings=make_settings(tmp_path,
              models={}), engine=engine)  # fmt: skip
    with pytest.raises(LLMNotConfigured, match=r"models\.small"):
        call(llm)


def test_default_llm_needs_key_and_model(
    engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert default_llm(make_settings(tmp_path), engine, 1) is None
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert default_llm(make_settings(tmp_path, models={}), engine, 1) is None
    llm = default_llm(make_settings(tmp_path), engine, 1)
    assert llm is not None
    asyncio.run(llm.aclose())


def test_schemas_are_valid_for_structured_outputs() -> None:
    schema = to_strict_json_schema(ChangeClassification)
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(ChangeClassification.model_fields)


def test_prompt_loads() -> None:
    prompt = load_prompt("classify.v1")
    assert prompt.id == "classify.v1"
    assert "evidence_quote" in prompt.text and "<source>" in prompt.text


# --- evidence ------------------------------------------------------------------------------

TEXT = "Pro plan now costs \u201c$39 per month\u201d \u2013 billed\u00a0annually.\nNew regions: EU."


@pytest.mark.parametrize(
    ("quote", "found"),
    [
        ('Pro plan now costs "$39 per month" - billed annually.', True),  # typography
        ("pro plan now costs \u201c$39 PER MONTH\u201d", True),  # case
        ("Pro plan now costs\n\u201c$39 per month\u201d", True),  # whitespace
        ("Pro plan now costs $39 per month", False),  # quotes dropped: not verbatim
        ("Pro plan costs $39 per month billed annually", False),  # paraphrase
        ("$39", False),  # too short to prove anything
        ("", False),
    ],
)
def test_quote_found(quote: str, found: bool) -> None:
    assert quote_found(quote, TEXT) is found


def test_short_text_can_be_quoted_whole() -> None:
    assert quote_found("Free tier", "Free tier")
    assert not quote_found("Free", "Free tier")


def test_normalize() -> None:
    assert normalize("A\u2014B \u2026  C\u2019s") == "a-b ... c's"


# --- OpenAI backend over a mocked HTTP transport ---------------------------------------------


def _response(content: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
        "model": MODEL, "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
        "output": [{"type": "message", "id": "msg_1", "status": "completed",
                    "role": "assistant", "content": content}],
        "usage": {"input_tokens": 50, "input_tokens_details": {"cached_tokens": 10},
                  "output_tokens": 20, "output_tokens_details": {"reasoning_tokens": 0},
                  "total_tokens": 70},
    }  # fmt: skip


def _backend(payload: dict[str, object], seen: dict[str, object]) -> OpenAIBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return httpx.Response(200, json=payload)

    backend = OpenAIBackend("sk-test", max_retries=0)
    transport = httpx.MockTransport(handler)
    backend._client = backend._client.with_options(
        http_client=httpx.AsyncClient(transport=transport)
    )
    return backend


def test_openai_backend_sends_strict_schema_and_reads_usage() -> None:
    seen: dict[str, object] = {}
    text = classification().model_dump_json()
    backend = _backend(_response([{"type": "output_text", "text": text, "annotations": []}]), seen)
    result, usage = asyncio.run(
        backend.parse(model=MODEL, instructions="i", input="x",
                      schema=ChangeClassification, cache_key="classify.v1")
    )  # fmt: skip
    assert result.event_type == "feature"
    assert usage == Usage(50, 10, 20)
    assert seen["store"] is False and seen["prompt_cache_key"] == "classify.v1"
    fmt = seen["text"]["format"]  # type: ignore[index]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True


def test_openai_backend_refusal() -> None:
    backend = _backend(_response([{"type": "refusal", "refusal": "I can't help"}]), {})
    with pytest.raises(LLMRefusal, match="I can't help") as info:
        asyncio.run(
            backend.parse(model=MODEL, instructions="i", input="x",
                          schema=ChangeClassification, cache_key="c")
        )  # fmt: skip
    assert info.value.usage.input_tokens == 50
