# Radar: UI and Email Design Spec

Status: draft for review, 13 Dec 2026. Covers the web app (built in Streamlit per ARCHITECTURE.md) and the two alert emails. Sample competitors and events in this spec are fictional. Match this layout, copy and behaviour as closely as Streamlit allows; the accepted fallbacks are listed under "Streamlit constraints" below.

## Visual language

Shared with Scout so both portfolio projects look like one family.

- Left sidebar (about 220 px, dark `#111827`): app name **Radar**, subtitle "Competitor alerts", nav items **Events**, **Competitors**, **Alerts**, **Profile**, **Runs**. Active item has a lighter background (`#1F2937`) and bold white text.
- Main area: light background `#F6F7F9`, content padding 28 to 32 px, white cards with 1 px border `#E2E5EA` and 10 px radius.
- Font: Inter (fallback system-ui). Page titles 24 px bold, body 13 to 14 px.
- Accent (primary buttons, links): `#3A4FD6`. Text `#1B1F27`, secondary text `#5B6270`.
- Default landing page: Events. On first launch with no competitors, land on a setup screen (below).

**Event type badges** (pill, 11 px bold, used in the app and in emails):

| Type | Label | Background / text |
| --- | --- | --- |
| feature | Feature | `#E0E7FF` / `#3730A3` |
| partnership | Partnership | `#DCFCE7` / `#166534` |
| pricing | Pricing | `#FEF3C7` / `#92400E` |
| campaign | Campaign | `#FCE7F3` / `#9D174D` |
| expansion | Expansion | `#E0F2FE` / `#075985` |
| funding | Funding | `#EDE9FE` / `#5B21B6` |
| hiring | Hiring | `#F1F5F9` / `#334155` |
| other | Other | `#F3F4F6` / `#4B5563` |

**Score chip:** number 0 to 100, bold; green `#15803D` at or above the instant threshold, amber `#B45309` in the digest band, grey `#6B7280` below the digest floor.

**Streamlit constraints.** `st.dataframe` cells cannot hold HTML, coloured pills or custom tooltips, and Streamlit has no click-to-open side panel. Accepted fallbacks:

- In tables, the type and score are plain text columns (`st.column_config.TextColumn`, with score as a `ProgressColumn` or number). Full badges and chips appear in the event detail panel and in emails.
- The event detail panel is the right column of an `st.columns([3, 2])` layout, filled when a row is selected (`on_select="rerun"`), and empty with a hint ("Select an event to see its sources") otherwise.
- The sidebar uses Streamlit's own navigation with a custom theme (`.streamlit/config.toml`) for the colours above; pixel-exact styling is not a goal.
- Truncated "why it matters" text shows in full in the detail panel instead of a tooltip.

## First-run setup

Shown when there are no competitors. Three numbered cards, top to bottom, each with a Save button; the next card unlocks when the previous one is saved.

1. **Your product**: text area prefilled with the `profile.md` template (below). Helper: "Radar uses this to decide what matters to you."
2. **Competitors**: rows of Name + Domain inputs, "Add another" link, up to 10. Button **Find sources** starts discovery.
3. **Alerts**: email address, digest frequency (Daily / Weekly / Off, default Weekly), send time (default 08:00, user's time zone detected from the browser), instant alert threshold slider (default 70). Button **Send confirmation email**. Helper: "We'll email you a link to confirm this address. This address also gets system emails, such as budget warnings and broken sources." After confirmation, a status line reads "Confirmed. Radar is running its first check; your first digest arrives when it finishes." (the one-off catch-up digest).

Footer: "You can change all of this later."

## Page 1: Events

Title "Events", count line "<n> events from <m> competitors · last check <date, time>".

Controls row: competitor multiselect, type multiselect, score filter (All, Instant, Digest, Below digest), date range (default last 30 days), search box, toggle "Emailed only".

**Timeline table**, newest first, sticky header:

| Column | Content |
| --- | --- |
| Date | Event date, e.g. "11 Dec" (time on hover) |
| Competitor | Bold name, domain underneath in grey |
| Type | Type badge |
| Event | Title in one line, e.g. "Launched Stripe Connect integration"; grey one-line summary underneath |
| Why it matters | One line, truncated with a tooltip |
| Score | Score chip |
| Sources | Count, e.g. "3 sources" |
| Emailed | "Instant", "Digest 15 Dec", or "—" |
| Feedback | 👍 / 👎 state, or empty |

Clicking a row opens the **event detail panel** on the right (about 380 to 420 px):

- Competitor name and type badge, event title (large), event date.
- **Summary** (2 to 3 sentences).
- **Why it matters to you**: the one-line reason, with the matched profile terms highlighted.
- **Evidence**: one box per source, each with the quote in italics, the source name and type ("Changelog", "Press: TechCrunch", "Google News"), and an "Open source" link. Official sources listed first.
- **Score breakdown**: small table: type weight, profile overlap, source credibility, competitor priority, novelty, total.
- **Change** (for page sources): "Show diff" expander with added text in green and removed text in red strikethrough. For pricing: a before/after table of plans and prices. For a removal (a plan, partner or feature taken away), the evidence quote is shown in red strikethrough with the label "Removed".
- Catch-up events (from feed items published before the source was added) carry a small grey "Catch-up" label next to the date.
- Buttons: **Useful** (👍), **Not useful** (👎), **Mute this type for <competitor>**, **Mark as noise**, close (×, aria-label "Close").

Empty state: "No events yet. Radar checks your competitors every <interval>. Run a check now?" with a **Run now** button.

## Page 2: Competitors

Title "Competitors", subtitle "Radar only fetches sources you approve."

Button **Add competitor** (opens a small form: name, domain, priority, notes; Save starts discovery).

**Competitor cards** in a grid (3 per row on wide screens). Each card: name, domain, priority pill (High, Normal, Low), "<n> sources · <k> events in 30 days", last change date, a health dot (green all sources OK, amber some broken, grey paused), and links **Sources**, **Pause**, **Remove**.

**Sources view** (opens below the card grid for the selected competitor):

| Column | Content |
| --- | --- |
| Type | Changelog, Blog, Pricing, Homepage, Newsroom, Partners, Integrations, Job board, News search, Newsletter |
| URL | Link |
| Method | RSS, API, Page |
| Status | Proposed (blue), Approved (green), Rejected (grey), Broken (red, with last error on hover) |
| Last fetched | Relative time |
| Last change | Relative time or "—" |
| Why proposed | Agent's one-line reason, e.g. "Linked from footer as 'Changelog'; has an RSS feed" |
| Actions | Approve, Reject, Run now, Remove |

Above the table: **Approve all proposed**, **Add source** (type select + URL), **Find more sources** (re-runs discovery). While discovery runs: a progress line "Looking for sources on <domain>…" and the proposed rows appear as they are found.

Helper under the table: "The first fetch of a source records what is already there. Only later changes become events, plus a catch-up of the last 30 days of posts for your first digest." A source that has been fetched once shows "Baseline <date>" in the Last change column until its first real change.

## Page 3: Alerts

Title "Email alerts", subtitle "Radar only sends email. Every address must confirm before it receives anything."

Cards:

1. **Recipients**: table of addresses with status (Pending confirmation, Active, Unsubscribed, Bounced), date added, an "Owner" label on the owner's row with a **Make owner** link on other active rows, Remove link; input + **Add** button (sends a confirmation email). Helper: "The owner also gets system emails (budget warnings, broken sources)." Settings in the cards below apply to the selected recipient.
2. **Instant alerts**: threshold slider (0 to 100, default 70) with helper "New events scoring at least this are emailed within the hour"; daily cap number input (default 5) with helper "Maximum events per day; up to 3 events share one email"; toggle "Instant alerts on".
3. **Digest**: frequency segmented control (Daily, Weekly, Off), day (weekly only, default Monday), time, time zone; digest floor slider (default 30) with helper "Events below this stay in the app only"; toggle "Send a short note when nothing changed" (off by default). When Off is selected, helper: "Events over the daily cap are sent with the next day's instant alerts."
4. **Mutes**: list of mutes as removable chips ("Acme · Hiring", "keyword: webinar"); input to add a keyword mute.
5. **Test**: buttons **Send test instant alert** and **Send test digest** (use the latest real events, or sample events if none).
6. **Sent emails**: table of the last 50 sends: date, type (Instant, Digest, Confirmation, Test), recipients, subject, events included, delivery status.

## Page 4: Profile

Title "Your product", subtitle "Saved to profile.md. Radar scores every event against this."

- Left: labelled monospace text area "profile.md" (about 420 px tall), **Save** button, green "Saved" note, and a "Saved versions" list with Restore links.
- Right: **Event type weights** card: one row per type with a 0 to 3 segmented control (Ignore, Low, Medium, Critical) and a one-line description of the type.

Default `profile.md` template:

```markdown
# My product

## What we sell
[One or two sentences: product, for whom, main use case.]

## Key features
- [Feature 1]
- [Feature 2]
- [Feature 3]

## Customers and markets
- Segments: [e.g. SMB e-commerce, mid-market fintech]
- Regions: [e.g. global, US, EU, India, Southeast Asia]

## Keywords that matter
[integrations, pricing terms, technologies, partner names]

## Ignore
[topics you never want alerts about]
```

## Page 5: Runs

Title "Runs". Top cards: "Next check <time>", "This month's OpenAI cost USD <x.xx> of <budget>", "Emails sent this month <n>".

**Runs table**: started, trigger (Scheduled, Manual), duration, sources fetched, changes found, events new / merged, emails sent, cost, status (Done, Partial, Failed, Stopped: budget). Clicking a run shows per-stage counts and a list of failed sources with errors.

Button **Run now** (all competitors) with a live progress list of stages (Fetch, Detect, Classify, Cluster, Score, Notify), each with a status dot and done/total count, and a **Cancel** button while running.

## Email 1: Instant alert

Width 600 px, single column, white background, system font stack (Inter is not reliable in email clients), all styles inline. Max 3 events per email.

- **Subject:** `[Radar] Acme: Launched Stripe Connect integration` (one event) or `[Radar] 2 updates: Acme, Brightly` (several).
- **Preheader** (hidden preview text): the first event's "why it matters" line.
- **Header:** small "Radar" wordmark in `#3A4FD6`, right-aligned "Instant alert".
- **Event block** (one per event, separated by a 1 px `#E2E5EA` rule):
  - Line 1: competitor name (bold) · type badge · date.
  - Title (18 px bold).
  - Summary (2 to 3 sentences, 14 px).
  - "Why it matters" box: light background `#F6F7F9`, left border 3 px `#3A4FD6`, one line.
  - Evidence: quote in italics, then "Source: <source name>" link; if more sources, "+2 more sources" linking to the event in the app.
  - Feedback row: text links "👍 Useful" · "👎 Not useful" · "Mute <type> for <competitor>".
- **Cap notice** (only on the instant email that reaches the day's cap, counted in events): "You've reached today's limit of 5 instant alerts. Further updates will be in your next digest." If the recipient's digest is off: "Further updates will arrive with tomorrow's alerts."
- **Footer** (12 px grey): "You get this because you added <competitor list> to Radar." · "Change preferences" · "Unsubscribe" · sender name and contact address.

## Email 2: Digest

Same frame as the instant alert.

- **Subject:** `[Radar] Weekly digest: 4 updates worth your time (8–14 Dec)` or `[Radar] Daily digest: 2 updates (14 Dec)`.
- **Preheader:** the top event's title.
- **Summary strip:** "12 changes from 5 competitors · 4 worth your time", then one row of small counts by type.
- **Top events:** up to 5 events scoring at least the digest floor that were not sent as instant alerts (this includes high scorers held back by the daily cap or because instant alerts are off), each as a compact event block (title, competitor and badge, 2-line summary, "why it matters", source link, feedback links). Events already sent as instant alerts appear here only as one-line "Already sent" entries. Events listed in an earlier digest are not repeated.
- **By competitor:** for each competitor with events, a heading with the name and counts, then one line per remaining event: badge, title link, score. Competitors with no changes are listed together at the end: "No changes: Brightly, Corewise".
- **Trends (P1):** per competitor, a 3-sentence "focus this period" paragraph.
- **Footer:** same as the instant alert, plus "Digest frequency: Weekly, Mondays 08:00 (Asia/Kolkata) · Change".

**First (catch-up) digest:** same layout, subject `[Radar] Your first digest: <n> updates from the last 30 days`, with one intro line: "Here's what your competitors published recently. From now on you'll get <frequency> digests and instant alerts for new changes."

**Plain-text versions** of both emails list the same content in the same order with full URLs.

## Email 3: System emails

- **Confirm your email:** subject "Confirm your Radar alerts"; one paragraph naming who added the address (sender name from config), one **Confirm** button, and "If you didn't expect this, ignore it and you'll get nothing else."
- **Budget warning (owner only):** subject "[Radar] Monthly AI budget reached"; one line with the amount and a link to the Runs page.
- **Source broken (owner only, included in the owner's next digest, not sent separately; if the owner's digest is off, a weekly system email):** "3 sources stopped working" with links to the Competitors page.

## Landing pages for email links

Small server-rendered pages (not Streamlit), centered card, same colours. Opening a link never changes anything by itself, because email security scanners open every link: each page first shows one button, and only pressing it applies the action (POST). The one exception is the one-click unsubscribe header, which mail clients send as a POST.

| Link | Page on open | Button | Page after the button |
| --- | --- | --- | --- |
| Confirm | "Confirm Radar alerts for <address>?" | **Confirm** | "Confirmed. Your first digest arrives after Radar's first check." (or "<day, time>" if the first digest has been sent) |
| Feedback | "Was "<event title>" useful?" with the clicked choice preselected | **Send feedback** | "Thanks. We'll show you fewer / more updates like this." with a link "Open in Radar" |
| Mute | "Mute <type> updates for <competitor>?" | **Mute** | "Muted <type> for <competitor>." with **Undo** |
| Unsubscribe | "Stop all Radar emails to <address>?" | **Unsubscribe** | "You're unsubscribed. You won't get any more Radar emails at <address>." with "Resubscribe" (sends a new confirmation) |

- Expired or invalid link: "This link has expired. Open Radar to change your settings."

## Responsive and accessibility

- Sidebar stacks above content on narrow screens; tables scroll horizontally; the event panel becomes full width below the table.
- Buttons at least 44 px tall; real buttons, links and labelled inputs; icon-only buttons have aria-labels.
- Text contrast at least 4.5:1, including badges.
- Emails: meaningful link text, `lang` attribute, alt text on the wordmark, readable with images off and in dark mode (no text in images, no pure-white text).
