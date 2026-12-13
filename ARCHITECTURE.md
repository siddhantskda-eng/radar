# Radar: Engineering Architecture

Status: draft for review, 13 Dec 2026 · Implements PRD.md and DESIGN.md

## Overview

Radar is a single-user, self-hosted Python app: a scheduler drives a seven-stage pipeline that writes to one SQLite file, a Streamlit UI sits on top, and a tiny HTTP service answers the links in emails (confirm, feedback, mute, unsubscribe). It runs as one process on a laptop, a home server or a small VPS (Docker image provided), with no queue and no cloud database.

**Scope.** Discover competitors' public sources with an agent, fetch approved sources on a schedule, detect meaningful changes, classify them into events, deduplicate across sources, score relevance against the user's profile, and send instant alert and digest emails. Other alert channels, social media, app stores and paid data sources are out of scope.

**Principles**

1. **Deterministic first, LLM second.** Code fetches, extracts, diffs, filters cosmetic changes, clusters, applies thresholds and sends email; the LLM only reads changed text, classifies, judges relevance and writes summaries.
2. **Every event has a source.** Each event stores at least one source URL and a verbatim evidence quote that is checked against the fetched text.
3. **Never email twice.** Events, not changes, are the unit of notification; an emailed-event log makes notify idempotent.
4. **Stages are idempotent and resumable.** Re-running a stage never duplicates rows; a crash resumes from the last finished item.
5. **One core, three front ends.** The scheduler, the UI and the CLI call the same `pipeline` service; none contains business logic.
6. **Adapters at the edges.** Source types, the LLM provider and the email transport sit behind small interfaces, so they can be swapped or mocked in tests.

**Key decisions**

| Decision | Choice | Alternatives considered |
| --- | --- | --- |
| Language | Python 3.12 | TypeScript (weaker scraping and data tooling) |
| UI | Streamlit, multipage (same as Scout) | FastAPI + HTMX (more code), React (overkill for one user) |
| Email link endpoints | FastAPI app with 5 routes, served by uvicorn | Streamlit (cannot handle one-click POST unsubscribe) |
| Scheduler | APScheduler with one `tick` job every 5 minutes that reads what is due from the DB (sources by `next_fetch_at`, digests by recipient settings), plus a daily retention job; no job store | One APScheduler job per cycle (cycles collide and get skipped; UI changes need job rescheduling across processes), cron (no UI visibility), Celery beat (needs Redis) |
| Storage | SQLite via SQLModel, WAL mode, `busy_timeout` 5 s (three processes write) | Postgres (needs a server) |
| Embeddings store | Vectors as float32 blobs in SQLite, cosine in NumPy over a 14-day window per competitor | sqlite-vec, pgvector (unneeded at this scale) |
| HTTP | httpx (async) with per-host rate limits | requests (no async) |
| Extraction | trafilatura for main text; selectolax for links and feeds discovery | BeautifulSoup (slower) |
| Feeds | feedparser | Custom XML parsing |
| Diff | difflib on normalized text blocks | Visual diff (noisy) |
| LLM | OpenAI Responses API via the official Python SDK, Pydantic structured outputs; OpenAI embeddings | Raw JSON prompting (fragile) |
| Email rendering | Jinja2 templates with inline CSS (premailer) + plain-text template | MJML (needs Node) |
| Email transport | SMTP (aiosmtplib) or Resend HTTP API behind one interface in v1.0; Postmark, SES and SendGrid adapters P1 | Provider lock-in |
| Job-board connectors | Greenhouse and Lever copied from Scout into `sources/jobs/` (MIT, noted in file headers) so the repo stands alone; Ashby and Workable P1 | Shared package (extra release step; open question) |
| Packaging | uv, `pyproject.toml`, single `radar` entry point; Dockerfile | Poetry |

## System diagram

```mermaid
flowchart TB
  SCH["Scheduler (APScheduler)<br/>5-minute tick: due sources, due digests"] --> R
  CLI["CLI (Typer)<br/>serve, ui, run, stage, discover, eval, demo, doctor"] --> R
  UI["Streamlit UI<br/>Events, Competitors, Alerts, Profile, Runs"] --> R
  UI --> DB
  LNK["Link service (FastAPI)<br/>confirm, feedback, mute, unsubscribe"] --> DB
  R["Pipeline runner<br/>worker thread, progress rows, resume, budget guard"] --> DB
  R --> P
  subgraph P [Pipeline]
    S0[Discover] -.once per competitor.-> S1
    S1[Fetch] --> S2[Detect] --> S3[Classify] --> S4[Cluster] --> S5[Score] --> S6[Notify]
  end
  P --> C[Source adapters<br/>feed, page, pricing, jobs, news, imap]
  P --> L[LLM client<br/>schemas, agent, embeddings]
  P --> M[Mailer<br/>templates, transport, tokens]
  P --> DB[(SQLite<br/>data/radar.db, WAL)]
  C -.-> W[Public web: competitor sites, RSS, ATS APIs, Google News RSS]
  L -.-> O[OpenAI API]
  M -.-> E[SMTP or email provider API]
```

`radar serve` runs the scheduler in its own process and starts the link service (port 8600, `python -m radar links`) and the Streamlit UI (port 8501) as child processes; if a child stops, or on SIGTERM or Ctrl+C, it stops the others and exits. Without `LINK_SECRET` it starts no link service and says so. `--host 0.0.0.0` (Docker) listens on every interface. They share state only through the SQLite file; nothing relies on in-memory state across them. Runs can start in the scheduler process or in the UI process ("Run now"), so the one-run-at-a-time rule is a lock in the DB (see the runner). Only source adapters, the LLM client and the mailer reach the network.

## Repository layout

One package, `radar`, with layers that only import downward: `ui`, `cli`, `scheduler` and `links` call `pipeline`; `pipeline` calls `stages`; stages call `sources`, `detect`, `llm`, `mail` and `db`.

```
radar/
  pyproject.toml            # uv project, entry point: radar = radar.cli:app
  Dockerfile  docker-compose.yml  .dockerignore
  docs/deploy.md            # Docker Compose, HTTPS for email links (Caddy), keeping the UI private
  LICENSE  PRIVACY.md  ACCEPTABLE_USE.md
  config.example.yaml       # schedule, weights, thresholds, models, limits, email
  profile.example.md        # template for the user's product profile
  .env.example              # OPENAI_API_KEY, SMTP or provider key, LINK_SECRET
  src/radar/
    cli.py                  # Typer: init, serve, ui, links, run, runs, stage <name>, discover, eval, demo, doctor, purge,
                            #   competitor (add/list/pause/resume/remove), source (add/list/approve/reject/remove),
                            #   recipient (add/list/resend/owner/test/remove)
    labels.py               # display names and badge colours shared by the UI and emails
    doctor.py               # setup checks behind `radar doctor`
    enums.py                # shared enums (event types, statuses, kinds)
    logs.py                 # structlog JSON file + console setup
    settings.py             # Pydantic Settings: config.yaml + env
    __main__.py             # `python -m radar` (how `radar serve` starts its children)
    evals.py                # `radar eval`: runs the cases through the real stages, writes evals/results.md
    demo.py                 # `radar demo`: synthetic dataset in data-demo/ (fictional .example companies)
    scheduler.py            # APScheduler: 5-minute tick (due sources, due digests), retention; data/scheduler.json
    pipeline/
      __init__.py           # the service API: start_run, cancel, run_progress, add_source, approve_sources
      lock.py               # run_lock: atomic acquire, heartbeat, stale takeover
      runner.py             # runs stages, writes run + progress rows (with summed counts), budget guard
      runs.py               # due work for the tick; run summaries, failures and month totals for the Runs page
      retention.py          # purge: old snapshots (keeping the two newest per source) and old events
      registry.py           # ordered stage list and dependencies
    stages/
      discover.py  fetch.py  detect.py  classify.py  cluster.py  score.py  notify.py
    sources/
      base.py               # SourceAdapter protocol, FetchResult, rate limiter
      candidates.py         # code-side discovery: links, sitemap, feeds, path probes, ATS detection
      inspect.py            # manual add: feed, page or job board, the page's own section feed, robots, readable text
      registry.py           # SourceKind -> adapter
      text.py               # HTML -> main text (trafilatura), feed HTML -> text, hashing
      feed.py               # RSS / Atom
      page.py               # HTML snapshot + main-text extraction (also pricing pages;
                            #   PricingTable extraction runs in detect)
      ats.py                # Greenhouse and Lever boards: URL parsing, board and API URLs
      jobs.py               # jobs adapter over the ATS APIs (Ashby, Workable P1)
      news.py               # Google News RSS search URL and the mention filter
      imap.py               # newsletter mailbox (P1)
      web/fetcher.py  robots.py
    detect/
      normalize.py          # boilerplate and volatile-token removal
      diff.py               # block diff, size threshold, ignore patterns
      pricing.py            # PricingTable normalization (currency, amount, period) and comparison
    llm/
      client.py             # OpenAI wrapper: parse(), agent(), embed(), cost meter, budget guard
      evidence.py           # evidence check: is the quote in the fetched text?
      schemas.py            # Pydantic output models
      prompts/              # versioned .md prompt files (classify.v1.md, ...); id = file stem
      discovery_agent.py    # source discovery: agent loop and tools over code-built candidates
    mail/
      content.py            # what an email says, as plain data built from stored fields
      render.py             # Jinja2 -> HTML (inline styles) + text
      templates/            # digest.html, confirm.html, *.txt, _layout.html, _macros.html, instant.html, _text.txt
      mailer.py             # signed links, deliver + send log, default_mailer / mailer_problem
      transport.py          # SMTP and Resend (Postmark, SES, SendGrid P1)
      system.py             # owner's budget warning, once a month
      tokens.py             # signed, expiring link tokens
    links/
      app.py                # FastAPI: /c, /u, /u/one-click, /f, /m; `radar links` serves it
    profile/
      store.py              # load, save, version profile.md
    db/
      models.py  session.py  types.py  repo.py
      migrations/           # Alembic env and versions; `radar init` upgrades to head
    ui/
      app.py
      pages/events.py  competitors.py  alerts.py  profile.py  runs.py  setup.py
      components/event_panel.py  diff_view.py  badges.py
  data/                     # gitignored: radar.db, profile.md, profiles/, snapshots/, logs/
  evals/                    # cases/*.yaml (86 labelled cases), README.md, results.md; runner is src/radar/evals.py
  tests/                    # unit, adapter fixtures, email snapshots, end-to-end
  docs/                     # architecture, email setup (SPF/DKIM/DMARC), compliance, deploy
```

## Pipeline runner and stage contracts

A run is a row in `run`, started by the scheduler or by hand. Each stage processes only items not yet done for its current version.

**Stage interface** (same as Scout)

```python
class Stage(Protocol):
    name: str
    version: str
    depends_on: list[str]
    serial_by: str | None  # items with the same key run one at a time

    def pending(self, db, run) -> Iterable[ItemKey]: ...
    async def process(self, item: ItemKey, ctx: StageContext) -> StageResult: ...
```

**Runner behaviour**

1. `pipeline.start_run(trigger, competitor_ids=None, source_ids=None)` takes the run lock, inserts a `run` row and starts a worker thread with its own asyncio loop. The lock is a single `run_lock` row claimed in a `BEGIN IMMEDIATE` transaction, with a heartbeat every 10 seconds; a lock whose heartbeat is older than 2 minutes is stale and can be taken over (the old run is marked `interrupted`). Only one run at a time, across all processes. A scheduler tick that finds the lock held does nothing; due sources stay due and are picked up by the next tick, so no cycle is ever lost. A manual "Run now" that finds the lock held shows "A run is in progress" in the UI.
2. Stages run in registry order; inside a stage, items run concurrently (`asyncio.Semaphore`, default 8) with per-host rate limits. A stage can declare `serial_by` (a key such as competitor id): items sharing that key run one at a time in `pending()` order. `cluster` uses `serial_by = competitor_id`.
3. After each item, the stage upserts its output and a `stage_item` row (resume point).
4. Progress goes to `run_stage` every second; the UI polls it.
5. Failed items are retried twice with backoff, then marked `failed`; the run continues.
6. Cancel sets `run.cancel_requested`; stages check it between items.
7. Stages that need a model declare `needs_llm` (skipped without one); stages that only use one when there is one (discover, detect) declare `uses_llm`. The runner builds the LLM client if any stage declares either.
8. Budget guard: every LLM call goes through `llm/client.py`, which checks the budget before calling. If the run's cost passes `limits.max_usd_per_run`, or the month's cost passes `limits.max_usd_per_month`, all LLM calls stop (classify, cluster embeddings, score, notify summaries, and pricing extraction in detect), the run ends `stopped_budget`, and, when the monthly budget is the one spent, the owner gets one warning email per month (`mail/system.py`; `email_send` slot `budget:<YYYY-MM>`, linking to the Runs page at `email.ui_url`). Deterministic work (fetch, hashing, diffs) continues so no data is lost; the unprocessed items run when budget is available. A stage that mixes both kinds of work (detect) returns `budget_deferred` for an item that needed the model: the item is not recorded, the stage's other items carry on, and the stage ends `stopped_budget` with the note "… (N items wait for budget)".

**Schedules (`scheduler.py`)**

| Job | Trigger | Does |
| --- | --- | --- |
| `tick` | every `schedule.tick_minutes` (5); the first tick runs at start | `pipeline.run_due`: if any source or digest is due, start one scheduled run (all stages) with the due sources as its `source_ids`; otherwise start nothing. (1) Due sources: approved or broken sources of active competitors with `next_fetch_at <= now` or never fetched, plus, while a confirmed recipient waits for the first digest, every source not fetched since that confirmation (so the first digest does not wait a whole interval). `next_fetch_at` is set after each fetch to `fetched_at + interval`, where interval is `schedule.high_priority_hours` (default 6) for high-priority competitors and `schedule.default_hours` (default 24) otherwise. (2) Due digests: each active recipient whose latest digest slot (computed from the recipient row each tick, so UI changes apply at once) has passed and has no `email_send` for that slot, and pending first (catch-up) digests that are ready; the run's notify stage sends them. Each tick writes `data/scheduler.json` (pid, time), which the Runs page and `radar runs` use to say whether a scheduler is running. A failing tick is logged and the scheduler carries on. |
| `rediscover` (P1) | every 30 days | Discovery for each competitor; new sources arrive as Proposed |
| `retention` | daily 03:00 in `schedule.timezone` | `pipeline.purge` (also `radar purge`): snapshots older than `retention.snapshot_days` (90) and their text files, always keeping the two newest per source (detect compares the newest with the one before it); events last updated more than `retention.event_days` (730) ago, with their candidates, sources, feedback and email links. Changes, feed items and job roles stay, so nothing is reported twice |

**Stage contracts**

| Stage | Reads | Writes | Item key | LLM |
| --- | --- | --- | --- | --- |
| discover | competitors named in the run's `discover_ids` (never scheduled in v1) | `source` (status `proposed`, reason); URLs the competitor already has in any status are skipped, so rejected sources are not proposed again | competitor id + run id | Code candidates, then the balanced model agent (small when balanced is not set); rule-based fallback without a model |
| fetch | approved, due `source` | `snapshot` (or `feed_item`, `job_role`), `source` health, `next_fetch_at`, `baseline_at` on first fetch | source id | None |
| detect | latest two snapshots per source, new feed items, job roles | `change` (or nothing if cosmetic or baseline); for pricing sources whose text hash changed, `snapshot.pricing_json` | snapshot id / feed item id | Small model, pricing sources only |
| classify | `change` | `candidate_event` with type, entities, evidence, evidence side | change id | Small model |
| cluster | `candidate_event`, recent `event` + embeddings | `event` (new or merged), `event_source` | candidate id; serial per competitor | Embeddings |
| score | new or changed `event` (first seen or updated in the last 30 days), `profile_version`, weights, feedback | `event.score`, `event.reason`, `score_parts` | event id + profile version | Small model |
| notify | scored events, recipients, mutes, `email_send` log | `email_send`, `email_event` | recipient id + window | Small or balanced model for email summary |

## Source adapters

```python
class SourceAdapter(Protocol):
    kind: SourceKind  # feed, page, pricing, jobs, news, imap

    async def fetch(self, source: Source, ctx: FetchContext) -> FetchResult: ...

    # FetchResult: status, etag, last_modified, items: list[FeedItem] | text: str | table: PricingTable
```

| Kind | How it fetches | What counts as a change |
| --- | --- | --- |
| `feed` | feedparser over RSS / Atom; conditional GET | New GUID or URL; the item's text is fetched with trafilatura if the summary is short |
| `page` | fetcher + trafilatura main text; `config.fetch.js_hosts` is reserved for JavaScript rendering, which is not implemented yet | Normalized text hash differs and the diff passes the cosmetic filter |
| `pricing` | page fetch only (no LLM in fetch). In detect, only when the normalized text hash changed: small-model `PricingTable` extraction, then `detect/pricing.py` normalizes currency codes, amounts (to minor units), billing periods (month, year) and plan names (casefolded) before comparing with the previous table | Any plan added or removed, or a price, currency, billing period or key limit changed (compared in code on normalized tables). The first extraction is the baseline |
| `jobs` | Greenhouse (departments API) and Lever (postings API, EU hosts too); Ashby and Workable P1 | New roles and closed roles; summarized into one change per competitor per run. The change text is a generated list of the roles ("Added: Senior Engineer, Payments (Berlin) …"), up to 40 listed, with notes on a hiring spike (3 or more new roles) or a first role in a new country; the evidence quote is checked against it. `job_role.change_id` and `closed_change_id` record which change reported a role, so each role is reported once, and a role opened and closed between two reports is never mentioned. A closed role listed again is reopened |
| `news` | Google News RSS: `"<competitor name>" when:7d`, filtered to items mentioning the name or domain. Only used where robots.txt allows it, which news.google.com currently does not | New item GUID. Item links are Google News redirect URLs: store the link as the source URL and the publisher from the item's `<source>` element; the change text is the title plus the description snippet; the article itself is not fetched |

**Baseline on first fetch.** When a source has no `baseline_at`, the fetch stores what it finds and sets `baseline_at`, and detect creates no changes from it: feed and news items are stored with `is_baseline = true`, job roles are recorded as the starting set, the first page snapshot and the first pricing table have nothing to compare against. The one exception is feed items (not news or jobs) published within `baseline.catch_up_days` (default 30): they become changes with `catch_up = true`. Their events are digest-only (never instant) and feed the recipient's first digest.
| `imap` (P1) | IMAP over TLS on a dedicated mailbox; messages matched to a competitor by sender domain | New message |

**Shared fetcher (`sources/web/fetcher.py`)**, also used by the discovery agent:

- checks `robots.txt` per host (cached 24 hours) and skips disallowed paths;
- per-host limit 1 request per second, global concurrency 8, 20 s timeout, max 2 MB per page;
- user agent `RadarBot/1.0 (+<repo URL>)`, no personal details;
- follows redirects itself (max 5) so robots.txt is checked on every hop;
- honours ETag and Last-Modified; 304 means no change;
- never sends cookies or credentials; a 401, 403 or CAPTCHA page marks the source `broken` with the reason, and the source is not retried until the next day.

**Source health.** Three failed fetches in a row set `source.status = broken`; the Competitors page shows it, and the next digest mentions it.

## Change detection (`detect/`)

1. **Normalize** (`detect/normalize.py`): split the extracted text into blocks (one per paragraph, heading or table row). Each block keeps its original text and gets a comparison key: Unicode NFKC, lowercased, whitespace collapsed, and volatile tokens replaced by a placeholder: dates in any common format, times, relative times ("3 hours ago"), "© <year>", reading times, UUIDs and long opaque ids, social-proof counters (only 1,000+ or "10k+" followed by a count noun; "up to 10 users" is a plan limit and stays), and `detect.ignore_patterns`. Pricing pages never mask counters. Blocks that are only a volatile token plus filler ("Last updated: …", "© 2026 Acme Inc. All rights reserved.") and cookie-banner lines are dropped. Prices, limits and version numbers are never masked.
2. **Hash:** fetch stores a new snapshot only when the extracted text's SHA-256 differs, so detect only sees snapshots that changed.
3. **Diff** (`detect/diff.py`) block keys with `difflib.SequenceMatcher`. Within a replaced range, an old and a new block with similarity ≥ 0.6 are one *edited* block; others are added or removed. A block removed in one place and added unchanged in another only *moved* and cancels out.
4. **Cosmetic filter:** the change size counts meaningful characters (letters and digits, placeholders excluded): whole added and removed blocks, but only the characters that actually changed inside an edited block, so a typo fix in a long paragraph stays small. Drop the change if the keys are identical, if only the order changed, or if the size is under `detect.min_chars` (default 40), unless the diff is short but important: a number changed inside an edited block ("$29" → "$39"), a whole added or removed block contains a number (a removed "Free: $0" plan line), a whole block of at least 20 meaningful characters was added or removed (a sentence, not a navigation label), or an edit added a capitalized name that is not the first word of a sentence (a new partner or region in a list). The last three rules came from the evals' first run.
5. Store a `change` row: source, before and after snapshot ids, added text (new blocks plus the new wording of edited blocks, where evidence quotes come from), removed text, size. Removals are kept: a change whose only text is removed (a plan, partner or feature taken away) is a valid change. Detect also sets `source.last_change_at`. Unique partial indexes allow at most one change per snapshot and per feed item, so a re-run never duplicates.

Feed, news, jobs and imap changes skip steps 1 to 4: each new item that is not baseline is a change whose text is the title plus the item's text; catch-up items become catch-up changes and do not move `last_change_at`. Pricing pages use the text diff above (with counters kept) to decide whether to extract a new `PricingTable`; see the `pricing` row under Source adapters.

**Manual sources.** When the user adds a URL, `sources/inspect.py` fetches it: a feed is stored as a feed; for a blog, changelog or newsroom page, a feed for that page's own section (advertised under its path, or at `<page>/feed/`) is used instead of the page. A site-wide feed is used only for a blog page or the site root, because a changelog page often advertises the site's blog feed. Pages with no readable text (JavaScript-only) and pages robots.txt disallows are refused with a message. A job board is accepted as a Greenhouse or Lever board URL, or as a careers page that links to one; the board is checked against its API before it is saved.

## LLM layer

All model calls go through `llm/client.py`. Nothing else imports `openai`.

```python
class LLM:
    async def parse(
        self, *, tier: Tier, prompt: Prompt, input: str, schema: type[T], stage: str
    ) -> T: ...
    def agent(
        self,
        *,
        tier: Tier,
        prompt: str,
        input: str,
        tools: list[Tool],
        schema: type[T],
        max_steps: int = 10,
    ) -> T: ...
    def embed(self, texts: list[str]) -> np.ndarray: ...
```

- `parse` calls `client.responses.parse(model=..., instructions=prompt, input=..., text_format=schema, prompt_cache_key=prompt.id, store=False)` and returns `response.output_parsed` (strict structured outputs). A refusal (refusal item or content filter) raises `LLMRefusal`: the stage records it as final and does not retry. A cut-off or unparsed answer raises `LLMIncomplete`: the item fails and is retried on the next run. A Pydantic validation error is retried once with the error appended.
- The OpenAI call sits behind a small `Backend` protocol (`OpenAIBackend` in production, a fake in tests); the runner gets the client from `default_llm`, which returns None when `OPENAI_API_KEY` or `models.small` is missing. Stages with `needs_llm = True` are then skipped with a note on their `run_stage` row (status `skipped`), and their items stay pending.
- `tier` maps to `models.small` and `models.balanced`; `embed` uses `models.embedding`. Confirm current OpenAI model IDs and prices on the OpenAI models and pricing pages at build time and put them in `config.yaml`; don't hard-code them.
- Every call writes an `llm_call` row with tokens, cached tokens, cost and latency, and adds its cost and tokens to the `run` row. Cost = (uncached input × `input` + cached input × `cached_input` + output × `output`) / 1M, with `cached_input` defaulting to `input`; a model missing from the price table costs 0 and logs a warning (`radar doctor` already flags it).
- Before each call the budget is checked: the run's `llm_call` cost against `limits.max_usd_per_run`, and the cost since the 1st of the month (UTC) against `limits.max_usd_per_month`; either raises `BudgetExceeded`. The runner then starts no further item of the stage, leaves unfinished items unrecorded (pending), skips later LLM stages with a note, runs the deterministic stages, and ends the run `stopped_budget`.
- Retries: 3 attempts with jittered backoff on 429 and 5xx.
- Prompt caching: system prompt and `profile.md` come first and stay byte-identical across calls.

**Output schemas (`llm/schemas.py`)**

| Schema | Fields | Used by |
| --- | --- | --- |
| `SourceProposal` | sources[] {kind, url, method, reason, confidence} | discover |
| `ChangeClassification` | event_type (feature, campaign, partnership, pricing, expansion, funding, hiring, other, noise), title, summary, entities {features[], partners[], regions[], plans[], prices[]}, effective_date, evidence_quote, evidence_side (added, removed), is_announcement | classify |
| `PricingTable` | plans[] {name, price, currency, period, key_limits[]} | pricing adapter |
| `Relevance` | overlap (0 to 1), reason, matched_profile_terms[] | score |
| `EmailSummary` | headline, summary (max 60 words), why_it_matters (max 25 words) | notify |
| `TrendSummary` (P1) | competitor, focus (max 3 sentences), evidence_event_ids[] | notify (digest) |

**Discovery: code first, agent second.**

1. **Candidates in code (`sources/candidates.py`), no LLM.** Fetch the homepage; collect its links with anchor text (filtered to the competitor's domains and known ATS hosts); read `sitemap.xml` (first 500 URLs); collect `<link rel="alternate">` feeds from the homepage and from any blog or news page found; probe the common paths (`/changelog`, `/release-notes`, `/blog`, `/blog/rss`, `/pricing`, `/press`, `/newsroom`, `/partners`, `/integrations`, `/careers`) with HEAD, retrying with a GET when the server answers 403, 405 or 501. Each candidate records its URL, how it was found, HTTP status, feeds found, and page title. ATS boards are detected from careers-page links by host pattern, and their slugs are extracted in code.
2. **Agent (`llm/discovery_agent.py`).** A function-calling loop with read-only tools, capped at 10 tool calls per competitor. Its input is the candidate list; its job is to choose the sources worth watching, set each one's type and fetch method, write the one-line reason, and look further only where the candidates leave a gap (for example a changelog linked from the docs site).

| Tool | What it does |
| --- | --- |
| `fetch_page(url)` | Fetcher text and links for a URL on the competitor's domain or its subdomains; max 8,000 characters |
| `list_links(url)` | Links on a page with their anchor text, filtered to the competitor's domains and known ATS hosts |
| `find_feeds(url)` | `<link rel="alternate">` RSS / Atom URLs on a page |
| `probe(paths)` | HEAD requests for extra paths, with the same GET fallback; returns status codes |
| `submit_sources(SourceProposal)` | Ends the loop |

The tool cap is `discovery.max_tool_calls`; after it, only `submit_sources` is offered. Guards after the loop: every proposed URL must have returned 200 during candidate building or the loop, sit on the competitor's domain or a subdomain, pass robots.txt, parse when proposed as a feed, and have a confidence of at least 0.3; at most `discovery.max_proposals` are kept, highest confidence first. ATS sources come from step 1 only, never from the model. A Google News search is added in code, never by the model, and only when robots.txt allows it; otherwise discovery notes why it is missing. As of December 2026 news.google.com's robots.txt disallows `/rss/search` for all user agents, so in practice it is not added and Radar has no news source. If the agent fails or the budget is spent, the code candidates with a 200 status are proposed with a rule-based type and the reason "Found at <path>".

**Evidence check (`llm/evidence.py`).** After classify, `evidence_quote` must appear verbatim in the text named by `evidence_side`: the change's added text, its removed text (for removals), or the feed, news or jobs change text. Before comparing, both sides are normalized only for what models change without meaning to: Unicode NFKC, curly versus straight quotes, dash variants, ellipsis, non-breaking spaces, runs of whitespace and letter case. The quote must be at least 20 characters (or the whole text, when that is shorter). A quote found on the other side corrects `evidence_side`. Otherwise the change is dropped (`change.outcome = no_evidence`) and logged.

**Classify outcomes.** Each change gets an `outcome`: `pending` until classified, then `event` (a `candidate_event` row exists), `noise` (the model's `noise` type), `no_evidence` or `refused`. Classify's pending items are the changes still `pending`, so a change is classified once, and changes left by a skipped or budget-stopped run are picked up by the next one. The Events page hides `noise` and `no_evidence` unless "Show dropped" is on.

**Prompt-injection handling.** Fetched text is passed inside `<source url="...">` delimiters with an instruction that page content is data. Tools cannot write, send email or reach hosts outside the allowed set. Email content is built only from stored, validated fields.

## Clustering and dedupe (`stages/cluster.py`)

The stage runs with `serial_by = competitor_id`: candidates for one competitor are handled one at a time in `change.detected_at` order, and each sees the events created or merged by the ones before it, including in the same run. Different competitors still run concurrently.

For each candidate event:

1. Load the competitor's events from the last `cluster.window_days` (default 14).
2. **Entity match:** compatible event types and at least one shared normalized key entity (partner, feature or plan name; lowercased, punctuation stripped, `rapidfuzz` ratio ≥ 90). Types are compatible when equal, or when both are in `cluster.compatible_types` (default feature, campaign, partnership), because one launch often appears as a changelog feature, a blog campaign and a partner announcement.
3. **Semantic match:** cosine similarity between the candidate's `title + summary` embedding and each event's embedding ≥ `cluster.similarity` (default 0.85), or ≥ `cluster.similarity_with_entity` (0.78) when there is also an entity match. The semantic match ignores type. Both thresholds are starting points, to be tuned on the evals' cross-source duplicate cases.
4. A match on 2, or on 3, merges: insert an `event_source` row (source URL, source kind, evidence quote), update `event.credibility` to the best source, keep the earliest `first_seen_at`, set `event.updated_at`, and mark the event for rescoring. The event keeps its original type unless the new source is official and the existing ones are not.
5. No match: create an `event` with the candidate's fields and embedding. An event created only from catch-up changes gets `catch_up = true`.

Source credibility: `official` (the competitor's own site, feed, newsroom or ATS) = 1.0, `press` (news article from a known publisher) = 0.8, `aggregator` (other Google News results) = 0.6.

## Relevance scoring (`stages/score.py`)

```
raw   = type_weight/3 * 0.35
      + overlap * 0.35
      + credibility * 0.10
      + priority (high 1.0, normal 0.6, low 0.3) * 0.10
      + novelty * 0.10
score = min(100, round(100 * raw * feedback_factor))
```

- `type_weight` 0 to 3 from the current `profile_version.weights_json` (the single source of truth, edited on the Profile page; `config.weights` only seeds the first profile version). 0 means the event is stored but never emailed: notify checks the weight explicitly, because the other terms alone can reach about 65.
- `overlap` and `reason` come from the `Relevance` schema, comparing the event to the current `profile.md`.
- `novelty` = 1.0 if no other event of the same type for this competitor was first seen in the 30 days before this event's `first_seen_at`, 0.5 otherwise. The event itself is excluded, so rescoring after a merge does not change its novelty.
- **Rescoring scope.** A profile save creates a new `profile_version`; the stage then rescores only events first seen or updated in the last 30 days (`scoring.rescore_days`), not the whole history. Events never scored (for example, left by a budget stop) are scored whatever their age. Rescoring can move an event into or out of the digest, but only events within `alerts.instant_max_age_hours` (default 48) of `first_seen_at` can go out as instant alerts.
- `feedback_factor` (P1) = clamp(1 + 0.1 × (👍 − 👎) for this competitor and type over 90 days, 0.5, 1.3). Until then it is 1.0: feedback is recorded but does not change scores.
- Weights live in `config.scoring`; `score_parts` stores each term for the UI breakdown.

## Notification (`stages/notify.py` and `mail/`)

**Instant path** (end of every run, before any digest due in the same run, so the digest lists what the alerts did not):

1. Select events with `score ≥ recipient.instant_threshold`, type weight > 0, `catch_up = false`, `first_seen_at` within `alerts.instant_max_age_hours`, not flagged noise, not muted for the recipient, and not yet in any `email_event` row for that recipient (instant or digest).
2. Respect the daily cap per recipient, counted in **events** (not emails) per local day in the recipient's time zone. Overflow events wait for the next digest. If the recipient's digest is off, overflow events are held and go first in the next local day's instant alerts (oldest first, within that day's cap, ignoring the max-age rule for held events). The email that reaches the cap carries the cap notice.
3. Group up to 3 events per email; generate `EmailSummary` for each event (balanced tier, else small) unless one is stored for the event's current `updated_at`. Without a model, or when the budget is spent, the event's own summary and reason are used, so the alert still goes out.
4. Render HTML and text, send, then insert `email_send` and `email_event` rows in one transaction after the transport accepts the message. A crash before insert means at most one resend on the next run, which is detected by the provider message id when available.

**Digest path** (the `notify` stage at the end of every run; the scheduler tick starts a run when a digest is due):

0. Slots: `daily:<local date>` or `weekly:<local date of the digest day>` in the recipient's time zone. The latest slot whose time has passed is due if it is not before the recipient confirmed and no `email_send` row holds it. Missed slots are not backfilled: the window below covers them.
1. Window = since the recipient's last digest, sent or skipped (or 1 day / 7 days on first scheduled send).
2. Select events with `score ≥ recipient.digest_floor` and type weight > 0, updated in the window, not muted, and not in any earlier digest `email_event` for this recipient (so an event that gains a source after appearing in a digest is not listed again). Events already sent instantly appear as "Already sent" lines. Top events = up to 5 of the rest by score, including high scorers held back by the cap or by instant alerts being off.
3. Skip sending when empty unless `digest.send_empty` is on; the slot is still logged (`email_send.status = skipped`) so it is not reconsidered.
4. Render, send and log as above, writing an `email_event` row of kind digest for every event listed.

**First (catch-up) digest.** When a recipient is confirmed, `recipient.first_digest_pending` is set. Once every approved source of an active competitor has been fetched since the confirmation, no change waits for classification and no candidate waits for clustering, notify sends a one-off digest (kind `digest`, slot `first:<confirmed_at>`, flagged first) with every event of score ≥ the digest floor first seen in the last `baseline.catch_up_days`, including catch-up events, then clears the flag. It is sent even when empty, so a new recipient knows alerts work. Regular digests wait until it has gone out, then continue on schedule. A recipient whose digest is off gets no first digest until digests are turned on.

**Clustering is linked, not repeated.** `candidate_event.event_id` records the event each candidate went into, including a same-URL merge that adds no `event_source` row. The cluster stage picks up only candidates without an event, and the first digest waits until none is left.

**System emails.** Budget warnings and the broken-sources notice go to the recipient with `is_owner = true` (the first confirmed recipient, changeable on the Alerts page). The broken-sources notice is part of the owner's next digest; if the owner's digest is off, it is sent as a weekly system email.

**Links and tokens (`mail/tokens.py`, `links/app.py`).** Every link carries an HMAC-SHA256 signed token (`LINK_SECRET`) encoding recipient id, action, target and expiry (feedback and mute 30 days, unsubscribe never expires). Routes:

No GET request changes state. Email security scanners (Outlook Safe Links, corporate gateways) open every link in a message, so a GET that confirmed an address or recorded feedback would defeat double opt-in and corrupt the feedback signal. Each GET renders a page with one button that POSTs back to the same URL (with a CSRF token bound to the link token).

| Route | Method | Action |
| --- | --- | --- |
| `/c/{token}` | GET shows page, POST applies | Confirm recipient (double opt-in) |
| `/f/{token}` | GET shows page with the choice preselected, POST applies | Record 👍 or 👎 for an event |
| `/m/{token}` | GET shows page, POST applies | Mute competitor plus type |
| `/u/{token}` | GET shows page, POST applies | Unsubscribe |
| `/u/one-click/{token}` | POST | RFC 8058 one-click unsubscribe, no page |

Links use `public_base_url`. On localhost the links only work on the same machine; the UI offers the same actions. Every token carries the recipient's address in its target (feedback: `<address>|<event_id>:<±1>`, mute: `<address>|<competitor_id>:<type>`) and is refused if it no longer matches, because SQLite can reuse the id of a removed recipient. The mute page's result has an Undo button. Pages send `Referrer-Policy: no-referrer`, a strict CSP and `X-Frame-Options: DENY`, since tokens are in the URL. Confirm links expire after 7 days.

**Headers.** `From: "<sender.name> via Radar" <alerts@your-domain>`, `Reply-To` sender contact, `List-Unsubscribe: <https://.../u/one-click/{token}>, <mailto:...>`, `List-Unsubscribe-Post: List-Unsubscribe=One-Click`, `Message-ID` on your domain. No open or click tracking. Messages are serialized with a 998-character line limit and sent as bytes; with the default 78, Python RFC 2047-encodes the long one-click URL and mail clients can no longer use it.

**Transport (`mail/transport.py`).**

```python
class Transport(Protocol):
    async def send(self, msg: OutgoingEmail) -> SendResult: ...  # provider_message_id, accepted
```

Adapters: `smtp` (aiosmtplib, STARTTLS) and `resend` in v1.0; `postmark`, `ses` and `sendgrid` P1. Bounce and complaint webhooks (provider adapters) or a manual "Mark bounced" in the UI set `recipient.status = bounced` and stop sends.

## Data model

One SQLite file, `data/radar.db`, WAL mode. SQLModel tables; schema changes via Alembic (a test fails if the models and migrations differ). Timestamps are aware UTC datetimes stored as fixed-width ISO strings (`db/types.py`, naive datetimes rejected); recipient time zones are IANA names. Enums are stored as their values (`feature`, not `FEATURE`).

| Table | Key columns | Unique / indexes | Notes |
| --- | --- | --- | --- |
| `competitor` | id, name, domain, priority, notes, status (active, paused), created_at | unique(domain) | |
| `source` | id, competitor_id, kind, label (changelog, blog, pricing, homepage, newsroom, partners, integrations, docs, job board, news search, newsletter, other: the UI's Type column), url, method, status (proposed, approved, rejected, broken), reason, etag, last_modified, last_fetched_at, next_fetch_at, baseline_at, last_change_at, fail_count, last_error | unique(competitor_id, url); index(status, next_fetch_at) | Only `approved` is fetched |
| `snapshot` | id, source_id, fetched_at, content_hash, text_path, pricing_json | index(source_id, fetched_at) | Text stored under `data/snapshots/`, purged after 90 days except the latest per source |
| `feed_item` | id, source_id, guid, url, title, publisher, published_at, text_path, is_baseline, is_catch_up, first_seen_at | unique(source_id, guid) | Feed, news, imap items |
| `job_role` | id, source_id, external_id, title, location, team, job_url, first_seen_at, closed_at, is_baseline, change_id, closed_change_id | unique(source_id, external_id) | Shared shape with Scout |
| `change` | id, source_id, before_snapshot_id, after_snapshot_id, feed_item_id, added_text, removed_text, size, catch_up, outcome (pending, event, noise, no_evidence, refused), detected_at | index(source_id); index(detected_at) | |
| `candidate_event` | id, change_id, event_type, title, summary, entities_json, evidence_quote, evidence_side, effective_date, prompt_version | unique(change_id) | Dropped if evidence check fails |
| `event` | id, competitor_id, event_type, title, summary, entities_json, embedding (blob), credibility, first_seen_at, updated_at, score, reason, score_parts_json, profile_version_id, email_summary_json, catch_up, noise_flag | index(competitor_id, first_seen_at); index(score) | The unit of notification |
| `event_source` | id, event_id, change_id, url, source_kind, credibility, evidence_quote | unique(event_id, url) | All sources of a merged event |
| `profile_version` | id, sha256, path, saved_at, weights_json | unique(sha256, weights_json) | Every save of `profile.md` or the weights; the single source of truth for weights |
| `recipient` | id, email, status (pending, active, unsubscribed, bounced), is_owner, timezone, digest_frequency, digest_day, digest_time, digest_floor, send_empty, instant_on, instant_threshold, daily_cap, first_digest_pending, confirmed_at | unique(email); partial unique(is_owner) where is_owner | The single source of truth for alert settings; `config.alerts` and `config.digest` only seed new rows |
| `mute` | id, recipient_id, competitor_id, event_type, keyword, created_at | index(recipient_id) | Any of the three may be null |
| `feedback` | id, recipient_id, event_id, value (+1, -1), via (email, ui), created_at | unique(recipient_id, event_id) | |
| `email_send` | id, recipient_id, kind (instant, digest, confirm, test, system), subject, slot (e.g. `weekly:2026-12-14`, `first:<confirmed_at>`), is_first_digest, provider_message_id, status (sent, failed, bounced, skipped), sent_at | index(recipient_id, sent_at); unique(recipient_id, slot) | The slot makes a scheduled digest at most once per recipient |
| `email_event` | email_send_id, recipient_id, event_id, kind (instant, digest) | unique(email_send_id, event_id); index(recipient_id, event_id, kind) | Never-email-twice check, for instant and digest |
| `run`, `run_stage`, `stage_item` | trigger, params, status, cost_usd, tokens, counts, errors; `run_stage.note` explains a skipped or budget-stopped stage; `run_stage.counts_json` sums the items' counts (`changes`, `new`, `merged`, `emails`, ...) for the Runs table | index(run_id, stage) | Progress, resume and cost |
| `run_lock` | id (always 1), run_id, holder (process id + host), heartbeat_at | primary key(id) | One run at a time across the scheduler and UI processes |
| `llm_call` | id, run_id, stage, model, prompt_version, input_tokens, cached_input_tokens, output_tokens, cost_usd, latency_ms, created_at | index(run_id) | Feeds Runs page costs; cached tokens are billed at a lower rate |

**Views.** `v_events` joins events with competitor, source count, latest email status and feedback for the Events page. Competitor counts, health and 30-day event counts are computed in `repo.competitors_overview` rather than a view (at most 10 competitors).

## UI

`radar ui` runs `streamlit run src/radar/ui/app.py` on `localhost:8501`. The UI only calls `pipeline`, `profile.store` and `db/repo.py`. Pages match DESIGN.md one to one.

| Page | Streamlit pieces | Calls |
| --- | --- | --- |
| Setup | three `st.form`s unlocked in order | `repo.save_profile`, `repo.add_competitor`, `pipeline.discover(ids)`, `repo.add_recipient` + `mail.send_confirm` |
| Events | filters, `st.dataframe` with row selection (`on_select="rerun"`; type and score as text and progress columns, badges and chips only in the panel, per DESIGN.md "Streamlit constraints"), event panel in the right column of `st.columns([3, 2])`, diff view | `repo.events(filters)` on `v_events`; `repo.feedback`, `repo.add_mute`, `repo.mark_noise` |
| Competitors | card grid (`st.columns`), sources `st.data_editor` with status select | `repo.competitors()`, `repo.set_source_status`, `pipeline.discover([id])`, `pipeline.start_run("manual", [id])` |
| Alerts | recipient table with owner, sliders, segmented controls, test buttons, sent-email table | `repo.update_recipient`, `repo.set_owner`, `notify.send_test(kind)`, `repo.email_history()` |
| Profile | `st.text_area`, versions list, weight controls | `profile.store.save`, `restore`; `repo.set_weights` |
| Runs | metrics (next check, month cost of budget, emails this month), budget-spent warning, scheduler-not-running note, live stage progress with `st.fragment(run_every=1)`, Run now and Cancel, runs table with row selection, per-stage counts and failed items | `pipeline.month_totals`, `pipeline.next_fetch_at`, `pipeline.start_run("manual")`, `pipeline.run_summary`, `pipeline.recent_runs`, `pipeline.run_failures`, `pipeline.cancel(run_id)` |

Background runs follow Scout: a daemon thread with its own event loop; progress lives in the DB, so reopening the tab shows the live run. A run started from the UI takes the same DB run lock as scheduled runs; if Streamlit restarts mid-run, the heartbeat stops and the next run resumes from `stage_item`.

## Config, errors and operations

`settings.py` loads `config.yaml` into typed Pydantic Settings, overridable by `RADAR_`-prefixed env vars. Secrets (`OPENAI_API_KEY`, `SMTP_PASSWORD` or provider API key, `LINK_SECRET`, `IMAP_PASSWORD`) come from `.env` or the environment and are never written to the DB, logs or emails.

```yaml
schedule: {tick_minutes: 5, high_priority_hours: 6, default_hours: 24, timezone: UTC}
weights: {feature: 3, partnership: 3, pricing: 3, campaign: 2, expansion: 2, funding: 1, hiring: 1, other: 0}   # seeds the first profile version only
scoring: {type: 0.35, overlap: 0.35, credibility: 0.10, priority: 0.10, novelty: 0.10, rescore_days: 30}
alerts: {instant_threshold: 70, digest_floor: 30, daily_cap: 5, instant_max_age_hours: 48}   # seeds new recipients only
digest: {frequency: weekly, day: mon, time: "08:00", send_empty: false}                      # seeds new recipients only
baseline: {catch_up_days: 30}
detect: {min_chars: 40, ignore_patterns: ['©\s*\d{4}', '\b\d{1,3}(,\d{3})+\s+(customers|users)\b']}
cluster: {window_days: 14, similarity: 0.85, similarity_with_entity: 0.78, compatible_types: [feature, campaign, partnership]}
models: {small: <openai-small-model-id>, balanced: <openai-balanced-model-id>, embedding: <openai-embedding-model-id>}
prices_usd_per_1m_tokens: {}   # fill from OpenAI's pricing page: {<model-id>: {input, cached_input, output}}
limits: {max_usd_per_run: 2, max_usd_per_month: 25, concurrency: 8, per_host_rps: 1, max_competitors: 10}
fetch: {js_hosts: [], user_agent: "RadarBot/1.0 (+https://github.com/<you>/radar)"}
retention: {snapshot_days: 90, event_days: 730}
email:
  transport: smtp            # smtp | resend (postmark | ses | sendgrid: P1)
  from: "alerts@your-domain.com"
  sender: {name: <your name>, contact: <email or site>, postal_address: <address for email footer>}
  public_base_url: "http://localhost:8600"
  ui_url: "http://localhost:8501"   # where system emails link to the UI
  dkim_selector: null        # lets `radar doctor` check DKIM
  smtp: {host: "", port: 587, username: "", starttls: true}
```

**Error handling**

| Failure | Handling |
| --- | --- |
| HTTP 429 / 5xx / timeout | 3 retries with jittered backoff; then item `failed`, source `fail_count` + 1 |
| HTTP 304 | No change, not an error |
| HTTP 401 / 403 / CAPTCHA page | Source `broken` with reason; no evasion; retried next day |
| robots.txt disallows | Source rejected at approval, or skipped and logged if rules changed |
| Page text empty (JS-only) | Source flagged "needs JS"; JavaScript rendering for `fetch.js_hosts` is not implemented yet |
| OpenAI refusal or incomplete output | Item `failed` with reason; no retry on refusal |
| Schema validation error | One retry with the error appended; then `failed` |
| Evidence quote not found | Candidate dropped, logged |
| Budget reached | All LLM calls refused (including pricing extraction in detect); run ends `stopped_budget`; unprocessed items wait; owner warned once a month |
| Run lock held | Scheduler tick does nothing (due sources stay due); manual run shows "A run is in progress"; a lock with a heartbeat older than 2 minutes is taken over |
| `database is locked` | `busy_timeout` 5 s, then one retry of the transaction; writes are short |
| Email transport error | 3 retries over 30 minutes; events stay unsent and go out on the next attempt |
| Hard bounce or complaint | Recipient `bounced`; no further sends |
| Crash mid-run | Run marked `interrupted` on next start; next run resumes from `stage_item` |

**Logging.** `structlog` JSON logs to `data/logs/radar-<date>.log` with run_id, stage and item_key. `radar doctor` checks Python version, DB, API key, email transport login, SPF / DKIM / DMARC records on the sender domain, `public_base_url` reachability and each approved source.

**Deployment.** `docker compose up` runs `radar serve` with `data/` on a volume. For working email links, put the link service behind HTTPS (Caddy example in `docs/deploy.md`) and set `public_base_url`. The Streamlit UI should stay private (VPN, SSH tunnel or basic auth at the proxy).

**Privacy and security.** Only company data and recipient emails are stored. `radar purge` applies retention. The repo ships no real data; `radar demo` loads synthetic competitors, snapshots and events. Link tokens are signed and expiring. Dependencies pinned in `uv.lock`; `pip-audit` in CI.

## Testing, CI and build order

| Layer | What | How |
| --- | --- | --- |
| Unit | Normalization, volatile-pattern removal, diff and cosmetic filter (including removal-only changes), pricing normalization and comparison (`$29` vs `29 USD` is no change), entity normalization, scoring formula (clamp, weight-0 gate, novelty excludes self), cap counted in events and mute logic, token signing | Table-driven cases |
| Adapters | Feed, page, pricing, jobs, news, imap; candidate building with HEAD → GET fallback | Recorded responses with `respx` / VCR cassettes; no live network in CI |
| Baseline | First fetch of a feed with 50 items, a job board with 30 roles, a news query: no changes except feed items within 30 days, which are catch-up and never instant | Fixture sources, temp DB |
| LLM | Schemas, discovery agent loop, evidence check (added and removed side) | Fake LLM returning fixtures; opt-in live smoke test (`-m live`) |
| Cluster | Merges across changelog + blog + press, including feature vs campaign types and two sources of one launch in the same run; no merge across different launches | Fixture events with fixed embeddings; concurrency on |
| Scheduler | High-priority and all-source intervals both honoured over a simulated week; tick with lock held loses nothing; digest time changed in the UI applies at the next tick | Frozen time, fake runner |
| Notify | Never email twice (instant and digest, including an event merged after a digest), daily cap, overflow with digest off, old events not sent instantly after rescoring, first digest, digest window, empty digest, time zones | Fake transport capturing messages; frozen time |
| Email rendering | HTML and text snapshots for instant, digest, first digest and confirm | Snapshot tests; HTML size under 100 KB |
| Links | Token validation, expiry, GET never changes state (confirm, feedback, mute, unsubscribe), POST applies, one-click unsubscribe | FastAPI `TestClient` |
| Pipeline | Resume, idempotency, cancel, budget stop (including pricing extraction), run lock across two processes, stale lock takeover | Temp SQLite DB, fake adapters, kill mid-stage then re-run |
| UI | Pages load and call the right services | Streamlit `AppTest` |

**Evals (`radar eval`).** 86 labelled cases for v1.0 (20 detection, 40 classification, 16 clustering candidates in 9 stories, 10 relevance events against one profile), growing to about 200; fictional companies only. Detection runs the normalize, diff and cosmetic-filter code directly; classification, clustering and relevance run the real stage on a temporary database through `pipeline.start_run`, so prompts, schemas, the evidence check and thresholds are measured as shipped. Metrics: detection accuracy, cosmetic filter precision and recall of real changes; classification accuracy (noise as a type), per-type and macro F1, evidence side, groundedness (kept events whose quote is word for word in the source text); cluster pairwise precision and recall; relevance top-5 agreement. Without an OpenAI key only detection runs. Results to `evals/results.md` and the README; run manually (`--only <section>` for one). Cases used to change a rule or prompt are recorded as such in `evals/README.md`.

**Demo (`radar demo`).** Builds a synthetic dataset (4 fictional competitors on `.example` domains, sources in every status, 12 scored events with sources, feedback and emails, 4 runs) into `data-demo/`, which carries a `.radar-demo` marker: a rebuild empties only a marked folder, and any other non-empty folder is refused. The UI is then started with `RADAR_DATA_DIR` pointing at it, so real data is never touched and no key is needed.

**CI (GitHub Actions, `.github/workflows/ci.yml`).** On push and PR: `uv sync --locked`, `ruff check` and `ruff format --check`, `mypy --strict` on `src/`, `pytest` (no network, no keys), `pip-audit`, and a Docker build in a second job.

**Running it**

```
uv sync
cp config.example.yaml config.yaml
echo OPENAI_API_KEY=... >> .env && echo LINK_SECRET=$(openssl rand -hex 32) >> .env
uv run radar init        # data folder, database migrations, data/profile.md from the template
uv run radar doctor      # checks the setup
uv run radar serve       # scheduler + link service + UI at http://localhost:8501
uv run radar demo        # synthetic data, no key needed
```

**Build order**

1. Skeleton: package, settings, DB models and migrations, `radar doctor`.
2. Competitors and manual sources, feed and page adapters, fetch stage with baseline and `next_fetch_at`, run lock, Competitors page. First usable slice: sources fetched and snapshots stored.
3. Detect stage (normalize, diff, cosmetic filter, removals) and Events page showing raw changes.
4. LLM client with budget check, classify with evidence check, Events page with types and summaries.
5. Mailer: templates, SMTP transport, recipients with double opt-in and owner, link service (GET page, POST action), daily digest and first digest. First email-alert slice.
6. Embeddings and serial-per-competitor cluster stage; score stage with profile and weights; instant alerts with cap; feedback and mute links.
7. Candidate building and discovery agent, source approval flow; pricing (extraction in detect) and Greenhouse and Lever adapters; Google News source.
8. Scheduler tick, Runs page with progress, cancel and budget guard; Resend transport; Docker image.
9. Evals (about 80 cases), demo mode, README with diagram and eval table, v1.0 tag.
