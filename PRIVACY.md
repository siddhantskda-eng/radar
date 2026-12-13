# Privacy

Radar is self-hosted. Whoever runs it is responsible for the data it holds; the project
itself collects nothing and has no server.

## What Radar stores

All in `data/` on the machine that runs it:

- **Company data:** competitors' names and domains, the public pages and feeds you approve,
  snapshots of their text (deleted after `retention.snapshot_days`, 90 by default), the
  changes and events found in them (deleted after `retention.event_days`, two years).
- **Recipients:** email addresses, their alert settings, the emails sent to them, and
  their 👍 / 👎 feedback and mutes.
- **Your product profile** and its earlier versions.
- **Run records:** what each run did, and each OpenAI call's tokens and cost.

Secrets (API keys, SMTP password, `LINK_SECRET`) stay in `.env` or the environment. They
are never written to the database, the logs or emails.

## What leaves the machine

- **Requests to the sources you approve**, identified by `fetch.user_agent`, at most one
  request per second per host, only where robots.txt allows it.
- **Text sent to OpenAI:** changed text from those public sources, event titles and
  summaries, and your product profile (for scoring). Recipient addresses are never sent.
  OpenAI's API data policies apply; calls are made with `store=False`.
- **Emails** through your SMTP server or Resend.

No analytics, tracking pixels or link tracking. Links in emails carry a signed token for
one action (confirm, feedback, mute, unsubscribe) and record only that action.

## Recipients' rights

Every email has a one-click unsubscribe link. Unsubscribed and removed recipients get
nothing further. `radar recipient remove` (or Remove on the Alerts page) deletes an
address with its settings, email history and mutes; its feedback stays on the events
without the address.
