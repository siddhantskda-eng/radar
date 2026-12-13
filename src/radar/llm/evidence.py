"""The evidence check: a quote must appear in the fetched text, or the record is dropped.

"Verbatim" here means the same characters after normalizing what models commonly change
without meaning to: Unicode form, curly versus straight quotes, dash variants, ellipsis,
non-breaking spaces, runs of whitespace and letter case. Nothing else is forgiven.
"""

from __future__ import annotations

import re
import unicodedata

MIN_QUOTE_CHARS = 20
MAX_QUOTE_CHARS = 300

# Code points models swap without meaning to, mapped to plain ASCII.
_QUOTES_SINGLE = (0x2018, 0x2019, 0x201A, 0x2032)
_QUOTES_DOUBLE = (0x201C, 0x201D, 0x201E, 0x2033)
_DASHES = (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2212)
_SPACES = (0x00A0, 0x202F, 0x2009)
_TYPOGRAPHY = {
    **dict.fromkeys(_QUOTES_SINGLE, "'"),
    **dict.fromkeys(_QUOTES_DOUBLE, '"'),
    **dict.fromkeys(_DASHES, "-"),
    **dict.fromkeys(_SPACES, " "),
    0x2026: "...",
}


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHY)
    return re.sub(r"\s+", " ", text).strip().casefold()


def quote_found(quote: str, text: str) -> bool:
    """True if `quote` is a real excerpt of `text`: present, and long enough to mean
    something (at least MIN_QUOTE_CHARS, or the whole text when that is shorter)."""
    q, t = normalize(quote), normalize(text)
    if not q or not t or len(q) > MAX_QUOTE_CHARS * 2:
        return False
    if len(q) < min(MIN_QUOTE_CHARS, len(t)):
        return False
    return q in t
