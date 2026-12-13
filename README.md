# Radar

Email alerts when your competitors ship something that matters: a new feature, a pricing
change, a partnership, a campaign, a hiring push or a new market. Radar watches the public
sources you approve, detects real changes, groups duplicates into one event, scores each
event against your own product, and emails a short brief with the evidence.

> Status: early development, build steps 1 to 8 of 9: skeleton, database, `radar doctor`;
> competitors, sources, fetching with baseline, run lock, Competitors page; change detection
> with the cosmetic filter; OpenAI classification with the evidence check and budget guard;
> email digests over SMTP with double opt-in, an owner and unsubscribe links; merging
> duplicates into events (entities and embeddings), relevance scoring against your profile,
> instant alerts with a daily cap, feedback and mute links, and the Events, Alerts and
> Profile pages; source discovery with an approval step, pricing tables compared plan by
> plan, Greenhouse and Lever job boards, and Google News; the scheduler and `radar serve`,
> the Runs page, the Resend transport, the monthly budget warning, retention and Docker.
> See [PRD.md](PRD.md), [DESIGN.md](DESIGN.md) and [ARCHITECTURE.md](ARCHITECTURE.md).

## Quick start

```sh
uv sync
cp config.example.yaml config.yaml          # then edit email.from, sender, models
cp .env.example .env                        # then fill OPENAI_API_KEY and LINK_SECRET
echo "LINK_SECRET=$(openssl rand -hex 32)" >> .env
uv run radar init                           # creates data/, the database and data/profile.md
uv run radar doctor                         # checks your setup

uv run radar competitor add Acme acme.io --priority high
uv run radar discover 1                     # proposes sources; nothing is watched yet
uv run radar source approve 3 4 5           # approve the ones Radar should watch
uv run radar source add 1 https://acme.io/changelog --type changelog
uv run radar recipient add you@company.com  # sends a confirmation link

uv run radar serve                          # scheduler + link service + web UI at http://localhost:8501
```

`radar serve` runs everything until you stop it: the scheduler, the link service
(`email.public_base_url`, port 8600) and the web UI. Every `schedule.tick_minutes` the
scheduler starts a run when sources are due (every `schedule.high_priority_hours` for
high-priority competitors, `schedule.default_hours` for the rest) or a digest is due, and
once a day it deletes snapshots and events older than `retention`. The parts also run on
their own: `radar run` (one run now), `radar ui`, `radar links`, `radar purge`, and
`radar runs` lists recent runs and this month's cost. To run Radar in Docker, or with
email links over HTTPS, see [docs/deploy.md](docs/deploy.md).

Email needs `email.from` in `config.yaml`, `LINK_SECRET` in `.env`, and either SMTP
(`email.smtp`, plus `SMTP_PASSWORD` if your server needs a login) or Resend
(`email.transport: resend` and `RESEND_API_KEY`). Confirm and unsubscribe links point at
`email.public_base_url`, served by `radar links`; on localhost they only work on the same
machine. Each run ends by sending instant alerts (events scoring at least the recipient's
threshold, up to the daily cap, 3 per email) and then due digests.

Classification needs `OPENAI_API_KEY` in `.env`, `models.small` and its price in
`config.yaml`. Without them, runs still fetch and detect changes and skip classification
with a note; the changes are classified on the first run after you add them. Runs stop
OpenAI calls at `limits.max_usd_per_run` and `limits.max_usd_per_month`. When the monthly budget is
spent, the owner (the first confirmed recipient) gets one warning email that month.

Merging duplicates uses shared names (features, partners, plans) and, when
`models.embedding` is set, embeddings of each event's title and summary. Scoring compares
each event to `data/profile.md` (edit it on the Profile page, along with the weight of each
event type); every save is a new version, and the last 30 days of events are rescored on
the next run. Instant alert emails use `models.balanced` for their short summaries, or
`models.small` when it is not set.

Discovery reads the competitor's homepage, sitemap and common paths (changelog, blog,
pricing, newsroom, careers), checks feeds and job boards, and asks `models.balanced` (or
`models.small`) to pick the sources worth watching, with a reason for each. Every proposal
must be on the competitor's domain, answer, be allowed by robots.txt and, for feeds, parse.
Greenhouse and Lever boards and a Google News search for the company name are always
proposed. Without a model, discovery proposes what it found at the usual paths. Nothing is
watched until you approve it; rejected sources are not proposed again. The UI starts
discovery when you add a competitor, and again with Find more sources.

Pricing pages: the small model turns each new snapshot into a table of plans, and Radar
compares the tables itself, so a reworded page is not a change but a new price, plan or
limit is. Without a model, pricing pages are compared as text. Job boards: the first fetch
is the baseline; after that each run reports the roles opened and closed, with notes on a
hiring spike or a first role in a new country. Google News items are kept only when they
name the competitor or its domain (`news` in `config.yaml` sets the language, country and
days).

## Development

```sh
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src
# after changing src/radar/db/models.py:
uv run alembic revision --autogenerate -m "describe the change"
```

## Licence

MIT
