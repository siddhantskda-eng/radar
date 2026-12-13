"""Code-side source discovery (ARCHITECTURE.md, "Discovery: code first, agent second").

No model is involved here. From a competitor's domain this collects:
- the homepage's links with their anchor text, kept when they stay on the competitor's
  domain (or a subdomain) or point to a known job board;
- up to `discovery.sitemap_urls` URLs from `sitemap.xml` (one level of sitemap index);
- `<link rel="alternate">` feeds from the homepage and the blog, news and changelog pages;
- the common paths (/changelog, /pricing, ...) probed with HEAD, falling back to GET;
- Greenhouse and Lever boards linked from the homepage or careers pages, checked against
  their public API.

Every URL that answered 200 is remembered: discovery's guards only accept proposals among
them. Feeds are fetched and parsed before they count.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import structlog

from radar.enums import SourceLabel
from radar.settings import Settings
from radar.sources.ats import Board, board_from_url, is_ats_host
from radar.sources.feed import FEED_ACCEPT, parse_feed
from radar.sources.inspect import FEED_TYPES
from radar.sources.jobs import JSON_ACCEPT, parse_roles
from radar.sources.page import PAGE_ACCEPT
from radar.sources.web.fetcher import Fetcher, FetchError

log = structlog.get_logger(__name__)

COMMON_PATHS = (
    "/changelog", "/release-notes", "/blog", "/blog/rss", "/pricing", "/press", "/newsroom",
    "/partners", "/integrations", "/careers",
)  # fmt: skip
# Path segments and anchor words that say what a page is, most specific first.
LABEL_RULES: tuple[tuple[SourceLabel, tuple[str, ...], tuple[str, ...]], ...] = (
    (SourceLabel.CHANGELOG,
     ("changelog", "release-notes", "releasenotes", "releases", "whats-new", "what-s-new",
      "product-updates", "updates"),
     ("changelog", "release notes", "what's new", "whats new", "product updates")),
    (SourceLabel.PRICING, ("pricing", "plans", "plans-and-pricing"), ("pricing", "plans")),
    (SourceLabel.NEWSROOM, ("press", "newsroom", "news", "media", "press-releases"),
     ("press", "newsroom", "news", "media")),
    (SourceLabel.BLOG, ("blog",), ("blog",)),
    (SourceLabel.PARTNERS, ("partners", "partner", "partner-program"), ("partners",)),
    (SourceLabel.INTEGRATIONS, ("integrations", "marketplace", "apps", "app-directory"),
     ("integrations", "marketplace", "app directory")),
    (SourceLabel.JOB_BOARD, ("careers", "jobs", "join-us", "work-with-us"),
     ("careers", "jobs", "we're hiring", "join us")),
)  # fmt: skip
MAX_LINK_CANDIDATES = 40
MAX_PAGE_READS = 8  # pages fetched in full for their title, feeds and job board links
MAX_FEED_CHECKS = 8
MAX_SITEMAPS = 3
MAX_DEPTH = 3  # path segments; deeper URLs are posts, not sections


@dataclass
class Candidate:
    url: str
    label: SourceLabel | None
    found_via: list[str] = field(default_factory=list)
    status: int | None = None
    title: str = ""
    feeds: list[str] = field(default_factory=list)

    @property
    def path(self) -> str:
        return urlsplit(self.url).path or "/"


@dataclass
class Candidates:
    domain: str
    home_url: str
    pages: dict[str, Candidate] = field(default_factory=dict)
    feeds: dict[str, str] = field(default_factory=dict)  # verified feed URL -> feed title
    boards: list[tuple[Board, int]] = field(default_factory=list)  # verified, with role count
    ok_urls: set[str] = field(default_factory=set)  # every URL that answered 200
    notes: list[str] = field(default_factory=list)

    def add(self, url: str, label: SourceLabel | None, via: str) -> Candidate:
        found = self.pages.get(url)
        if found is None:
            found = self.pages[url] = Candidate(url=url, label=label)
        if label is not None and found.label is None:
            found.label = label
        if via not in found.found_via:
            found.found_via.append(via)
        return found

    def ok_pages(self) -> list[Candidate]:
        return [c for c in self.pages.values() if c.status is not None and 200 <= c.status < 300]

    def describe(self) -> str:
        """The candidate list as the agent reads it."""
        lines = [f"Competitor domain: {self.domain}", f"Homepage: {self.home_url}", ""]
        lines.append("Candidate pages (status, guessed type, how found, title, feeds):")
        for c in sorted(self.pages.values(), key=lambda c: (c.status != 200, c.path)):
            label = c.label.value if c.label else "unknown"
            extra = f' title "{c.title}"' if c.title else ""
            feeds = f" feeds: {', '.join(c.feeds)}" if c.feeds else ""
            lines.append(
                f"- {c.url} [{c.status or 'not fetched'}] {label}; {'; '.join(c.found_via)}"
                f"{extra}{feeds}"
            )
        if self.feeds:
            lines.append("")
            lines.append("Verified RSS/Atom feeds:")
            lines += [f'- {url} "{title}"' for url, title in self.feeds.items()]
        if self.boards:
            lines.append("")
            lines.append("Job boards (added by Radar automatically; do not propose them):")
            lines += [f"- {b.url} ({n} open roles)" for b, n in self.boards]
        return "\n".join(lines)


# --- HTML parsing --------------------------------------------------------------------------


class _Links(HTMLParser):
    """`<a href>` links with their text, `<link rel=alternate>` feeds, and the title."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self.feeds: list[str] = []
        self.title = ""
        self._href: str | None = None
        self._text: list[str] = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a" and a.get("href"):
            self._href, self._text = a["href"], []
        elif tag == "link":
            rel = a.get("rel", "").lower().split()
            if "alternate" in rel and a.get("type", "").lower() in FEED_TYPES and a.get("href"):
                self.feeds.append(a["href"])
        elif tag == "title":
            self._in_title = True
        elif tag == "img" and self._href is not None and a.get("alt"):
            self._text.append(a["alt"])

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._href is not None:
            self.links.append((self._href, " ".join(" ".join(self._text).split())))
            self._href = None
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)
        if self._in_title and not self.title:
            self.title = " ".join(data.split())[:120]


@dataclass(frozen=True)
class ParsedPage:
    links: list[tuple[str, str]]  # absolute URL, anchor text
    feeds: list[str]
    title: str


def parse_page(html: str, base_url: str) -> ParsedPage:
    parser = _Links()
    try:
        parser.feed(html)
    except Exception:  # malformed HTML: keep whatever was parsed
        log.info("html_parse_error", url=base_url)
    links = [(clean_url(urljoin(base_url, h)), t) for h, t in parser.links]
    feeds = [clean_url(urljoin(base_url, h)) for h in parser.feeds]
    return ParsedPage([(u, t) for u, t in links if u], [f for f in feeds if f], parser.title)


def clean_url(url: str) -> str:
    """http(s) only, no fragment, no credentials, lowercase host; "" otherwise."""
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
        return ""
    host = parts.hostname.lower() + (f":{parts.port}" if parts.port else "")
    return urlunsplit((parts.scheme, host, parts.path or "/", parts.query, ""))


def on_domain(url: str, domain: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def guess_label(url: str, anchor: str = "") -> SourceLabel | None:
    segments = [s.lower() for s in urlsplit(url).path.split("/") if s]
    text = anchor.lower()
    for label, words, anchors in LABEL_RULES:
        if any(seg in words for seg in segments):
            return label
        if text and any(re.search(rf"\b{re.escape(a)}\b", text) for a in anchors):
            return label
    return None


def is_section(url: str) -> bool:
    """A section page (/blog, /docs/changelog), not one post (/blog/2026/05/new-thing)."""
    segments = [s for s in urlsplit(url).path.split("/") if s]
    return len(segments) <= MAX_DEPTH and not urlsplit(url).query


_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.IGNORECASE)


# --- building ------------------------------------------------------------------------------


async def build(fetcher: Fetcher, domain: str, settings: Settings) -> Candidates:
    """Collect candidates for one competitor. Network errors become notes, never raise."""
    domain = domain.lower().removeprefix("www.")
    found = Candidates(domain=domain, home_url=f"https://{domain}/")
    board_links: list[str] = []

    # 1. Homepage: links, feeds.
    try:
        home = await fetcher.get(found.home_url, accept=PAGE_ACCEPT)
    except FetchError as exc:
        found.notes.append(f"Homepage not reachable: {exc}")
    else:
        found.home_url = clean_url(home.url) or found.home_url
        found.ok_urls.add(found.home_url)
        page = parse_page(home.text(), home.url)
        home_candidate = found.add(found.home_url, SourceLabel.HOMEPAGE, "homepage")
        home_candidate.status, home_candidate.title = home.status, page.title
        home_candidate.feeds = [f for f in page.feeds if on_domain(f, domain)]
        _collect_links(found, page, "homepage link", board_links)

    # 2. Sitemap.
    await _sitemap(fetcher, found, settings.discovery.sitemap_urls)

    # 3. Common paths.
    base = f"{urlsplit(found.home_url).scheme}://{urlsplit(found.home_url).netloc}"
    for path in COMMON_PATHS:
        url = base + path
        if url not in found.pages:
            found.add(url, guess_label(url), "common path")

    # 4. Status of every candidate (HEAD, GET when HEAD is refused).
    for candidate in list(found.pages.values()):
        if candidate.status is not None:
            continue
        probe = await fetcher.probe(candidate.url)
        candidate.status = probe.status
        final = clean_url(probe.url)
        if probe.ok:
            found.ok_urls.add(candidate.url)
            if final and final != candidate.url and on_domain(final, domain):
                found.ok_urls.add(final)
                candidate.found_via.append(f"redirects to {final}")

    # 5. Read the pages that tell the most: section feeds, titles, job board links.
    readable = (SourceLabel.CHANGELOG, SourceLabel.BLOG, SourceLabel.NEWSROOM,
                SourceLabel.JOB_BOARD, SourceLabel.PRICING)  # fmt: skip
    to_read = [c for c in found.ok_pages() if c.label in readable and not c.title]
    for candidate in sorted(to_read, key=lambda c: len(c.path))[:MAX_PAGE_READS]:
        try:
            response = await fetcher.get(candidate.url, accept=PAGE_ACCEPT)
        except FetchError as exc:
            candidate.status = exc.status
            continue
        page = parse_page(response.text(), response.url)
        candidate.title = page.title
        candidate.feeds = [f for f in page.feeds if on_domain(f, domain)]
        if candidate.label is SourceLabel.JOB_BOARD:
            board_links += [u for u, _ in page.links if is_ats_host(urlsplit(u).hostname or "")]

    # 6. Verify feeds: fetched and parsed.
    feed_urls: list[str] = []
    for c in found.pages.values():
        feed_urls += [f for f in c.feeds if f not in feed_urls]
    blog_rss = base + "/blog/rss"
    if found.pages.get(blog_rss) and found.pages[blog_rss].status == 200:
        feed_urls.append(blog_rss)
    for url in feed_urls[:MAX_FEED_CHECKS]:
        title = await verify_feed(fetcher, url)
        if title is not None:
            found.feeds[url] = title
            found.ok_urls.add(url)

    # 7. Job boards, checked against their API.
    boards = {b for b in (board_from_url(u) for u in board_links) if b is not None}
    for board in sorted(boards, key=lambda b: (b.ats.value, b.slug)):
        count = await verify_board(fetcher, board)
        if count is not None:
            found.boards.append((board, count))
    return found


def _collect_links(found: Candidates, page: ParsedPage, via: str, board_links: list[str]) -> None:
    added = 0
    for url, anchor in page.links:
        host = urlsplit(url).hostname or ""
        if is_ats_host(host):
            board_links.append(url)
            continue
        if not on_domain(url, found.domain) or not is_section(url):
            continue
        label = guess_label(url, anchor)
        if label is None or added >= MAX_LINK_CANDIDATES:
            continue
        found.add(url, label, f"{via} '{anchor[:40]}'" if anchor else via)
        added += 1


async def _sitemap(fetcher: Fetcher, found: Candidates, limit: int) -> None:
    if limit <= 0:
        return
    base = f"{urlsplit(found.home_url).scheme}://{urlsplit(found.home_url).netloc}"
    queue: list[str] = [base + "/sitemap.xml"]
    read = 0
    urls: list[str] = []
    while queue and read < MAX_SITEMAPS and len(urls) < limit:
        sitemap = queue.pop(0)
        read += 1
        try:
            response = await fetcher.get(sitemap, accept="application/xml, text/xml")
        except FetchError:
            continue
        locs = _LOC.findall(response.text())
        if "<sitemapindex" in response.text()[:2000].lower():
            queue += [u for u in locs if on_domain(u, found.domain)][: MAX_SITEMAPS - read]
            continue
        urls += locs[: limit - len(urls)]
    for raw in urls:
        url = clean_url(raw)
        if not url or not on_domain(url, found.domain) or not is_section(url):
            continue
        label = guess_label(url)
        # Keep section roots only: /blog, not /blog/some-post.
        if label is not None and label is not SourceLabel.JOB_BOARD and _is_root_of(url, label):
            found.add(url, label, "sitemap")


def _is_root_of(url: str, label: SourceLabel) -> bool:
    words = next(w for lbl, w, _ in LABEL_RULES if lbl is label)
    segments = [s.lower() for s in urlsplit(url).path.split("/") if s]
    return bool(segments) and segments[-1] in words


async def verify_feed(fetcher: Fetcher, url: str) -> str | None:
    """The feed's title if the URL serves a parseable RSS or Atom feed, else None."""
    try:
        response = await fetcher.get(url, accept=FEED_ACCEPT)
        entries = parse_feed(response.body)
    except FetchError:
        return None
    match = re.search(r"<title[^>]*>([^<]{1,120})</title>", response.text(), re.IGNORECASE)
    title = " ".join(match.group(1).split()) if match else ""
    return title or f"{len(entries)} items"


async def verify_board(fetcher: Fetcher, board: Board) -> int | None:
    """The number of open roles if the board's API answers, else None."""
    try:
        response = await fetcher.get(board.api_url, accept=JSON_ACCEPT)
        return len(parse_roles(board, json.loads(response.body)))
    except (FetchError, ValueError):
        return None
