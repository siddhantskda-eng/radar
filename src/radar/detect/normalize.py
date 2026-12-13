"""Turning page text into comparable blocks, with volatile tokens masked.

Pages change in ways that mean nothing: "Updated 3 hours ago", "© 2026", "Trusted by
12,345 teams", session ids in links, cookie banners. Each block keeps its original text
(for the change record and the evidence quote) and gets a comparison key in which those
tokens are replaced by placeholders. Two blocks whose keys are equal are the same block.

Prices, limits and version numbers are deliberately left alone: "$29" -> "$39" must count.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass

PLACEHOLDER = "␀"  # a symbol that never occurs in page text

_MONTHS = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_WEEKDAYS = (
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:r(?:s(?:day)?)?)?"
    r"|fri(?:day)?|sat(?:urday)?|sun(?:day)?"
)
_COUNT_NOUNS = (
    r"customers?|users?|teams?|companies|businesses|developers?|downloads?|installs?|stars?"
    r"|reviews?|ratings?|followers?|subscribers?|members?|views?|visitors?|merchants?|brands?"
)

# Order matters: longer, more specific patterns first.
VOLATILE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        # Copyright lines: "© 2026", "Copyright 2019-2026"
        r"(?:©|\(c\)|copyright)\s*(?:\d{4}\s*[-\u2013]\s*)?\d{4}",  # hyphen or en dash
        # ISO dates and timestamps: 2026-12-13, 2026-12-13T08:00:00Z
        r"\b\d{4}-\d{2}-\d{2}(?:[t ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:z|[+-]\d{2}:?\d{2})?)?\b",
        # Numeric dates: 13/12/2026, 12.13.26
        r"\b\d{1,2}[/.]\d{1,2}[/.]\d{2,4}\b",
        # Written dates: "13 Dec 2026", "December 13, 2026", "Dec 13", "Mon, 13 Dec"
        rf"\b(?:(?:{_WEEKDAYS}),?\s+)?\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTHS})\.?(?:,?\s+\d{{4}})?\b",
        rf"\b(?:(?:{_WEEKDAYS}),?\s+)?(?:{_MONTHS})\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b",
        # Times: 10:30, 10:30:15, 10:30 am, 9 pm, with an optional zone
        r"\b\d{1,2}:\d{2}(?::\d{2})?\s*(?:[ap]\.?m\.?)?(?:\s*(?:utc|gmt|[a-z]{2,4}t))?\b",
        r"\b\d{1,2}\s*[ap]\.?m\.?\b",
        # Relative times: "3 hours ago", "a minute ago", "yesterday", "just now"
        r"\b(?:\d+|an?|one|few)\s+(?:second|minute|hour|day|week|month|year)s?\s+ago\b",
        r"\b(?:just now|yesterday|today)\b",
        # Opaque ids: UUIDs, long hex or base64-ish tokens (session ids, cache busters)
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
        r"\b[0-9a-f]{16,}\b",
        r"\b[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]{20,}\b",
        # Reading time: "5 min read"
        r"\b\d+\s*min(?:ute)?s?\s+read\b",
    )
)

# Social-proof counters: "12,345 customers", "1.2M users", "10k+ teams". Small numbers
# ("up to 10 users") are plan limits and stay; pricing pages never mask counters at all.
COUNTER_PATTERN = re.compile(
    rf"\b(?:\d{{1,3}}(?:,\d{{3}})+|\d+(?:\.\d+)?\s*[kmb]|\d+\+)\+?\s+(?:{_COUNT_NOUNS})\b",
    re.IGNORECASE,
)

_COOKIE_LINE = re.compile(
    r"\bcookies?\b.*\b(?:accept|consent|preferences|settings|we use|this (?:site|website))\b"
    r"|\b(?:accept|reject|manage)\b.*\bcookies?\b",
    re.IGNORECASE,
)
_WORD = re.compile(r"[^\W_]", re.UNICODE)


@dataclass(frozen=True)
class Block:
    text: str  # original text, as shown to users and quoted as evidence
    key: str  # comparison key: volatile tokens masked, case and spacing normalized

    @property
    def meaningful_chars(self) -> int:
        return meaningful_chars(self.key)


def mask(text: str, extra: Iterable[re.Pattern[str]] = (), *, counters: bool = True) -> str:
    """The comparison form of a line: volatile tokens replaced, lowercased, spaces collapsed."""
    out = unicodedata.normalize("NFKC", text)
    patterns = (*VOLATILE_PATTERNS, *((COUNTER_PATTERN,) if counters else ()), *extra)
    for pattern in patterns:
        out = pattern.sub(PLACEHOLDER, out)
    return re.sub(r"\s+", " ", out).strip().lower()


def meaningful_chars(key: str) -> int:
    """Letters and digits in a masked key; placeholders and punctuation do not count."""
    return len(_WORD.findall(key.replace(PLACEHOLDER, "")))


def to_blocks(
    text: str, extra: Iterable[re.Pattern[str]] = (), *, counters: bool = True
) -> list[Block]:
    """Blocks (one per paragraph, heading or table row) with their comparison keys.

    Blocks with nothing meaningful once masked ("Updated 3 hours ago", "© 2026 Acme")
    and cookie-banner lines are dropped. Pass counters=False for pricing pages.
    """
    patterns = tuple(extra)
    blocks: list[Block] = []
    for raw in unicodedata.normalize("NFKC", text).splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or _COOKIE_LINE.search(line):
            continue
        key = mask(line, patterns, counters=counters)
        if meaningful_chars(key) == 0 or _only_volatile(key):
            continue
        blocks.append(Block(text=line, key=key))
    return blocks


def compile_patterns(patterns: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(p, re.IGNORECASE) for p in patterns)


_FILLER = re.compile(
    r"\b(?:updated|last updated|published|posted|modified|as of|on|at|by|all rights reserved"
    r"|inc|ltd|llc|gmbh)\b",
    re.IGNORECASE,
)


def _only_volatile(key: str) -> bool:
    """True when a line is just a volatile token wrapped in filler words, such as
    "Last updated: ␀" or "␀ Acme Inc. All rights reserved." with the company name."""
    if PLACEHOLDER not in key:
        return False
    rest = _FILLER.sub(" ", key.replace(PLACEHOLDER, " "))
    words = [w for w in rest.split() if meaningful_chars(w)]
    return meaningful_chars(rest) <= 12 and len(words) <= 2
