"""Working out how to watch a URL the user adds by hand: feed, page or job board, allowed
or not. A job board is a Greenhouse or Lever board URL, or a careers page that links to
one."""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from radar.enums import FetchMethod, SourceKind, SourceLabel
from radar.sources.ats import board_from_url
from radar.sources.feed import FEED_ACCEPT, parse_feed
from radar.sources.page import NEEDS_JS, PAGE_ACCEPT
from radar.sources.text import extract_main_text
from radar.sources.web.fetcher import Fetcher, FetchError, FetchErrorKind

FEED_TYPES = {"application/rss+xml", "application/atom+xml"}
PREFER_FEED_LABELS = {SourceLabel.BLOG, SourceLabel.CHANGELOG, SourceLabel.NEWSROOM}
NOT_YET_LABELS = {
    SourceLabel.NEWSLETTER: "Newsletter inboxes arrive in a later version",
}
NO_BOARD = (
    "Radar reads Greenhouse and Lever job boards. Give the board's URL (for example "
    "https://job-boards.greenhouse.io/acme or https://jobs.lever.co/acme), or a careers page "
    "that links to it"
)


class SourceRejected(ValueError):
    """The URL cannot be watched; the message says why, for the user."""


@dataclass(frozen=True)
class Inspection:
    url: str  # what to store: the URL given, its redirect target, or its advertised feed
    kind: SourceKind
    method: FetchMethod
    note: str = ""


class _FeedLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if (
            "alternate" in a.get("rel", "").lower().split()
            and a.get("type", "").lower() in FEED_TYPES
            and a.get("href")
        ):
            self.hrefs.append(a["href"])


def feed_links(html: str, base_url: str) -> list[str]:
    """`<link rel="alternate">` RSS and Atom URLs advertised by a page."""
    parser = _FeedLinks()
    parser.feed(html)
    return [urljoin(base_url, h) for h in parser.hrefs]


def section_feed_candidates(html: str, page_url: str, label: SourceLabel) -> list[str]:
    """Feeds that carry this page's own posts, best first.

    A page often advertises the site-wide blog feed, even on /changelog. Using that feed
    would watch the wrong posts, so only feeds under the page's own path qualify, plus
    WordPress-style `<page>/feed/`. For a blog page, a same-host site feed is also fine,
    because the blog is usually what the site feed carries.
    """
    page = urlsplit(page_url)
    section = page.path.rstrip("/") + "/"
    advertised = [u for u in feed_links(html, page_url) if urlsplit(u).hostname == page.hostname]
    in_section = [u for u in advertised if urlsplit(u).path.startswith(section)]
    conventional = [urljoin(f"{page.scheme}://{page.netloc}{section}", p) for p in ("feed/", "rss")]
    candidates = in_section + [u for u in conventional if u not in in_section]
    if label is SourceLabel.BLOG or section == "/":
        candidates += [u for u in advertised if u not in candidates]
    return candidates


async def inspect_url(fetcher: Fetcher, url: str, label: SourceLabel) -> Inspection:
    if label in NOT_YET_LABELS:
        raise SourceRejected(NOT_YET_LABELS[label])
    if label is SourceLabel.JOB_BOARD or board_from_url(url) is not None:
        return await _job_board(fetcher, url)
    try:
        response = await fetcher.get(url, accept=f"{PAGE_ACCEPT}, {FEED_ACCEPT}")
    except FetchError as exc:
        raise SourceRejected(_explain(exc)) from exc

    # A feed?
    try:
        parse_feed(response.body)
    except FetchError:
        pass
    else:
        kind = SourceKind.NEWS if label is SourceLabel.NEWS_SEARCH else SourceKind.FEED
        return Inspection(url=response.url, kind=kind, method=FetchMethod.RSS)

    if label is SourceLabel.NEWS_SEARCH:
        raise SourceRejected("A news search source must be an RSS feed URL")

    html = response.text()
    if label in PREFER_FEED_LABELS:
        for candidate in section_feed_candidates(html, response.url, label):
            try:
                feed = await fetcher.get(candidate, accept=FEED_ACCEPT)
                parse_feed(feed.body)
            except FetchError:
                continue
            return Inspection(
                url=feed.url,
                kind=SourceKind.FEED,
                method=FetchMethod.RSS,
                note=f"Found an RSS feed for this page and used it instead: {feed.url}",
            )

    if not extract_main_text(html, url=response.url):
        raise SourceRejected(NEEDS_JS[0].upper() + NEEDS_JS[1:])
    kind = SourceKind.PRICING if label is SourceLabel.PRICING else SourceKind.PAGE
    return Inspection(url=response.url, kind=kind, method=FetchMethod.PAGE)


async def _job_board(fetcher: Fetcher, url: str) -> Inspection:
    from radar.sources.candidates import parse_page, verify_board

    board = board_from_url(url)
    note = ""
    if board is None:
        try:
            response = await fetcher.get(url, accept=PAGE_ACCEPT)
        except FetchError as exc:
            raise SourceRejected(_explain(exc)) from exc
        links = parse_page(response.text(), response.url).links
        boards = [b for b in (board_from_url(u) for u, _ in links) if b is not None]
        if not boards:
            raise SourceRejected(NO_BOARD)
        board = boards[0]
        note = f"Found the {board.label} on this page and used it: {board.url}"
    count = await verify_board(fetcher, board)
    if count is None:
        raise SourceRejected(f"The {board.label} at {board.url} did not answer; check the URL")
    return Inspection(url=board.url, kind=SourceKind.JOBS, method=FetchMethod.API, note=note)


def _explain(exc: FetchError) -> str:
    if exc.kind is FetchErrorKind.DISALLOWED:
        return "The site's robots.txt does not allow automated access to this page"
    if exc.kind is FetchErrorKind.BLOCKED:
        return f"The site blocks automated access ({exc}); Radar does not get around blocks"
    if exc.kind is FetchErrorKind.GONE:
        return "The page was not found"
    if exc.kind is FetchErrorKind.TRANSIENT:
        return f"Could not reach the page ({exc}); try again later"
    return f"Could not use this page: {exc}"
