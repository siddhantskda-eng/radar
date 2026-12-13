"""Turning HTML into plain text, and hashing it."""

from __future__ import annotations

import hashlib
import re
import unicodedata
import warnings
from html.parser import HTMLParser

with warnings.catch_warnings():
    # trafilatura imports urllib3's optional SOCKS support, which warns on every start.
    warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
    import trafilatura

_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "table",
    "section", "article", "header", "footer", "blockquote", "pre",
}  # fmt: skip
_SKIP_TAGS = {"script", "style", "noscript", "template"}


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            # In HTML, line breaks inside text are just spaces; block tags make the lines.
            self.parts.append(re.sub(r"\s+", " ", data))


def html_fragment_to_text(html: str) -> str:
    """Plain text from a small HTML fragment, such as a feed item's summary."""
    if "<" not in html:
        return clean_text(html)
    collector = _TextCollector()
    collector.feed(html)
    collector.close()
    return clean_text("".join(collector.parts))


def extract_main_text(html: str, *, url: str | None = None) -> str:
    """The main content of a full page: navigation, footers and boilerplate removed.

    Tables are kept, because pricing pages often put plans and prices in tables.
    """
    extracted = trafilatura.extract(
        html,
        url=url,
        include_comments=False,
        include_tables=True,
        include_links=False,
        include_images=False,
        favor_recall=True,
        # deduplicate=True keeps a process-wide cache and returns nothing for text it has
        # seen before, which would make every unchanged page look empty on its next fetch.
        deduplicate=False,
    )
    return clean_text(extracted or "")


def clean_text(text: str) -> str:
    """NFKC, whitespace collapsed inside lines, blank lines dropped, ends trimmed."""
    text = unicodedata.normalize("NFKC", text)
    lines = (re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
