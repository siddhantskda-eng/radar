# Radar

Email alerts when your competitors ship something that matters: a new feature, a pricing
change, a partnership, a campaign, a hiring push or a new market. Radar watches the public
sources you approve, detects real changes, groups duplicates into one event, scores each
event against your own product, and emails a short brief with the evidence.

> Status: early development, build steps 1 to 5 of 9: skeleton, database, `radar doctor`;
> competitors, sources, fetching with baseline, run lock, Competitors page; change detection
> with the cosmetic filter; OpenAI classification with the evidence check and budget guard;
> Events page with types and summaries; email digests over SMTP with double opt-in, an
> owner, unsubscribe links and an Alerts page. Events are not merged or scored yet (step 6).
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
uv run radar source add 1 https://acme.io/changelog --type changelog
uv run radar run                            # fetches due sources, detects and classifies changes
uv run radar ui                             # web UI at http://localhost:8501

uv run radar links                          # pages behind email links, on email.public_base_url
uv run radar recipient add you@company.com  # sends a confirmation link
```

Email needs `email.smtp` and `email.from` in `config.yaml`, `SMTP_PASSWORD` (if your server
needs a login) and `LINK_SECRET` in `.env`. Confirm and unsubscribe links point at
`email.public_base_url`, served by `radar links`; on localhost they only work on the same
machine. Each run ends by sending due digests; until the scheduler arrives (step 8), run
`radar run` or `radar stage notify` from cron to get digests on time.

Classification needs `OPENAI_API_KEY` in `.env`, `models.small` and its price in
`config.yaml`. Without them, runs still fetch and detect changes and skip classification
with a note; the changes are classified on the first run after you add them. Runs stop
OpenAI calls at `limits.max_usd_per_run` and `limits.max_usd_per_month`.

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
