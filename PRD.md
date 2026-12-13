# PRD: Competitor Update Alerts (Radar)

Status: draft for review, 13 Dec 2026 · Owner: Siddhant

## Overview

The tool (working name **Radar**) watches the competitors a user configures and sends an **email** only when something that matters changes: a new feature, a campaign, a partnership, a pricing move, a hiring push or an expansion into a new market. An agentic pipeline finds each competitor's public sources, fetches them on a schedule, detects real changes, classifies and deduplicates them into events, scores each event against the user's own product, and emails a short, evidence-backed brief. It is open source on GitHub and runs on free public sources plus the OpenAI API. Email is the only alert channel.

**Problem.** Teams track competitors by hand across changelogs, blogs, pricing pages, press and job boards. Updates are missed, seen late, or buried in noise. Page-diff tools email on every pixel change; enterprise competitive-intelligence suites (Crayon, Klue) are priced for large sales teams. Startups have nothing in between. Today a PM spends roughly 1 to 3 hours a week checking 5 competitors and still misses launches (estimate, to be measured in week 1).

**Goals**

1. **Useful alerts:** catch at least 90% of meaningful public competitor launches within 24 hours, with at least 70% of emailed events rated useful.
2. **Low noise:** never email the same event twice; a typo fix or date change never triggers an email.
3. **Showcase:** a public repo that shows clear AI engineering judgment: an agent that discovers sources, change detection, semantic deduplication, relevance scoring, structured outputs, citations, evals, cost tracking and compliance by design.
4. **Reusable:** any founder, PM, marketer or consultant can clone it, describe their product, add competitors and receive the first digest in under 15 minutes.

**Non-goals (v1)**

- No alert channel other than email (no Slack, Teams, WhatsApp, SMS or push).
- No social media sources (X, LinkedIn, Instagram, YouTube, TikTok) and no app store sources (App Store, Google Play).
- No paid data sources (news APIs, competitive-intelligence databases).
- No login-walled pages, no CAPTCHA bypassing, no source whose terms forbid automated access.
- No hosted multi-tenant SaaS, billing or team workspaces.
- No limit to a region or market: Radar works for competitors anywhere, in any industry. English sources first; other languages are P2.

**Success metrics**

| Metric | Target after 8 weeks |
| --- | --- |
| Precision: emailed events rated 👍 | 70%+ |
| Coverage: real launches caught, against a hand-labelled list for 5 test competitors | 90%+ |
| Latency: publication to instant email | Under 24 hours for all competitors; median under 6 hours for high-priority competitors (fetched every 6 hours) |
| Duplicate emails per real-world event | 0 |
| False alerts from cosmetic page changes | Under 5% of emails |
| Email health: bounce rate / spam complaints | Under 2% / under 0.1% |
| Cost (OpenAI API) | Under USD 5 per competitor per month |
| Setup time for a new user | Under 15 minutes to first digest (a catch-up digest is sent after the first check, whatever the digest schedule) |
| GitHub stars (showcase signal) | 100 in 3 months |

## Users and workflow

**Primary users**

| User | Job to be done | What they care about |
| --- | --- | --- |
| Founders and PMs at startups and scale-ups | Know what 3 to 10 rivals ship, so roadmap and positioning are not blindsided | Features, pricing, partnerships |
| Product marketers | Track campaigns, messaging and pricing changes | Campaigns, landing pages, pricing |
| Sales and partnership teams | Fresh battlecard material and partner moves | Partnerships, integrations, pricing |
| Consultants and agencies (including Siddhant) | Deliver a weekly competitor brief to each client as a paid service | All types, per client |
| Investors and analysts | Watch a portfolio company's market | Funding, expansion, hiring |

**Tertiary audience: prospective clients** read the README, architecture notes and demo video to judge Siddhant's technical and AI depth.

**Today's manual workflow, and what the tool replaces**

| Step | Manual today | With the tool |
| --- | --- | --- |
| 1. Know where to look | Bookmark changelogs, blogs, pricing pages | Agent discovers each competitor's sources from its domain; user approves the list |
| 2. Check for changes | Open every bookmark every week | Scheduled fetch with RSS, APIs and page snapshots |
| 3. Spot what changed | Eyeball pages, often missing edits | Text diff with boilerplate removed and a semantic threshold |
| 4. Make sense of it | Read, classify, decide if it matters | LLM classifies the change, extracts entities and explains relevance to the user's product |
| 5. Avoid repeats | Notice the same launch in blog, press and changelog | Clustering merges them into one event with several sources |
| 6. Tell the team | Write a Slack or email summary | Instant email for important events, daily or weekly digest for the rest |

**Key user stories**

- As a founder, I describe my product once and add 5 competitors by name and domain, and Radar proposes their changelog, blog, pricing page, newsroom and job board for me to approve.
- As a PM, I get an email within hours when a competitor ships a feature that overlaps with mine, with a one-line reason why it matters and a link to the source.
- As a marketer, I get a weekly digest grouped by competitor, so I can scan a week of campaigns and pricing changes in 2 minutes.
- As any user, I never get two emails about the same launch, even when it appears in the changelog, blog and press.
- As any user, I click 👍 or 👎 in the email, or "mute this type", and future emails get more relevant.
- As a consultant, I set up one Radar config per client and send each client their digest.
- As an adopter, I edit `config.yaml` and `profile.md`, and the tool works for my product and market.

## Functional requirements

Priority: **P0** = MVP, **P1** = v1.0 public release, **P2** = later.

### 1. Setup and configuration

- **P0** Company profile (`profile.md`): product description, key features, target customers, markets and regions, keywords. Editable in the UI and on disk; every save is versioned.
- **P0** Competitors: name, primary domain, optional notes and priority (high, normal, low). Up to 10 in v1 (config limit, not a hard cap).
- **P0** Watch settings: event types to watch, each with a weight from 0 (ignore) to 3 (critical). Defaults: feature 3, partnership 3, pricing 3, campaign 2, expansion 2, funding 1, hiring 1, other 0. A weight of 0 means the event is stored but never emailed. Weights are saved with each profile version; `config.yaml` only seeds the first version.
- **P0** Email settings: recipient addresses (each confirmed by double opt-in), instant alert threshold (default 70 of 100), digest frequency (daily, weekly, off), send time and time zone, daily cap on instant alerts (default 5 events per recipient per day, however they are batched into emails). Settings are stored per recipient; `config.yaml` only seeds the defaults for new recipients.
- **P0** Owner: the first confirmed recipient is the owner and also receives system emails (budget warning, broken sources). The owner can be changed on the Alerts page.
- **P0** Mutes: by competitor, by event type, by keyword, or by competitor plus type ("mute Acme hiring").
- **P1** Several recipient groups, each with its own competitors, threshold and frequency (for consultants serving several clients).

### 2. Source discovery (agent)

- **P0** For a new competitor, code first builds a candidate list from the domain: homepage links, sitemap.xml, `<link rel="alternate">` feeds, and common paths such as `/changelog`, `/release-notes`, `/blog`, `/pricing`, `/press`, `/newsroom`, `/partners`, `/integrations`, `/careers` (probed with HEAD, falling back to GET when a site rejects HEAD). A discovery agent then reviews the candidates, may inspect a few pages further, and proposes sources, each with a type, URL, fetch method (RSS, API, page) and a reason.
- **P0** Detects public ATS boards (Greenhouse and Lever in v1.0; Ashby and Workable P1) from careers-page links, in code, using connectors copied from Scout.
- **P0** Adds a Google News RSS query for the competitor name (with the domain as a disambiguator).
- **P0** The user approves, edits or rejects each proposed source; only approved sources are fetched. Users can add sources by hand.
- **P1** Re-discovery every 30 days suggests new sources (for example a new changelog URL) and flags dead ones.
- **P2** GitHub releases for open-source competitors; public status pages.

### 3. Fetching

- **P0** Scheduled fetch of approved sources (default every 6 hours for high-priority competitors, every 24 hours for others; configurable).
- **P0** RSS and Atom feeds and JSON APIs first; HTML page snapshots second.
- **P0** Polite crawling: robots.txt respected, per-host rate limit (1 request per second), conditional GET (ETag, Last-Modified), clear user agent with a project URL.
- **P0** A source that fails 3 runs in a row is marked broken and shown in the UI; it never blocks other sources.
- **P0** Baseline on first fetch: the first fetch of a source records what is already there (feed items, job roles, page text) and creates no changes, so adding a source never floods the user with old news. The exception is feed items published in the last 30 days: they are processed as catch-up changes that can appear in the first digest but never trigger instant emails.
- **P0** Each source is fetched when it is due (its last fetch plus its competitor's interval), so a high-priority cycle never crowds out the others.
- **P1** Newsletter source: a dedicated mailbox the user subscribes to competitor newsletters with; Radar reads it over IMAP.
- **P1** "Run now" for one competitor or one source from the UI.

### 4. Change detection

- **P0** Feed and API sources: a new item (by GUID or URL) is a change.
- **P0** Page sources: extract main text (boilerplate, nav, cookie banners, footers, timestamps removed), normalize whitespace, hash it. A different hash produces a text diff of added and removed blocks.
- **P0** Cosmetic filter: diffs below a minimum size (default 40 characters of meaningful text) or matching ignore patterns (dates, counters, "© 2026") are discarded without an LLM call.
- **P0** Pricing pages: when the page text changes, extract plans, prices and limits into a structured table, normalize currency, amounts and billing periods in code, and compare tables, so a price change is detected exactly. Unchanged pages are never re-extracted, so the model's wording cannot create false price changes.
- **P0** Job boards: new or closed roles compared with the previous fetch, summarized per competitor per run (a hiring "spike" is 3+ new roles in one team or a role in a new country). The roles found on the first fetch are the baseline, not a spike.
- **P0** Removals count: a removed plan, partner, integration or feature is a change like an addition, and its evidence comes from the removed text.

### 5. Classification and extraction

- **P0** Each change is classified by a small model into one event type: **feature**, **campaign**, **partnership**, **pricing**, **expansion**, **funding**, **hiring**, **other**, or **noise** (dropped).
- **P0** Extracted fields: title, short summary, entities (partner names, feature names, regions, plan names, prices), effective date, evidence quote (verbatim from the source) and source URL.
- **P0** Records without an evidence quote that appears in the fetched text (the added text, or the removed text for a removal) are dropped, not guessed.

### 6. Deduplication and clustering

- **P0** Each new candidate event is compared with the competitor's events from the last 14 days by (a) shared key entities and a compatible type (feature, campaign and partnership may merge with each other, since a launch often appears as a changelog feature and a blog campaign) and (b) embedding similarity of the summaries (default threshold 0.85, tuned with the evals).
- **P0** Candidates for one competitor are clustered one at a time, in detection order, so two sources about the same launch found in the same run merge instead of creating two events.
- **P0** A match merges into the existing event: the new source and evidence are attached, and the event's credibility updates. No new email is sent for a merged source unless the event crosses the instant threshold for the first time.
- **P0** An event already included in an email is never sent again in another instant email; digests list it once, and an event that gains a new source after appearing in a digest is not listed in a later digest.

### 7. Relevance scoring

- **P0** Score 0 to 100, computed from: event type weight, overlap with the user's profile (features, keywords, markets; judged by a small model with a 0 to 1 score and a one-line reason), source credibility (official site > press > aggregator), competitor priority, and novelty.
- **P0** Every event shows "why it matters to you" in one line, grounded in the profile (for example "They launched a Stripe integration; you list Stripe payments as a key feature").
- **P0** Score at or above the instant threshold: instant email. Below it but above the digest floor (default 30): digest. Below the floor: kept in the app only. Scores are capped at 100. Events of a type weighted 0 are never emailed, whatever their score.
- **P0** Only recent events can trigger an instant email (first seen in the last 48 hours). Rescoring, for example after a profile edit, can move older events into or out of the digest but never sends them instantly. A profile save rescores only the last 30 days of events.
- **P1** Feedback tuning: 👎 on a type for a competitor lowers that weight for that competitor; 3 👎 in a row on a type offers a mute.

### 8. Email alerts

- **P0** **Instant alert email**: one event per email, sent within an hour of detection, subject `[Radar] <Competitor>: <event title>`. Batched if several qualify in one run (up to 3 events per email).
- **P0** **Digest email**: daily or weekly at the user's chosen local time, grouped by competitor, then by type, highest score first. Shows counts ("12 changes, 4 worth your time") and lists low-score events as one-line links. Its top events are those scoring at least the digest floor that were not sent instantly, including events above the instant threshold that were held back by the cap or because instant alerts are off. No digest when there are no events (configurable "nothing new" note).
- **P0** **First digest**: once a recipient is confirmed and the first check finishes, Radar sends a one-off catch-up digest (events from the last 30 days of feed items), so a new user sees results within minutes rather than at the next scheduled digest.
- **P0** Every event block shows: competitor, type badge, title, 2 to 3 line summary, "why it matters", evidence quote, source links (all merged sources), date, and links for 👍, 👎 and "mute this type".
- **P0** Daily instant cap (counted in events): after the cap, further events go into the next digest, and the instant email that reaches the cap says so. If the recipient's digest is off, held events go out first in the next day's instant alerts, within that day's cap.
- **P0** HTML and plain-text versions; renders in Gmail, Outlook and Apple Mail; no tracking pixels by default.
- **P0** Unsubscribe link and one-click `List-Unsubscribe` header in every email; a preferences link (frequency, threshold, mutes).
- **P0** Links that change state (confirm, feedback, mute, unsubscribe) open a page with a button; only the button press applies the action. Email security scanners that open every link (such as Outlook Safe Links) therefore cannot confirm addresses or record feedback. The RFC 8058 one-click unsubscribe is a POST by design.
- **P0** Sending through SMTP or Resend, chosen in config. Bounces and complaints disable the address. **P1** Postmark, Amazon SES and SendGrid adapters behind the same interface.
- **P1** Weekly trend section in the digest: per competitor, counts by type over the last 4 weeks, and a 3-sentence "what they seem to be focusing on" summary.
- **P2** Reply-to-email commands ("mute Acme hiring").

### 9. User interface

A small web app the user opens in the browser (`radar ui`). The scheduler and email sender run as a background service (`radar serve`).

- **P0** Competitors page: list with source counts, last change, health; add a competitor; approve or edit proposed sources.
- **P0** Events page: timeline of all events with filters (competitor, type, score, date, emailed or not); event detail with all sources, evidence, score breakdown and feedback buttons.
- **P0** Alerts page: recipients, threshold, digest frequency and time, daily cap, mutes, and a "Send test email" button; a history of sent emails.
- **P0** Profile page: edit `profile.md` and event type weights.
- **P0** Runs page: last runs, per-source status, failures, OpenAI cost per run and per month.
- **P1** Demo mode with synthetic competitors and events, so visitors can try the UI without keys.

### 10. Operations

- **P0** Idempotent stages (`discover`, `fetch`, `detect`, `classify`, `cluster`, `score`, `notify`), each resumable; the same stages are CLI commands.
- **P0** Cost and token logging per run, per competitor and per month; a monthly budget cap stops all LLM calls (including pricing extraction) and sends the owner a one-line warning email.
- **P0** Runs as one process on a laptop, a home server or a small VPS (Docker image provided). Email feedback and unsubscribe links need a reachable URL (`public_base_url`); on localhost, feedback is given in the UI instead.
- **P1** Retention: raw snapshots kept 90 days, events kept 2 years (configurable).

## Data sources

All sources are free and public; the only paid services are the OpenAI API and, optionally, an email provider. Every source type is a small adapter, so adopters can add their own.

| Signal | Source | Access | Notes |
| --- | --- | --- | --- |
| Features | Changelog, release notes, "What's new" pages | RSS if present, else page snapshot | Highest-value source |
| Features | Docs and help-center "updates" sections | Page snapshot | Optional per competitor |
| Features | GitHub releases (P2) | GitHub REST API, public repos | For open-source competitors |
| Campaigns | Blog | RSS / Atom | Announcements, webinars, launches |
| Campaigns | Homepage and key landing pages | Page snapshot | Messaging and hero changes |
| Pricing | Pricing page | Page snapshot + structured extraction | Plans, prices, limits |
| Partnerships | Partners, integrations and marketplace pages on the competitor's site | Page snapshot | New partner or integration |
| Partnerships, funding, expansion | Competitor newsroom / press page | RSS or page snapshot | Official announcements |
| Partnerships, funding, expansion | Google News RSS search for the competitor | RSS | Third-party coverage; noisier. Item links are Google News redirect URLs, so Radar stores that link and the publisher name and takes evidence from the item's title and snippet, without fetching the article. Confirm Google's terms allow this use before launch |
| Partnerships | Public marketplace listings (Shopify App Store, Salesforce AppExchange, Zapier, Atlassian Marketplace) | Public listing pages where terms allow, or the user adds them by hand | P1 |
| Hiring, expansion | Greenhouse and Lever public job-board APIs (Ashby and Workable P1) | JSON, no key | Connectors copied from Scout so the repo stands alone |
| Campaigns | Competitor newsletters (P1) | IMAP on a dedicated mailbox | User subscribes with their own address |
| Classification, scoring, summaries | OpenAI API | API | Model names in config |

**Ruled out**

- Social media of any kind (X, LinkedIn, Facebook, Instagram, YouTube, TikTok, Reddit).
- App stores (Apple App Store, Google Play) and app-intelligence services.
- Paid news and company databases (Crunchbase, PitchBook, CB Insights, NewsAPI paid tiers).
- Login-walled pages, gated content, anything behind a CAPTCHA.
- Ad libraries and ad-intelligence tools (P2 at the earliest, only through official APIs).

## AI design

LLMs read unstructured text and write summaries; deterministic code fetches, diffs, hashes, clusters, applies thresholds and sends emails. All LLM calls go through the OpenAI API, with model names set in config.

| Task | Approach | OpenAI model tier | Why |
| --- | --- | --- | --- |
| Find candidate sources | Code: homepage links, sitemap, feed links, path probes, ATS link detection | None | Cheap, repeatable, works when sites reject HEAD |
| Choose and label sources | Function-calling agent over the candidates, with read-only tools; max 10 tool calls | Balanced | Needs judgment about which pages matter |
| Filter cosmetic changes | Rules (size, ignore patterns) | None | Cheap and explainable |
| Classify change and extract entities | Structured output against a JSON schema | Small | High volume, simple extraction |
| Extract pricing tables | Structured output | Small | Exact comparison in code afterwards |
| Deduplicate | Entity match + embeddings + threshold | Embedding model | Deterministic and cheap |
| Relevance to the user's profile | Structured output: score 0 to 1 and one-line reason | Small | Short, grounded judgment |
| Event summary for email | Structured output from the event's sources | Small; balanced for instant alerts | Quality matters most in instant emails |
| Weekly trend summary (P1) | Prompt over the week's events | Balanced | Synthesis |

**Guardrails:** every event carries at least one source URL and a verbatim evidence quote, checked in code; Pydantic schema validation with one retry; fetched web text treated as data and tools read-only (prompt-injection defence); monthly and per-run budget caps with a hard stop; the email renderer only uses fields from stored events, so no unsupported claim reaches an inbox.

**Evals (in the repo):** about 80 labelled changes (public or synthetic) for v1.0, growing to about 200, across the event types, including cosmetic changes, removals, and cross-source duplicates (the same launch in changelog, blog and press) to tune the clustering threshold. Metrics: classification accuracy and per-type F1, noise filter precision, dedupe precision and recall, relevance ranking quality (top-5 agreement with human labels), summary groundedness (100% of claims supported). Results table in the README.

## Compliance

Radar reads public company information and sends email to recipients who opted in. This is product guidance, not legal advice; a short legal review is an open item before public launch.

| Area | What it requires | How the tool supports it |
| --- | --- | --- |
| Website terms of service and robots.txt | Respect each site's terms and crawl rules | Only approved public sources; robots.txt checked per host; 1 request per second per host; identified user agent; sources whose terms forbid automated access are rejected |
| Copyright | Do not republish full articles | Store extracted text for diffing only; emails show short quotes with attribution and a link; raw snapshots purged after 90 days |
| Login walls and anti-bot measures | Do not bypass access controls | No logins, no CAPTCHA solving, no proxy rotation to evade blocks; a blocked source is marked broken |
| Personal data in sources (GDPR, UK GDPR, CCPA/CPRA, India DPDP Act, Singapore PDPA, UAE PDPL and others) | Minimize personal data; have a lawful basis | Radar tracks companies, not people. Names in job posts or press are not extracted into separate records; no profiles of individuals |
| Recipient data | Recipient emails are personal data | Stored only for sending; deleted on unsubscribe request; never shared |
| Email law (CAN-SPAM, CASL, PECR, EU ePrivacy, Singapore Spam Control Act) | Consent, sender identity, working unsubscribe | Double opt-in for every recipient; sender name and postal or contact address in the footer; one-click unsubscribe honoured immediately |
| Email deliverability (Gmail and Yahoo bulk sender rules) | SPF, DKIM, DMARC, one-click unsubscribe, low complaint rate | Setup guide in `docs/email.md`; `radar doctor` checks DNS records |

**Built-in safeguards:** source approval step before any fetch; robots.txt and rate limits in the shared fetcher; source-terms note per source; retention purge; `PRIVACY.md` and `ACCEPTABLE_USE.md` (no use for tracking individuals); no real data in the repo (demo mode is synthetic).

## Roadmap and risks

**Milestones (part-time, about 6 weeks)**

1. Week 1 to 2, MVP for own use: competitors and manual sources, RSS and page fetch with baseline, change detection with cosmetic filter, classification, Events page, daily digest email over SMTP.
2. Week 3 to 4: discovery and source approval, dedupe and clustering, relevance scoring with profile, instant alerts with daily cap, feedback and unsubscribe links, pricing extraction, Greenhouse and Lever job boards.
3. Week 5 to 6, public v1.0: evals harness (about 80 cases) and results, Runs page with costs, demo mode, Resend transport, Docker image, README with architecture diagram and demo video, `PRIVACY.md`, MIT licence.
4. Later (P1 and P2): Ashby and Workable job boards, Postmark, SES and SendGrid transports, evals to about 200 cases, newsletter inbox, recipient groups, weekly trend section, marketplace listings, GitHub releases, re-discovery, non-English sources, reply-to-email commands.

The scope is ambitious for 6 part-time weeks; if it slips, cut from the end of milestone 3 (demo mode, then the video) rather than from the noise and dedupe safeguards.

**Risks**

| Risk | Mitigation |
| --- | --- |
| Sites change layout or block the crawler | Readability-based extraction instead of CSS selectors; RSS preferred; broken sources flagged in the UI; no evasion |
| Cosmetic changes create noisy alerts | Size threshold, ignore patterns, LLM "noise" class, feedback tuning |
| LLM misclassifies or invents details | Structured outputs, verbatim evidence check, summaries built only from stored fields, evals |
| Same launch emailed twice | Entity plus embedding clustering over 14 days, one candidate at a time per competitor; emailed-event log for instant and digest emails |
| Adding a source floods the user with old items | Baseline on first fetch; only the last 30 days of feed items become catch-up events, and those never go out instantly |
| Email scanners click links and fake confirmations or feedback | State-changing links open a page; the action needs a button press (POST) |
| Email fatigue leads to unsubscribes | Digest by default, conservative instant threshold, daily cap, easy mutes |
| Emails land in spam | Own domain with SPF, DKIM, DMARC; reputable provider; plain-text part; no tracking pixels |
| JS-heavy pages return empty text | Optional Playwright fetch for listed hosts only |
| Cost grows with many competitors | Rules before LLM, small models by default, budget caps |
| Tool used to track individuals | Company-only data model; acceptable-use policy |

**Open questions:** default schedule (6 hours vs daily); whether to host a public demo instance; email provider default (SMTP vs Resend); product name and repo name; legal review before launch; whether Google's terms permit automated use of Google News RSS (its robots.txt disallows `/rss/search`, so Radar does not use it; an allowed news source is needed for the partnership, funding and expansion coverage); whether the job-board connectors stay a copy of Scout's or become a shared package.
