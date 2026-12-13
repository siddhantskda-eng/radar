"""Pricing pages: normalized table comparison in code, extraction in detect (once per
snapshot), wording-only edits, empty-table fallback, and the budget stop."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlmodel import Session, select

from radar.db.models import LLMCall, Snapshot, StageItem
from radar.detect.pricing import compare, normalize
from radar.enums import RunStatus, SourceKind, SourceLabel
from radar.llm.client import BudgetExceeded
from radar.llm.schemas import PricePlan, PricingTable
from radar.pipeline.registry import stage_named
from radar.settings import Settings
from tests import fakellm
from tests.fakellm import FakeBackend, classification
from tests.fakeweb import FakeWeb
from tests.test_detect_stage import INTRO, LAUNCH, PAGE, add_source, changes, page, run

PRICING = "https://acme.io/pricing"


def plan(name: str, price: str | None, period: str | None = "per month",
         limits: list[str] | None = None, currency: str | None = None) -> PricePlan:  # fmt: skip
    return PricePlan(name=name, price=price, currency=currency, period=period,
                     key_limits=limits or [])  # fmt: skip


def table(*plans: PricePlan) -> PricingTable:
    return PricingTable(plans=list(plans))


# --- comparison ----------------------------------------------------------------------------


def test_same_prices_in_other_words_are_equal() -> None:
    before = table(plan("Pro", "$29", "/mo", ["Up to 10 users"]), plan("Enterprise", "Contact us"))
    after = table(plan("PRO ", "USD 29.00", "per month", ["Up to  10 users"]),
                  plan("Enterprise", "Talk to sales", None))  # fmt: skip
    assert not compare(normalize(before), normalize(after)).changed


def test_price_plan_and_limit_changes() -> None:
    before = table(plan("Free", "Free", None), plan("Pro", "$29", limits=["Up to 10 users"]),
                   plan("Team", "€99", "per year"))  # fmt: skip
    after = table(plan("Pro", "$39", limits=["Up to 10 users"]),
                  plan("Team", "€99", "per year", ["SSO"]),
                  plan("Scale", "$1,299.50", "/mo per user"))  # fmt: skip
    diff = compare(normalize(before), normalize(after))
    assert diff.added == [
        "Pro: USD 39.00 per month; Up to 10 users",
        "Team: EUR 99.00 per year; SSO",
        "Scale: USD 1,299.50 per user per month",
    ]
    assert diff.removed == [
        "Pro: USD 29.00 per month; Up to 10 users",
        "Team: EUR 99.00 per year",
        "Free: free",
    ]


def test_currency_and_period_count() -> None:
    a = normalize(table(plan("Pro", "$29", "per month")))
    assert compare(a, normalize(table(plan("Pro", "29 EUR", "per month")))).changed
    assert compare(a, normalize(table(plan("Pro", "$29", "billed annually")))).changed


# --- in detect -----------------------------------------------------------------------------


PLAN_LINE = re.compile(r"(\w+): (\$[\d.]+) per month\. (Up to \d+ users)")


def extract(text: str) -> PricingTable:
    """What a model would return: the plans in the text, copied as written."""
    return table(*(plan(n, p, "per month", [lim]) for n, p, lim in PLAN_LINE.findall(text)))


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data", models={"small": "small-model"})  # type: ignore[arg-type]


def backend() -> FakeBackend:
    fake = FakeBackend(lambda _: classification())
    fake.answers[PricingTable] = lambda text: extract(text)
    return fake


STARTER = "Starter: $9 per month. Up to 3 users. Email support for small teams getting going."
PRO = "Pro: $29 per month. Up to 10 users. Priority support and advanced reporting tools."
PRO_UP = "Pro: $39 per month. Up to 10 users. Priority support and advanced reporting tools."
PRO_WORDS = (
    "Pro: $29 per month. Up to 10 users. Priority support, advanced reporting tools and a "
    "named success manager for growing teams who need more help."
)


def detect_only(engine: Engine, settings: Settings, web: FakeWeb, fake: FakeBackend) -> object:
    return run(engine, settings, web, stages=[stage_named("fetch"), stage_named("detect")],
               llm_factory=fakellm.factory(fake))  # fmt: skip


def test_price_change_found_from_tables(engine: Engine, settings: Settings) -> None:
    add_source(engine, PRICING, SourceKind.PRICING, SourceLabel.PRICING)
    web, fake = FakeWeb(), backend()
    web.html(PRICING, page(INTRO, STARTER, PRO))
    detect_only(engine, settings, web, fake)  # baseline snapshot: nothing to compare
    assert changes(engine) == [] and fake.other_calls == []

    web.html(PRICING, page(INTRO, STARTER, PRO_WORDS))  # reworded, same prices
    detect_only(engine, settings, web, fake)
    assert changes(engine) == []
    assert len(fake.other_calls) == 2  # both snapshots extracted once

    web.html(PRICING, page(INTRO, STARTER, PRO_UP))
    detect_only(engine, settings, web, fake)
    [change] = changes(engine)
    assert change.added_text == "Pro: USD 39.00 per month; Up to 10 users"
    assert change.removed_text == "Pro: USD 29.00 per month; Up to 10 users"
    assert len(fake.other_calls) == 3  # only the new snapshot; the stored table is reused
    with Session(engine) as s:
        assert all(snap.pricing_json for snap in s.exec(select(Snapshot)).all())
        calls = s.exec(select(LLMCall)).all()
    assert {c.prompt_version for c in calls} == {"pricing.v1"}
    assert {c.stage for c in calls} == {"detect"}


def test_without_a_table_the_text_diff_is_used(engine: Engine, settings: Settings) -> None:
    add_source(engine, PRICING, SourceKind.PRICING, SourceLabel.PRICING)
    web, fake = FakeWeb(), backend()
    fake.answers[PricingTable] = lambda _: table()  # the model found no plans
    web.html(PRICING, page(INTRO, STARTER, PRO))
    detect_only(engine, settings, web, fake)
    web.html(PRICING, page(INTRO, STARTER, PRO_UP))
    detect_only(engine, settings, web, fake)
    [change] = changes(engine)
    assert "Pro: $39 per month" in change.added_text  # the page's own words


def test_budget_stop_defers_pricing_but_not_other_pages(engine: Engine, settings: Settings) -> None:
    add_source(engine, PRICING, SourceKind.PRICING, SourceLabel.PRICING)
    add_source(engine, PAGE, SourceKind.PAGE, SourceLabel.HOMEPAGE)
    web, fake = FakeWeb(), backend()
    web.html(PRICING, page(INTRO, STARTER, PRO))
    web.html(PAGE, page(INTRO))
    detect_only(engine, settings, web, fake)

    fake.answers[PricingTable] = lambda _: BudgetExceeded("monthly budget reached")
    web.html(PRICING, page(INTRO, STARTER, PRO_UP))
    web.html(PAGE, page(INTRO, LAUNCH))
    r = detect_only(engine, settings, web, fake)
    assert r.status is RunStatus.STOPPED_BUDGET  # type: ignore[attr-defined]
    [page_change] = changes(engine)  # the page diff still happened
    assert "Stripe Connect" in page_change.added_text
    with Session(engine) as s:
        keys = [i.item_key for i in s.exec(select(StageItem)).all() if i.stage == "detect"]
    assert len(keys) == 1  # the pricing snapshot is not recorded: it waits for budget

    fake.answers[PricingTable] = lambda text: extract(text)
    r = run(engine, settings, web, stages=[stage_named("detect")],
            llm_factory=fakellm.factory(fake))  # fmt: skip
    assert r.status is RunStatus.DONE
    assert len(changes(engine)) == 2
    assert changes(engine)[1].added_text == "Pro: USD 39.00 per month; Up to 10 users"


def test_no_model_uses_the_text_diff(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    add_source(engine, PRICING, SourceKind.PRICING, SourceLabel.PRICING)
    web = FakeWeb()
    web.html(PRICING, page(INTRO, STARTER, PRO))
    run(engine, settings, web, stages=[stage_named("fetch"), stage_named("detect")])
    web.html(PRICING, page(INTRO, STARTER, PRO_UP))
    run(engine, settings, web, stages=[stage_named("fetch"), stage_named("detect")])
    [change] = changes(engine)
    assert "$39" in change.added_text and "$29" in change.removed_text
