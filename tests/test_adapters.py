from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from radar.enums import FetchMethod, SourceKind, SourceLabel
from radar.sources.feed import parse_feed
from radar.sources.inspect import SourceRejected, feed_links, inspect_url
from radar.sources.text import extract_main_text, html_fragment_to_text
from radar.sources.web.fetcher import FetchError
from tests.fakeweb import FakeWeb, article, rss

ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Changelog</title>
<entry><id>tag:acme.io,2026:42</id><title>Stripe Connect</title>
<link href="https://acme.io/changelog/42"/><updated>2026-12-11T09:30:00+05:30</updated>
<content type="html">&lt;p&gt;You can now connect &lt;b&gt;Stripe&lt;/b&gt;
accounts.&lt;/p&gt;</content></entry>
</feed>"""

GOOGLE_NEWS = """<?xml version="1.0"?><rss version="2.0"><channel><title>News</title>
<item><title>Acme raises $20M - TechCrunch</title>
<link>https://news.google.com/rss/articles/CBMi</link>
<guid isPermaLink="false">CBMi</guid><pubDate>Fri, 11 Dec 2026 08:00:00 GMT</pubDate>
<description>&lt;a href="x"&gt;Acme raises $20M&lt;/a&gt;</description>
<source url="https://techcrunch.com">TechCrunch</source></item></channel></rss>"""


def test_parse_rss() -> None:
    entries = parse_feed(
        rss([("g1", "https://acme.io/b/1", "One", "Fri, 11 Dec 2026 10:00:00 GMT")]).encode()
    )
    assert [(e.guid, e.url, e.title) for e in entries] == [("g1", "https://acme.io/b/1", "One")]
    assert entries[0].published_at == datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    assert entries[0].text == "Short."


def test_parse_atom_converts_time_to_utc_and_html_to_text() -> None:
    [entry] = parse_feed(ATOM.encode())
    assert entry.guid == "tag:acme.io,2026:42"
    assert entry.published_at == datetime(2026, 12, 11, 4, 0, tzinfo=UTC)
    assert entry.text == "You can now connect Stripe accounts."


def test_parse_google_news_publisher() -> None:
    [entry] = parse_feed(GOOGLE_NEWS.encode())
    assert entry.publisher == "TechCrunch"
    assert entry.guid == "CBMi"


def test_guid_falls_back_to_link_then_hash() -> None:
    doc = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>'
        "<item><title>A</title><link>https://acme.io/a</link></item>"
        "<item><title>B</title></item><item><title>B</title></item></channel></rss>"
    )
    entries = parse_feed(doc.encode())
    assert entries[0].guid == "https://acme.io/a"
    assert entries[1].guid.startswith("sha256:")
    assert len(entries) == 2  # duplicate dropped


def test_html_is_not_a_feed() -> None:
    with pytest.raises(FetchError):
        parse_feed(b"<html><body>Hello</body></html>")


def test_main_text_drops_navigation_and_footer() -> None:
    text = extract_main_text(article("Pricing update"))
    assert "paragraph 0 explains the change" in text
    assert "Cookie settings" not in text


def test_fragment_to_text() -> None:
    assert html_fragment_to_text("<p>a&amp;b</p><script>x()</script><p>c</p>") == "a&b\nc"


def test_feed_links() -> None:
    html = (
        '<link rel="alternate" type="application/rss+xml" href="/blog/rss.xml">'
        '<link rel="stylesheet" href="/s.css">'
    )
    assert feed_links(html, "https://acme.io/blog") == ["https://acme.io/blog/rss.xml"]


def inspect(web: FakeWeb, url: str, label: SourceLabel):  # type: ignore[no-untyped-def]
    async def go():  # type: ignore[no-untyped-def]
        async with web.fetcher() as f:
            return await inspect_url(f, url, label)

    return asyncio.run(go())


def test_inspect_feed_url() -> None:
    web = FakeWeb()
    web.xml("https://acme.io/feed", rss([]))
    result = inspect(web, "https://acme.io/feed", SourceLabel.BLOG)
    assert (result.kind, result.method) == (SourceKind.FEED, FetchMethod.RSS)


def test_inspect_blog_page_prefers_its_feed() -> None:
    web = FakeWeb()
    page = article("Blog").replace(
        "<head>", '<head><link rel="alternate" type="application/rss+xml" href="/rss">'
    )
    web.html("https://acme.io/blog", page)
    web.xml("https://acme.io/rss", rss([]))
    result = inspect(web, "https://acme.io/blog", SourceLabel.BLOG)
    assert result.url == "https://acme.io/rss"
    assert result.kind is SourceKind.FEED
    assert "RSS feed" in result.note


def test_inspect_pricing_page() -> None:
    web = FakeWeb()
    web.html("https://acme.io/pricing", article("Plans"))
    result = inspect(web, "https://acme.io/pricing", SourceLabel.PRICING)
    assert (result.kind, result.method) == (SourceKind.PRICING, FetchMethod.PAGE)


@pytest.mark.parametrize(
    ("setup", "label", "message"),
    [
        ("js", SourceLabel.HOMEPAGE, "JavaScript"),
        ("robots", SourceLabel.HOMEPAGE, "robots.txt"),
        ("missing", SourceLabel.HOMEPAGE, "not found"),
        ("ok", SourceLabel.JOB_BOARD, "Greenhouse and Lever"),
        ("ok", SourceLabel.NEWSLETTER, "later version"),
        ("ok", SourceLabel.NEWS_SEARCH, "RSS feed"),
    ],
)
def test_inspect_rejections(setup: str, label: SourceLabel, message: str) -> None:
    web = FakeWeb()
    url = "https://acme.io/page"
    if setup == "js":
        web.html(url, "<html><body><div id='root'></div><script>app()</script></body></html>")
    elif setup == "robots":
        web.default_robots = "User-agent: *\nDisallow: /\n"
        web.html(url, article("x"))
    elif setup == "ok":
        web.html(url, article("x"))
    with pytest.raises(SourceRejected, match=message):
        inspect(web, url, label)


SITE_FEED = '<link rel="alternate" type="application/rss+xml" href="https://acme.io/feed/">'


def test_changelog_page_ignores_site_wide_feed() -> None:
    web = FakeWeb()
    web.html(
        "https://acme.io/changelog/", article("Changelog").replace("<head>", "<head>" + SITE_FEED)
    )
    web.xml("https://acme.io/feed/", rss([]))
    result = inspect(web, "https://acme.io/changelog/", SourceLabel.CHANGELOG)
    assert (result.url, result.kind) == ("https://acme.io/changelog/", SourceKind.PAGE)


def test_changelog_page_finds_its_section_feed() -> None:
    web = FakeWeb()
    web.html(
        "https://acme.io/changelog/", article("Changelog").replace("<head>", "<head>" + SITE_FEED)
    )
    web.xml("https://acme.io/feed/", rss([]))
    web.xml("https://acme.io/changelog/feed/", rss([]))
    result = inspect(web, "https://acme.io/changelog/", SourceLabel.CHANGELOG)
    assert (result.url, result.kind) == ("https://acme.io/changelog/feed/", SourceKind.FEED)


def test_blog_page_may_use_site_feed() -> None:
    web = FakeWeb()
    web.html("https://acme.io/blog/", article("Blog").replace("<head>", "<head>" + SITE_FEED))
    web.xml("https://acme.io/feed/", rss([]))
    result = inspect(web, "https://acme.io/blog/", SourceLabel.BLOG)
    assert result.url == "https://acme.io/feed/"
