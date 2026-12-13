"""Compare two extracted pricing tables in code (ARCHITECTURE.md, "Source adapters").

The model only copies plans, prices and limits as written. Here they are normalized:
currency to an ISO code, the price to an amount in minor units (cents), the billing
period to month, year or one-time, plan names and limits casefolded with whitespace
collapsed. Two tables differ only if a plan was added or removed, or a plan's amount,
currency, period or limits changed, so rewording the page never creates a price change.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from radar.llm.schemas import PricePlan, PricingTable

CURRENCY_SYMBOLS = {
    "US$": "USD", "$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY", "A$": "AUD",
    "C$": "CAD", "S$": "SGD", "R$": "BRL", "CHF": "CHF", "kr": "SEK", "zł": "PLN",
}  # fmt: skip
CUSTOM_WORDS = ("contact", "custom", "quote", "talk to", "get in touch", "call us")
_ISO = re.compile(r"\b([A-Z]{3})\b")
_NUMBER = re.compile(r"\d[\d.,\s]*")


@dataclass(frozen=True)
class Plan:
    key: str  # casefolded name
    name: str  # as written
    amount_minor: int | None  # None: no price or custom ("Contact sales")
    custom: bool
    currency: str | None
    period: str | None  # month, year, one-time, or None
    per_user: bool
    limits: tuple[str, ...]  # normalized, sorted
    limits_display: tuple[str, ...]

    def describe(self) -> str:
        """One line, the text a change and its evidence quote are made of."""
        if self.custom:
            price = "custom pricing"
        elif self.amount_minor is None:
            price = "no price shown"
        elif self.amount_minor == 0:
            price = "free"
        else:
            whole, cents = divmod(self.amount_minor, 100)
            price = f"{self.currency or ''} {whole:,}.{cents:02d}".strip()
            if self.per_user:
                price += " per user"
            if self.period == "one-time":
                price += " one-time"
            elif self.period:
                price += f" per {self.period}"
        line = f"{self.name}: {price}"
        if self.limits_display:
            line += "; " + "; ".join(self.limits_display)
        return line


def _squash(text: str) -> str:
    return " ".join(text.split())


def currency_code(price: str | None, stated: str | None) -> str | None:
    for raw in (stated, price):
        if not raw:
            continue
        iso = _ISO.search(raw.upper())
        if iso and iso.group(1) not in ("PER",):
            return iso.group(1)
        for symbol in sorted(CURRENCY_SYMBOLS, key=len, reverse=True):
            if symbol in raw:
                return CURRENCY_SYMBOLS[symbol]
    return None


def amount_minor(price: str | None) -> tuple[int | None, bool]:
    """(amount in minor units, custom). "Free" is 0; "Contact sales" is custom."""
    if price is None:
        return None, False
    lowered = price.lower().strip()
    if any(word in lowered for word in CUSTOM_WORDS):
        return None, True
    match = _NUMBER.search(price)
    if match is None:
        return (0, False) if "free" in lowered else (None, False)
    digits = match.group(0).replace(" ", "").rstrip(".,")
    # "1,299.00" and "1.299,00": the last separator followed by exactly 2 digits is decimal.
    decimal = re.search(r"[.,](\d{2})$", digits)
    if decimal:
        whole = re.sub(r"[.,]", "", digits[: decimal.start()])
        cents = int(decimal.group(1))
    else:
        whole, cents = re.sub(r"[.,]", "", digits), 0
    if not whole:
        whole = "0"
    return int(whole) * 100 + cents, False


def billing_period(*texts: str | None) -> tuple[str | None, bool]:
    """(month, year, one-time or None; per user)."""
    joined = " ".join(t.lower() for t in texts if t)
    per_user = bool(re.search(r"\b(per|/|a)\s*(user|seat|member|editor|agent)\b", joined))
    if re.search(r"\b(one[- ]time|lifetime|once)\b", joined):
        return "one-time", per_user
    if re.search(r"(/\s*(mo|month)\b|\bper\s+month\b|\bmonthly\b|\ba month\b|\bmo\b)", joined):
        return "month", per_user
    if re.search(r"(/\s*(yr|year)\b|\bper\s+year\b|\bannual(ly)?\b|\byearly\b|\ba year\b)", joined):
        return "year", per_user
    return None, per_user


def normalize(table: PricingTable) -> dict[str, Plan]:
    plans: dict[str, Plan] = {}
    for raw in table.plans:
        plan = _plan(raw)
        if plan.key and plan.key not in plans:
            plans[plan.key] = plan
    return plans


def _plan(raw: PricePlan) -> Plan:
    name = _squash(raw.name)
    amount, custom = amount_minor(raw.price)
    period, per_user = billing_period(raw.period, raw.price)
    shown = tuple(dict.fromkeys(_squash(x) for x in raw.key_limits if x.strip()))
    return Plan(
        key=name.casefold(),
        name=name,
        amount_minor=amount,
        custom=custom,
        currency=currency_code(raw.price, raw.currency) if amount else None,
        period=period if amount else None,
        per_user=per_user if amount else False,
        limits=tuple(sorted(x.casefold() for x in shown)),
        limits_display=shown,
    )


def _comparable(plan: Plan) -> tuple[object, ...]:
    return (plan.amount_minor, plan.custom, plan.currency, plan.period, plan.per_user,
            plan.limits)  # fmt: skip


@dataclass(frozen=True)
class PricingDiff:
    added: list[str]  # lines for new plans and the new state of changed plans
    removed: list[str]  # lines for removed plans and the old state of changed plans

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed)


def compare(before: dict[str, Plan], after: dict[str, Plan]) -> PricingDiff:
    added: list[str] = []
    removed: list[str] = []
    for key, plan in after.items():
        old = before.get(key)
        if old is None:
            added.append(plan.describe())
        elif _comparable(old) != _comparable(plan):
            added.append(plan.describe())
            removed.append(old.describe())
    removed += [plan.describe() for key, plan in before.items() if key not in after]
    return PricingDiff(added, removed)


def to_json(table: PricingTable) -> str:
    return table.model_dump_json()


def from_json(raw: str) -> PricingTable:
    return PricingTable.model_validate(json.loads(raw))
