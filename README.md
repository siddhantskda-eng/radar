# Radar

Email alerts when your competitors ship something that matters: a new feature, a pricing
change, a partnership, a campaign, a hiring push or a new market. Radar watches the public
sources you approve, detects real changes, groups duplicates into one event, scores each
event against your own product, and emails a short brief with the evidence.

Radar is self-hosted and open source: one Python process, one SQLite file, your own OpenAI
key, and a monthly spending cap you set.

## Try the demo

No keys or setup needed. This builds a synthetic dataset (fictional competitors on
`.example` domains) in `data-demo/` and opens the web UI on it:

```sh
uv sync
uv run radar demo                # http://localhost:8501
```

## How it works

```mermaid
flowchart LR
  SCH["Scheduler<br/>every 5 minutes"] --> R
  UI["Web UI<br/>Events, Competitors, Alerts, Profile, Runs"] --> R
  R["Pipeline runner<br/>resume, run lock, budget guard"] --> P
  subgraph P [Pipeline]
    direction LR
    S0[Discover] -.on request.-> S1
    S1[Fetch] --> S2[Detect] --> S3[Classify] --> S4[Cluster] --> S5[Score] --> S6[Notify]
  end
  P --> DB[(SQLite)]
  S1 -.-> W[Competitor sites, RSS,<br/>Greenhouse, Lever]
  S3 & S4 & S5 -.-> O[OpenAI API]
  S6 -.-> E[SMTP or Resend]
  LNK["Link service<br/>confirm, feedback, mute, unsubscribe"] --> DB
```

1. **Discover.** Code collects candidate pages from the homepage, sitemap and the usual
   paths (changelog, blog, pricing, newsroom, careers), and checks which feeds and job
   boards work. An agent with read-only tools then picks the sources worth watching and
   gives a reason for each. Code checks every pick: it must be on the competitor's domain,
   answer, be allowed by robots.txt and, if it is a feed, parse. Nothing is fetched until
   you approve it.
2. **Fetch** approved sources on a schedule (every 6 hours for high-priority competitors,
   daily for the rest), politely: robots.txt, rate limits per host, conditional GET. The
   first fetch is a baseline, so you are not flooded with old news.
3. **Detect** real changes. Dates, counters, cookie banners and reordering are ignored, and
   small edits count only when they change a number, add a name, or add or remove a whole
   sentence. Pricing pages become plan tables (the model reads them; code compares them),
   so a reworded page is not a change but a new price is.
4. **Classify** each change into a type (feature, pricing, partnership, campaign,
   expansion, funding, hiring, other or noise) with structured outputs. The model must
   quote its evidence, and code drops any change whose quote is not in the fetched text
   word for word.
5. **Cluster** duplicates into one event (the same launch in the changelog, the blog and
   the press), using shared names and embeddings, one competitor at a time.
6. **Score** each event 0 to 100 against your product profile and event-type weights, with
   a one-line "why it matters" grounded in the profile. Mutes stop a competitor's event
   type for you; 👍 and 👎 feedback is kept on each event.
7. **Notify:** instant alerts for high scores (with a daily cap), and daily or weekly
   digests for the rest. Every email shows its sources, and has feedback, mute and one-click
   unsubscribe links.

Every OpenAI call is logged with its tokens and cost. Runs stop calling the model at
`limits.max_usd_per_run` and `limits.max_usd_per_month`, and the deterministic work goes
on. See [ARCHITECTURE.md](ARCHITECTURE.md) for the details, [DESIGN.md](DESIGN.md) for the
screens and emails, and [PRD.md](PRD.md) for the product requirements.

## Evals

`radar eval` runs 86 labelled cases (fictional companies, in [evals/cases/](evals/cases))
through the real code. The classify, cluster and relevance cases call OpenAI. Full results
are in [evals/results.md](evals/results.md).

| Section | Cases | Metric | Result |
| --- | --- | --- | --- |
| Change detection | 20 | Accuracy / cosmetic filter precision / real changes kept | 100% / 100% / 100% |
| Classification | 40 | Type accuracy, macro F1, evidence quoted word for word | run `radar eval` |
| Clustering | 16 | Pairwise precision and recall | run `radar eval` |
| Relevance | 10 | Top-5 agreement with a human ranking | run `radar eval` |

The detection numbers come from cases that were also used to fix the filter: the first run
found 4 real changes it treated as cosmetic (a removed free tier, a removed feature, a new
partner name, a new region). They show the rules work on these cases, not how they do on
unseen pages.

## Set up

```sh
uv sync
cp config.example.yaml config.yaml          # then edit email.from, sender, models
cp .env.example .env                        # then fill OPENAI_API_KEY
echo "LINK_SECRET=$(openssl rand -hex 32)" >> .env
uv run radar init                           # creates data/, the database and data/profile.md
uv run radar doctor                         # checks your setup

uv run radar competitor add Acme acme.io --priority high
uv run radar discover 1                     # proposes sources; nothing is watched yet
uv run radar source approve 3 4 5           # approve the ones Radar should watch
uv run radar recipient add you@company.com  # sends a confirmation link

uv run radar serve                          # scheduler + link service + web UI at http://localhost:8501
```

Edit `data/profile.md` (or the Profile page) to describe your product: scoring depends on
it. To run Radar in Docker, or to make email links work from any device over HTTPS, see
[docs/deploy.md](docs/deploy.md).

**Models.** Set `models.small` (classification, scoring, pricing tables) and its price in
`config.yaml`; `models.balanced` (discovery, email summaries) and `models.embedding`
(duplicate merging) are optional. Check OpenAI's models and pricing pages for current
model IDs and prices. Without a key, Radar still fetches and detects changes, and skips
the model steps with a note; the changes are processed once a key is added.

**Email.** Set `email.from` and either SMTP (`email.smtp`, plus `SMTP_PASSWORD` if your
server needs a login) or Resend (`email.transport: resend` and `RESEND_API_KEY`). Add SPF,
DKIM and DMARC records for the sending domain; `radar doctor` checks them. Recipients
confirm their address before getting anything (double opt-in). The first confirmed
recipient is the owner, who also gets system emails such as the monthly budget warning.

**Sources.** Discovery proposes sources; you can also add a URL yourself (a feed, a page,
or a Greenhouse or Lever board). Job boards report roles opened and closed, with notes on a
hiring spike or a first role in a new country. A Google News search is proposed only when
Google's robots.txt allows it; it currently does not, so Radar has no news source by default.

## Commands

| Command | What it does |
| --- | --- |
| `radar serve` | Scheduler, link service (8600) and web UI (8501), until stopped |
| `radar demo` | Synthetic data in `data-demo/` and the UI on it |
| `radar run` | One run now (only due sources; `--all` for every source) |
| `radar runs` | Recent runs, this month's cost and emails |
| `radar discover <ids>` | Propose sources for competitors |
| `radar competitor`, `source`, `recipient` | Manage what Radar watches and who it emails |
| `radar stage <name>` | Run one stage over everything pending for it |
| `radar eval` | Run the evals and write `evals/results.md` |
| `radar purge` | Apply retention now (the scheduler does it daily) |
| `radar doctor` | Check the setup: keys, models, email, DNS, sources |
| `radar ui`, `radar links` | The web UI or the link service on its own |

## Responsible use

Radar reads public company pages only, respects robots.txt, keeps request rates low, never
logs in or gets around blocks, and stores no personal data beyond recipients' email
addresses. It is for watching companies, not people: see
[ACCEPTABLE_USE.md](ACCEPTABLE_USE.md) and [PRIVACY.md](PRIVACY.md).

## Development

```sh
uv run pytest                                   # no network, no keys
uv run ruff check . && uv run ruff format --check .
uv run mypy src
uv run alembic revision --autogenerate -m "..."  # after changing src/radar/db/models.py
```

CI runs the same checks, `pip-audit` and a Docker build on every push.

## Licence

MIT: see [LICENSE](LICENSE).
