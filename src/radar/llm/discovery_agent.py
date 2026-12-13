"""Source discovery: the agent loop and its read-only tools over code-built candidates
(ARCHITECTURE.md, "Discovery: code first, agent second").

`discover` returns the sources to propose for one competitor:
1. candidates from `sources/candidates.py` (no model);
2. the agent (balanced model, else small) chooses among them, with at most
   `discovery.max_tool_calls` calls to `fetch_page`, `list_links`, `find_feeds` and `probe`;
3. guards in code: every URL answered 200 during candidate building or the loop, sits on
   the competitor's domain or a subdomain and passes robots.txt; feeds must parse;
4. job boards (verified in code, never from the model) and a Google News search are
   always added.
Without a model, or when the agent fails or the budget is spent, the candidates that
answered 200 are proposed by rule, with the reason "Found at <path>".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import structlog

from radar.enums import FetchMethod, SourceKind, SourceLabel
from radar.llm.client import LLM, LLMError, LLMNotConfigured, Tier, Tool
from radar.llm.prompts import load_prompt
from radar.llm.schemas import ProposedSource, SourceProposal
from radar.settings import Settings
from radar.sources import candidates as cand
from radar.sources import news
from radar.sources.candidates import Candidates
from radar.sources.page import PAGE_ACCEPT
from radar.sources.text import extract_main_text
from radar.sources.web.fetcher import Fetcher, FetchError

log = structlog.get_logger(__name__)

PROMPT_ID = "discover.v1"
MAX_PAGE_CHARS = 8000
MAX_LINKS = 80
MAX_PROBE_PATHS = 8
MIN_CONFIDENCE = 0.3
# Rule-based fallback: what to propose for each type, in order.
FALLBACK_LABELS = (
    SourceLabel.CHANGELOG, SourceLabel.BLOG, SourceLabel.NEWSROOM, SourceLabel.PRICING,
    SourceLabel.PARTNERS, SourceLabel.INTEGRATIONS,
)  # fmt: skip


@dataclass(frozen=True)
class Proposal:
    url: str
    kind: SourceKind
    method: FetchMethod
    label: SourceLabel
    reason: str


@dataclass
class Discovery:
    proposals: list[Proposal] = field(default_factory=list)
    used_agent: bool = False
    notes: list[str] = field(default_factory=list)


async def discover(
    fetcher: Fetcher,
    llm: LLM | None,
    *,
    name: str,
    domain: str,
    settings: Settings,
    stage: str = "discover",
) -> Discovery:
    found = await cand.build(fetcher, domain, settings)
    result = Discovery(notes=list(found.notes))
    chosen: list[Proposal] = []
    if llm is not None:
        try:
            answer = await _run_agent(fetcher, llm, found, name, settings, stage)
        except LLMNotConfigured as exc:
            result.notes.append(f"No model for the agent: {exc}")
        except LLMError as exc:  # includes BudgetExceeded: fall back to rules
            log.warning("discovery_agent_failed", domain=domain, error=str(exc))
            result.notes.append(f"The discovery agent failed ({exc}); proposed by rule instead")
        else:
            chosen = await guard(fetcher, found, answer.sources, settings)
            result.used_agent = True
    if not result.used_agent:
        chosen = fallback(found)
    extra, notes = await always_added(fetcher, found, name, settings)
    result.proposals = chosen[: settings.discovery.max_proposals] + extra
    result.notes += notes
    return result


# --- the agent -----------------------------------------------------------------------------


async def _run_agent(
    fetcher: Fetcher, llm: LLM, found: Candidates, name: str, settings: Settings, stage: str
) -> SourceProposal:
    tier = Tier.BALANCED if llm.settings.models.balanced else Tier.SMALL
    return await llm.agent(
        tier=tier,
        prompt=load_prompt(PROMPT_ID),
        input=f"Competitor: {name}\n\n{found.describe()}",
        tools=tools(fetcher, found),
        final=Tool(
            name="submit_sources",
            description="Submit the sources to propose. Ends the task.",
            parameters=SourceProposal.model_json_schema(),
        ),
        schema=SourceProposal,
        stage=stage,
        max_tool_calls=settings.discovery.max_tool_calls,
    )


def _url_param(description: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"url": {"type": "string", "description": description}},
        "required": ["url"],
        "additionalProperties": False,
    }


def tools(fetcher: Fetcher, found: Candidates) -> list[Tool]:
    """Read-only tools limited to the competitor's domain. Every URL that answers 200 is
    remembered in `found.ok_urls`, so the guards accept it."""

    def allowed_url(raw: object) -> str:
        url = cand.clean_url(str(raw or ""))
        if not url or not cand.on_domain(url, found.domain):
            raise ValueError(f"only URLs on {found.domain} or its subdomains can be read")
        return url

    async def get_page(raw: object) -> tuple[str, cand.ParsedPage, str]:
        url = allowed_url(raw)
        response = await fetcher.get(url, accept=PAGE_ACCEPT)
        final = cand.clean_url(response.url)
        found.ok_urls.update({url, final} if cand.on_domain(final, found.domain) else {url})
        return final, cand.parse_page(response.text(), response.url), response.text()

    async def fetch_page(args: dict[str, Any]) -> str:
        try:
            final, page, html = await get_page(args.get("url"))
        except FetchError as exc:
            return f"Could not fetch: {exc}"
        text = extract_main_text(html, url=final)[:MAX_PAGE_CHARS]
        links = [f"{u} {t!r}" for u, t in _relevant_links(page, found)][:30]
        return (
            f"URL: {final}\nTitle: {page.title}\n\nText:\n{text or '(no readable text)'}\n\n"
            "Links:\n" + "\n".join(links)
        )[: MAX_PAGE_CHARS + 3000]

    async def list_links(args: dict[str, Any]) -> str:
        try:
            _, page, _ = await get_page(args.get("url"))
        except FetchError as exc:
            return f"Could not fetch: {exc}"
        links = [f"{u} {t!r}" for u, t in _relevant_links(page, found)][:MAX_LINKS]
        return "\n".join(links) or "No links on the competitor's domain."

    async def find_feeds(args: dict[str, Any]) -> str:
        try:
            _, page, _ = await get_page(args.get("url"))
        except FetchError as exc:
            return f"Could not fetch: {exc}"
        lines = []
        for feed in [f for f in page.feeds if cand.on_domain(f, found.domain)][:5]:
            title = found.feeds.get(feed) or await cand.verify_feed(fetcher, feed)
            if title is None:
                lines.append(f"{feed} (does not parse as a feed)")
                continue
            found.feeds[feed] = title
            found.ok_urls.add(feed)
            lines.append(f'{feed} "{title}"')
        return "\n".join(lines) or "No RSS or Atom feed advertised on this page."

    async def probe(args: dict[str, Any]) -> str:
        paths = args.get("paths") or []
        base = found.home_url
        lines = []
        for path in [str(p) for p in paths][:MAX_PROBE_PATHS]:
            url = allowed_url(urljoin(base, path))
            result = await fetcher.probe(url)
            if result.ok:
                found.ok_urls.add(url)
            lines.append(f"{url}: {result.status or result.error}")
        return "\n".join(lines) or "No paths given."

    return [
        Tool("fetch_page", "Read a page on the competitor's domain: title, main text "
             "(up to 8,000 characters) and its relevant links.",
             _url_param("Absolute URL on the competitor's domain"), fetch_page),
        Tool("list_links", "Links on a page, with anchor text, kept to the competitor's "
             "domain.", _url_param("Absolute URL on the competitor's domain"), list_links),
        Tool("find_feeds", "RSS or Atom feeds a page advertises, each checked to parse.",
             _url_param("Absolute URL on the competitor's domain"), find_feeds),
        Tool("probe", "HTTP status of extra paths on the competitor's site, e.g. "
             "['/whats-new', '/docs/changelog'].",
             {"type": "object",
              "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
              "required": ["paths"], "additionalProperties": False}, probe),
    ]  # fmt: skip


def _relevant_links(page: cand.ParsedPage, found: Candidates) -> list[tuple[str, str]]:
    seen: set[str] = set()
    out = []
    for url, text in page.links:
        if url in seen or not cand.on_domain(url, found.domain):
            continue
        seen.add(url)
        out.append((url, text[:60]))
    return out


# --- guards --------------------------------------------------------------------------------


async def guard(
    fetcher: Fetcher, found: Candidates, proposed: list[ProposedSource], settings: Settings
) -> list[Proposal]:
    """Keep only proposals that are safe and real; see the module docstring."""
    out: list[Proposal] = []
    seen: set[str] = set()
    for p in sorted(proposed, key=lambda p: -p.confidence):
        url = cand.clean_url(p.url)
        why = _refusal(found, url, p)
        if why is None and url in seen:
            why = "duplicate"
        if why is None and not await fetcher.allowed(url):
            why = "robots.txt disallows it"
        if why is None and p.kind == "feed" and url not in found.feeds:
            title = await cand.verify_feed(fetcher, url)
            if title is None:
                why = "not a working feed"
            else:
                found.feeds[url] = title
        if why is not None:
            log.info("discovery_proposal_dropped", url=p.url, reason=why)
            continue
        seen.add(url)
        kind = {"feed": SourceKind.FEED, "page": SourceKind.PAGE, "pricing": SourceKind.PRICING}
        out.append(
            Proposal(
                url=url,
                kind=kind[p.kind],
                method=FetchMethod.RSS if p.kind == "feed" else FetchMethod.PAGE,
                label=SourceLabel(p.label),
                reason=" ".join(p.reason.split())[:200] or "Proposed by the discovery agent",
            )
        )
    return out


def _refusal(found: Candidates, url: str, p: ProposedSource) -> str | None:
    if not url:
        return "not an http(s) URL"
    if not cand.on_domain(url, found.domain):
        return "not on the competitor's domain"
    if url not in found.ok_urls:
        return "never answered 200 during discovery"
    if p.confidence < MIN_CONFIDENCE:
        return "low confidence"
    return None


# --- without the agent ---------------------------------------------------------------------


def fallback(found: Candidates) -> list[Proposal]:
    """One source per type from the candidates that answered 200, preferring the section's
    own feed; the homepage when nothing else was found."""
    out: list[Proposal] = []
    used: set[str] = set()
    ok = found.ok_pages()
    for label in FALLBACK_LABELS:
        pages = sorted((c for c in ok if c.label is label), key=lambda c: (len(c.path), c.url))
        if not pages:
            continue
        page = pages[0]
        feed = section_feed(found, page) if label is not SourceLabel.PRICING else None
        path = page.path
        if feed is not None and feed not in used:
            used.add(feed)
            out.append(Proposal(feed, SourceKind.FEED, FetchMethod.RSS, label,
                                f"Found at {path}; has an RSS feed"))  # fmt: skip
        elif page.url not in used:
            used.add(page.url)
            kind = SourceKind.PRICING if label is SourceLabel.PRICING else SourceKind.PAGE
            out.append(Proposal(page.url, kind, FetchMethod.PAGE, label, f"Found at {path}"))
    if not out and found.home_url in found.ok_urls:
        reason = "The homepage: launches and messaging"
        home = Proposal(found.home_url, SourceKind.PAGE, FetchMethod.PAGE, SourceLabel.HOMEPAGE,
                        reason)  # fmt: skip
        out.append(home)
    return out


def section_feed(found: Candidates, page: cand.Candidate) -> str | None:
    """A verified feed carrying this section's posts: under its path, or (for a blog) any
    feed on the same host."""
    section = page.path.rstrip("/") + "/"
    host = urlsplit(page.url).hostname
    same_host = [f for f in found.feeds if urlsplit(f).hostname == host]
    own = [f for f in same_host if urlsplit(f).path.startswith(section)]
    if own:
        return own[0]
    listed = [f for f in page.feeds if f in found.feeds]
    in_section = [f for f in listed if urlsplit(f).path.startswith(section)]
    if in_section:
        return in_section[0]
    if page.label is SourceLabel.BLOG and (listed or same_host):
        return (listed or same_host)[0]
    return None


async def always_added(
    fetcher: Fetcher, found: Candidates, name: str, settings: Settings
) -> tuple[list[Proposal], list[str]]:
    """Job boards found in code (already verified through their API) and the Google News
    search, never left to the model. The news search is proposed only when robots.txt
    allows it, like every other source; otherwise a note says why it is missing."""
    out = [
        Proposal(board.url, SourceKind.JOBS, FetchMethod.API, SourceLabel.JOB_BOARD,
                 f"{board.label} linked from the site ({count} open roles)")
        for board, count in found.boards
    ]  # fmt: skip
    notes: list[str] = []
    url = news.search_url(name, settings.news)
    if await fetcher.allowed(url):
        out.append(
            Proposal(
                url,
                SourceKind.NEWS,
                FetchMethod.RSS,
                SourceLabel.NEWS_SEARCH,
                f'Google News search for "{name}" (third-party coverage)',
            )
        )
    else:
        notes.append(f"No Google News search: {news.NEWS_HOST}'s robots.txt does not allow it")
    return out, notes
