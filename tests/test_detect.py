"""Normalization and the cosmetic filter: what counts as a change and what does not."""

from __future__ import annotations

import pytest

from radar.detect.diff import Outcome, detect
from radar.detect.normalize import PLACEHOLDER, compile_patterns, mask, to_blocks

P = PLACEHOLDER
PARA = (
    "Acme Payments lets online stores accept cards, wallets and bank transfers "
    "with one integration and a single dashboard for refunds."
)


def outcome(before: str, after: str, *, min_chars: int = 40, counters: bool = True) -> Outcome:
    return detect(
        to_blocks(before, counters=counters),
        to_blocks(after, counters=counters),
        min_chars=min_chars,
    ).outcome


# --- masking -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Updated 2026-12-13T08:00:00Z", f"updated {P}"),
        ("Posted 13 Dec 2026 by Sam", f"posted {P} by sam"),
        ("December 13, 2026", P),
        ("Mon, 14 Dec", P),
        ("12/13/2026", P),
        ("Webinar at 10:30 am UTC", f"webinar at {P}"),
        ("3 hours ago", P),
        ("© 2019 \u2013 2026 Acme", f"{P} acme"),  # en dash
        ("Trusted by 12,345 teams", f"trusted by {P}"),
        ("Join 10k+ developers", f"join {P}"),
        ("5 min read", P),
        ("session 3f2a9c8e7d6b5a4f3e2d1c0b", f"session {P}"),
    ],
)
def test_volatile_tokens_are_masked(text: str, expected: str) -> None:
    assert mask(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Pro plan $29 per month",
        "Up to 10 users",
        "Version 2.4.1 adds SSO",
        "Supports 50 integrations",
        "Marketing analytics for teams",  # "mar" is not March
    ],
)
def test_prices_limits_and_words_are_kept(text: str) -> None:
    assert P not in mask(text)


def test_pricing_pages_keep_counters() -> None:
    assert P in mask("Up to 1,000 users")
    assert P not in mask("Up to 1,000 users", counters=False)


def test_blocks_drop_volatile_only_and_cookie_lines() -> None:
    text = "\n".join(
        [
            "Last updated: 13 Dec 2026",
            "© 2026 Acme Inc. All rights reserved.",
            "We use cookies to improve your experience. Accept all",
            "Real content stays.",
            "",
        ]
    )
    assert [b.text for b in to_blocks(text)] == ["Real content stays."]


def test_user_ignore_patterns() -> None:
    extra = compile_patterns([r"\bnow hiring\b"])
    assert to_blocks("Now hiring", extra) == []


# --- the cosmetic filter --------------------------------------------------------------------


def test_identical_and_whitespace_only() -> None:
    assert outcome(PARA, PARA) is Outcome.IDENTICAL
    assert outcome(PARA, "  " + PARA.replace(" ", "   ") + "\n\n") is Outcome.IDENTICAL


def test_date_or_counter_update_is_identical() -> None:
    before = f"{PARA}\nUpdated 12 Dec 2026\nTrusted by 12,345 teams"
    after = f"{PARA}\nUpdated 13 Dec 2026\nTrusted by 12,401 teams"
    assert outcome(before, after) is Outcome.IDENTICAL


def test_reordered_blocks() -> None:
    a, b = PARA, "Second paragraph about integrations with Shopify and WooCommerce stores."
    assert outcome(f"{a}\n{b}", f"{b}\n{a}") is Outcome.REORDERED


def test_typo_fix_is_cosmetic() -> None:
    assert outcome(PARA, PARA.replace("refunds", "refundss")) is Outcome.COSMETIC
    assert outcome(PARA.replace("accept", "acept"), PARA) is Outcome.COSMETIC


def test_price_change_counts_even_when_tiny() -> None:
    before = f"{PARA}\nPro plan: $29 per month, up to 10 users"
    after = f"{PARA}\nPro plan: $39 per month, up to 10 users"
    detection = detect(to_blocks(before), to_blocks(after), min_chars=40)
    assert detection.outcome is Outcome.CHANGED
    assert detection.diff.added_text == "Pro plan: $39 per month, up to 10 users"
    assert detection.diff.removed_text == "Pro plan: $29 per month, up to 10 users"


def test_new_paragraph_is_a_change() -> None:
    added = "New: Stripe Connect integration lets marketplaces split payouts between sellers."
    detection = detect(to_blocks(PARA), to_blocks(f"{PARA}\n{added}"), min_chars=40)
    assert detection.outcome is Outcome.CHANGED
    assert detection.diff.added_text == added
    assert detection.diff.removed_text == ""
    assert detection.diff.size >= 40


def test_removed_paragraph_is_a_change() -> None:
    gone = "Enterprise plan includes a dedicated success manager and 99.99% uptime SLA."
    detection = detect(to_blocks(f"{PARA}\n{gone}"), to_blocks(PARA), min_chars=40)
    assert detection.outcome is Outcome.CHANGED
    assert detection.diff.removed_text == gone
    assert detection.diff.added_text == ""


def test_short_new_line_below_min_chars_is_cosmetic() -> None:
    assert outcome(PARA, f"{PARA}\nLearn more") is Outcome.COSMETIC


def test_min_chars_is_configurable() -> None:
    assert outcome(PARA, f"{PARA}\nLearn more", min_chars=5) is Outcome.CHANGED


def test_moved_and_edited_block() -> None:
    a = PARA
    b = "Second paragraph about integrations with Shopify and WooCommerce stores."
    c = "Third paragraph: we now support Klarna and Afterpay in twelve new countries."
    detection = detect(to_blocks(f"{a}\n{b}"), to_blocks(f"{b}\n{a}\n{c}"), min_chars=40)
    assert detection.outcome is Outcome.CHANGED
    assert detection.diff.added_text == c  # the move of a is not reported


# --- short but important (found by the evals) ------------------------------------------------


def test_removed_short_plan_line_with_a_number_is_a_change() -> None:
    before = f"{PARA}\nFree: $0 forever. 1 user."
    assert outcome(before, PARA) is Outcome.CHANGED


def test_removed_short_sentence_is_a_change() -> None:
    before = f"{PARA}\nBuilt-in time tracking for every project."
    assert outcome(before, PARA) is Outcome.CHANGED


def test_edit_adding_a_name_is_a_change() -> None:
    before = "Partners: Atlas Consulting, Meridian Group."
    after = "Partners: Atlas Consulting, Meridian Group, Quayside Digital."
    assert outcome(before, after) is Outcome.CHANGED
    before = "Store data in the United States or the European Union."
    after = "Store data in the United States, the European Union or Australia."
    assert outcome(before, after) is Outcome.CHANGED


def test_sentence_start_and_known_words_are_not_names() -> None:
    before = "Open a report. choose Export to download it."
    after = "Open a report. Then choose Export to download it."
    assert outcome(before, after) is Outcome.COSMETIC  # "Then" starts a sentence
    assert outcome("Sign in with Google here.", "Sign in with google here now.") is Outcome.COSMETIC
