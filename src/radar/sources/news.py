"""Google News RSS search for a competitor (always added by discovery, in code).

The query is the quoted company name over the last few days. Results are kept only when
the title or snippet mentions the name (as a whole word) or the domain, which drops most
same-name confusions. Item links are Google News redirect URLs: Radar stores them with the
publisher and takes evidence from the title and snippet, never fetching the article.
"""

from __future__ import annotations

import re
from urllib.parse import quote_plus, urlsplit

from radar.settings import NewsConfig
from radar.sources.base import FeedEntry

NEWS_HOST = "news.google.com"


def search_url(name: str, config: NewsConfig) -> str:
    query = quote_plus(f'"{name.strip()}" when:{config.days}d')
    language = config.language
    country = config.country
    lang = language.split("-")[0]
    return (
        f"https://{NEWS_HOST}/rss/search?q={query}&hl={language}&gl={country}&ceid={country}:{lang}"
    )


def is_news_url(url: str) -> bool:
    return (urlsplit(url).hostname or "").lower() == NEWS_HOST


def mentions(entry: FeedEntry, name: str, domain: str) -> bool:
    """Whether a news item is about the competitor: its name as a whole word, or its
    domain, in the title or snippet."""
    text = f"{entry.title}\n{entry.text}"
    if domain and domain.lower() in text.lower():
        return True
    pattern = r"(?<![\w])" + re.escape(name.strip()) + r"(?![\w])"
    return bool(name.strip()) and re.search(pattern, text, re.IGNORECASE) is not None
