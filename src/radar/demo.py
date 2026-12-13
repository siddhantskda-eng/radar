"""Demo mode (`radar demo`): a synthetic dataset so the UI can be tried without keys.

Everything here is invented: the companies use reserved `.example` domains, and no person
is named. The data goes into its own folder (`data-demo/` by default), marked with a
DEMO_MARKER file, so a demo never touches real data and can be rebuilt safely.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session

from radar.db import repo
from radar.db.models import (
    CandidateEvent,
    Change,
    EmailEvent,
    EmailSend,
    Event,
    EventSource,
    Feedback,
    LLMCall,
    Run,
    RunStage,
    Source,
    StageItem,
)
from radar.db.session import open_db
from radar.enums import (
    ChangeOutcome,
    CompetitorStatus,
    EmailKind,
    EmailStatus,
    EventType,
    EvidenceSide,
    FeedbackVia,
    FetchMethod,
    ItemStatus,
    Priority,
    RunStatus,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
)
from radar.profile import store as profile_store
from radar.settings import Settings

DEMO_MARKER = ".radar-demo"
DEMO_EMAIL = "you@example.com"

PROFILE = """# About my product
Ledgerly is invoicing and subscription billing software for B2B SaaS companies with
10 to 500 employees, sold in the United States and the European Union.

## What matters most
- Subscription billing, usage-based pricing, dunning and revenue recognition.
- Payment integrations: Stripe, Adyen, GoCardless.
- Pricing and packaging changes by billing competitors.
- Expansion into the EU and UK.

## Ignore
- Payroll and HR features.
- Consumer and retail products.
"""

# name, domain, priority, status
COMPETITORS = [
    ("Northwind Billing", "northwind.example", Priority.HIGH, CompetitorStatus.ACTIVE),
    ("Brightly", "brightly.example", Priority.NORMAL, CompetitorStatus.ACTIVE),
    ("Corewise", "corewise.example", Priority.NORMAL, CompetitorStatus.ACTIVE),
    ("Papertrail Labs", "papertrail.example", Priority.LOW, CompetitorStatus.PAUSED),
]

# competitor, label, kind, path, status, reason or error
SOURCES = [
    ("Northwind Billing", SourceLabel.CHANGELOG, SourceKind.PAGE, "/changelog", "ok", None),
    ("Northwind Billing", SourceLabel.BLOG, SourceKind.FEED, "/blog/rss", "ok", None),
    ("Northwind Billing", SourceLabel.PRICING, SourceKind.PRICING, "/pricing", "ok", None),
    ("Northwind Billing", SourceLabel.NEWS_SEARCH, SourceKind.NEWS, "news", "ok", None),
    ("Brightly", SourceLabel.BLOG, SourceKind.FEED, "/blog/feed.xml", "ok", None),
    ("Brightly", SourceLabel.NEWSROOM, SourceKind.FEED, "/press/rss", "ok", None),
    ("Brightly", SourceLabel.PRICING, SourceKind.PRICING, "/pricing", "ok", None),
    ("Brightly", SourceLabel.NEWS_SEARCH, SourceKind.NEWS, "news", "ok", None),
    ("Brightly", SourceLabel.PARTNERS, SourceKind.PAGE, "/partners", "proposed",
     "Linked from the footer as 'Partners'; lists integration and reseller partners"),
    ("Corewise", SourceLabel.CHANGELOG, SourceKind.PAGE, "/release-notes", "ok", None),
    ("Corewise", SourceLabel.PRICING, SourceKind.PRICING, "/pricing", "ok", None),
    ("Corewise", SourceLabel.DOCS, SourceKind.PAGE, "/docs/whats-new", "broken",
     "HTTP 403 Forbidden"),
    ("Corewise", SourceLabel.JOB_BOARD, SourceKind.JOBS, "jobs", "ok", None),
    ("Corewise", SourceLabel.INTEGRATIONS, SourceKind.PAGE, "/integrations", "proposed",
     "Found at /integrations: a page listing every integration"),
    ("Papertrail Labs", SourceLabel.BLOG, SourceKind.FEED, "/blog/rss", "ok", None),
]  # fmt: skip


@dataclass(frozen=True)
class DemoEvent:
    competitor: str
    label: SourceLabel
    type: EventType
    title: str
    summary: str
    quote: str
    reason: str
    score: int
    days_ago: float
    entities: dict[str, list[str]]
    overlap: float
    terms: tuple[str, ...] = ()
    side: EvidenceSide = EvidenceSide.ADDED
    extra_sources: tuple[SourceLabel, ...] = ()
    emailed: EmailKind | None = None
    feedback: int | None = None


EVENTS = [
    DemoEvent("Northwind Billing", SourceLabel.CHANGELOG, EventType.FEATURE,
              "Launched usage-based billing with metered pricing",
              "Customers can now bill on metered usage, with tiered and volume pricing and "
              "automatic invoices at the end of each period.",
              "Usage-based billing is here: bill on metered usage with tiered or volume "
              "pricing, and invoices are created automatically at period end.",
              "Usage-based billing is one of your core areas, and Northwind is a high-priority "
              "competitor.", 91, 0.4, {"features": ["Usage-based billing"]}, 0.95,
              ("usage-based pricing", "Subscription billing"),
              extra_sources=(SourceLabel.BLOG,), emailed=EmailKind.INSTANT, feedback=1),
    DemoEvent("Northwind Billing", SourceLabel.PRICING, EventType.PRICING,
              "Raised Pro plan to $39 a month",
              "The Pro plan now costs $39 per month instead of $29, still for up to 10 users.",
              "Pro: USD 39.00 per month; Up to 10 users",
              "A 34% price rise on their main plan leaves room for your Pro tier to compete "
              "on price.", 84, 1.2, {"plans": ["Pro"], "prices": ["$39 per month"]}, 0.8,
              ("Pricing and packaging changes",), emailed=EmailKind.INSTANT),
    DemoEvent("Corewise", SourceLabel.CHANGELOG, EventType.FEATURE,
              "Launched Stripe Connect integration",
              "Stripe Connect syncs payouts and payment status to invoices automatically on "
              "all paid plans.",
              "Stripe Connect integration: payouts and payment status now sync to invoices "
              "automatically on all paid plans.",
              "Stripe is one of your key payment integrations.", 76, 2.0,
              {"features": ["Stripe Connect integration"], "partners": ["Stripe"]}, 0.75,
              ("Stripe",), emailed=EmailKind.INSTANT, feedback=1),
    DemoEvent("Brightly", SourceLabel.NEWSROOM, EventType.EXPANSION,
              "Launched EU data residency in Frankfurt",
              "New workspaces can store data in Frankfurt, and invoices can be issued in EUR "
              "with EU VAT handling.",
              "Brightly now offers EU data residency: new workspaces can be hosted in "
              "Frankfurt, with invoices in EUR and EU VAT handling built in.",
              "They are moving into the EU, one of your two markets.", 72, 3.1,
              {"regions": ["Frankfurt", "EU"]}, 0.7, ("European Union",),
              emailed=EmailKind.DIGEST),
    DemoEvent("Corewise", SourceLabel.CHANGELOG, EventType.FEATURE,
              "Added smart dunning with automatic payment retries",
              "Failed card payments are retried on an optimised schedule with branded "
              "reminder emails.",
              "Smart dunning retries failed card payments on an optimised schedule and sends "
              "branded reminder emails.",
              "Dunning is a core part of your product.", 68, 4.0,
              {"features": ["Smart dunning"]}, 0.72, ("dunning",), emailed=EmailKind.DIGEST),
    DemoEvent("Brightly", SourceLabel.BLOG, EventType.PARTNERSHIP,
              "Partnered with Tessera Bank on embedded reporting",
              "Tessera Bank business customers get Brightly revenue reporting in online "
              "banking from June.",
              "Tessera business customers will get Brightly revenue reporting built into "
              "their online banking from June.",
              "A bank channel could bring Brightly to small SaaS companies you also target.",
              55, 5.5, {"partners": ["Tessera Bank"]}, 0.45, emailed=EmailKind.DIGEST),
    DemoEvent("Brightly", SourceLabel.NEWSROOM, EventType.FUNDING,
              "Raised $40M Series B led by Lantern Ventures",
              "Brightly raised $40 million to grow engineering and expand in Europe.",
              "Brightly has raised $40 million in a Series B round led by Lantern Ventures to "
              "grow its engineering team and expand in Europe.",
              "More funding for European growth means more competition in your EU market.",
              48, 6.0, {"partners": ["Lantern Ventures"], "regions": ["Europe"]}, 0.4,
              extra_sources=(SourceLabel.NEWS_SEARCH,)),
    DemoEvent("Northwind Billing", SourceLabel.PRICING, EventType.PRICING,
              "Removed the free tier",
              "The Free plan (1 user, 50 invoices a month) is no longer offered.",
              "Free: free; 1 user; 50 invoices per month",
              "Without a free tier, small teams evaluating Northwind may look at you.", 66,
              7.0, {"plans": ["Free"]}, 0.6, ("Pricing and packaging changes",),
              side=EvidenceSide.REMOVED),
    DemoEvent("Corewise", SourceLabel.JOB_BOARD, EventType.HIRING,
              "Opened 6 roles, first in Brazil",
              "Six new roles, including a Country Manager for Brazil in Sao Paulo.",
              "Country Manager, Brazil (Sao Paulo) - Sales",
              "Hiring in Brazil hints at a new market, outside yours for now.", 34, 2.5,
              {"regions": ["Brazil"]}, 0.15),
    DemoEvent("Brightly", SourceLabel.BLOG, EventType.CAMPAIGN,
              "Announced Brightly Summit 2026 in Lisbon",
              "A two-day conference on revenue operations in Lisbon on 14 May.",
              "Brightly Summit 2026 comes to Lisbon on 14 May: two days of talks on revenue "
              "operations.", "A marketing event; little direct effect on your product.", 31,
              8.0, {"regions": ["Lisbon"]}, 0.2),
    DemoEvent("Corewise", SourceLabel.CHANGELOG, EventType.FEATURE,
              "Launched payroll for contractors",
              "Corewise can now pay contractors in 20 countries and generate payslips.",
              "Pay contractors in 20 countries and generate payslips from Corewise.",
              "Payroll is on your ignore list.", 12, 9.0, {"features": ["Contractor payroll"]},
              0.05, feedback=-1),
    DemoEvent("Northwind Billing", SourceLabel.BLOG, EventType.CAMPAIGN,
              "Published Harbor Logistics customer story",
              "Harbor Logistics cut billing errors by 80% after moving 4,000 invoices a month "
              "to Northwind Billing.",
              "Harbor Logistics moved 4,000 invoices a month to Northwind Billing and cut "
              "billing errors by 80% in six months.",
              "A proof point for automated invoicing at volume, a claim you also make.", 41,
              12.0, {}, 0.35),
]  # fmt: skip


class DemoError(Exception):
    pass


def prepare_dir(data_dir: Path) -> None:
    """Empty a previous demo folder, or refuse a folder that is not a demo's."""
    if data_dir.exists() and any(data_dir.iterdir()):
        if not (data_dir / DEMO_MARKER).exists():
            raise DemoError(
                f"{data_dir} has files and is not a demo folder; choose another with --dir"
            )
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / DEMO_MARKER).write_text("Synthetic demo data from `radar demo`. Safe to delete.\n")


def build(data_dir: Path, settings: Settings, now: datetime) -> Engine:
    """Create the demo database in data_dir (emptied first) and fill it."""
    prepare_dir(data_dir)
    demo_settings = settings.model_copy(update={"data_dir": data_dir})
    engine = open_db(data_dir / "radar.db")
    load(engine, demo_settings, now)
    return engine


def load(engine: Engine, settings: Settings, now: datetime) -> None:
    profile = profile_store.save(engine, settings, PROFILE)
    with Session(engine) as session:
        competitors: dict[str, int] = {}
        domains: dict[str, str] = {}
        for name, domain, priority, status in COMPETITORS:
            c = repo.add_competitor(session, name=name, domain=domain, priority=priority)
            assert c.id is not None
            if status is not CompetitorStatus.ACTIVE:
                repo.set_competitor_status(session, c.id, status)
            competitors[name], domains[name] = c.id, domain

        sources: dict[tuple[str, SourceLabel], Source] = {}
        for name, label, kind, path, state, note in SOURCES:
            src = repo.add_source(
                session, competitor_id=competitors[name], url=_url(domains[name], kind, path),
                kind=kind, method=_method(kind), label=label,
                status=SourceStatus.PROPOSED if state == "proposed" else SourceStatus.APPROVED,
                reason=note if state == "proposed" and note else "Found by discovery",
            )  # fmt: skip
            if state != "proposed":
                src.baseline_at = now - timedelta(days=30)
                src.last_fetched_at = now - timedelta(hours=3)
                src.next_fetch_at = now + timedelta(hours=3)
            if state == "broken":
                src.status, src.last_error, src.fail_count = SourceStatus.BROKEN, note, 3
            session.add(src)
            sources[(name, label)] = src
        session.commit()

        recipient = repo.add_recipient(session, DEMO_EMAIL, settings)
        assert recipient.id is not None
        repo.confirm_recipient(session, recipient.id, now - timedelta(days=20))
        recipient_id = recipient.id

        for e in EVENTS:
            _event(session, e, sources, competitors, recipient_id, profile.version_id, now)
        _noise(session, sources[("Brightly", SourceLabel.BLOG)], now)
        _runs(session, now, sources[("Corewise", SourceLabel.DOCS)])
        session.commit()


def _url(domain: str, kind: SourceKind, path: str) -> str:
    if kind is SourceKind.NEWS:
        name = domain.split(".")[0]
        return (
            f"https://news.google.com/rss/search?q=%22{name}%22+when%3A7d&hl=en-US&gl=US&ceid=US:en"
        )
    if kind is SourceKind.JOBS:
        return f"https://job-boards.greenhouse.io/{domain.split('.')[0]}demo"
    return f"https://{domain}{path}"


def _method(kind: SourceKind) -> FetchMethod:
    return FetchMethod.RSS if kind in (SourceKind.FEED, SourceKind.NEWS) else FetchMethod.PAGE


def _credibility(src: Source) -> float:
    return 0.6 if src.kind is SourceKind.NEWS else 1.0


def _event(
    session: Session,
    e: DemoEvent,
    sources: dict[tuple[str, SourceLabel], Source],
    competitors: dict[str, int],
    recipient_id: int,
    profile_version_id: int,
    now: datetime,
) -> None:
    at = now - timedelta(days=e.days_ago)
    main = sources[(e.competitor, e.label)]
    keys = ("features", "partners", "regions", "plans", "prices")
    entities = {k: e.entities.get(k, []) for k in keys}
    entities_json = json.dumps(entities, sort_keys=True)
    weight = {EventType.FEATURE: 3, EventType.PRICING: 3, EventType.PARTNERSHIP: 3,
              EventType.CAMPAIGN: 2, EventType.EXPANSION: 2}.get(e.type, 1)  # fmt: skip
    parts = {
        "type": round(weight / 3 * 0.35, 4),
        "overlap": round(e.overlap * 0.35, 4),
        "credibility": round(_credibility(main) * 0.1, 4),
        "priority": 0.1,
        "novelty": 0.1,
    }
    event = Event(
        competitor_id=competitors[e.competitor], event_type=e.type, title=e.title,
        summary=e.summary, entities_json=entities_json, credibility=_credibility(main),
        first_seen_at=at, updated_at=at, score=e.score, reason=e.reason, scored_at=at,
        profile_version_id=profile_version_id,
        score_parts_json=json.dumps({
            "parts": parts,
            "inputs": {"type_weight": weight, "overlap": e.overlap,
                       "credibility": _credibility(main), "priority": "normal",
                       "novelty": 1.0, "feedback_factor": 1.0},
            "matched_profile_terms": list(e.terms), "total": e.score,
        }, sort_keys=True),
    )  # fmt: skip
    session.add(event)
    session.flush()
    assert event.id is not None
    for i, label in enumerate((e.label, *e.extra_sources)):
        src = sources[(e.competitor, label)]
        assert src.id is not None
        added = e.quote if e.side is EvidenceSide.ADDED else ""
        removed = e.quote if e.side is EvidenceSide.REMOVED else ""
        change = Change(source_id=src.id, added_text=added, removed_text=removed,
                        size=len(e.quote), outcome=ChangeOutcome.EVENT,
                        detected_at=at + timedelta(hours=i))  # fmt: skip
        session.add(change)
        session.flush()
        assert change.id is not None
        session.add(CandidateEvent(change_id=change.id, event_type=e.type, title=e.title,
                                   summary=e.summary, entities_json=entities_json,
                                   evidence_quote=e.quote, evidence_side=e.side,
                                   prompt_version="classify.v1", event_id=event.id,
                                   created_at=at))  # fmt: skip
        session.add(EventSource(event_id=event.id, change_id=change.id, url=src.url,
                                source_kind=src.kind, credibility=_credibility(src),
                                evidence_quote=e.quote, added_at=at))  # fmt: skip
        src.last_change_at = at
        session.add(src)
    if e.emailed is not None:
        sent_at = at + timedelta(hours=2)
        send = EmailSend(recipient_id=recipient_id, kind=e.emailed,
                         subject=f"[Radar] {e.competitor}: {e.title}", sent_at=sent_at,
                         status=EmailStatus.SENT)  # fmt: skip
        session.add(send)
        session.flush()
        assert send.id is not None
        session.add(EmailEvent(email_send_id=send.id, event_id=event.id,
                               recipient_id=recipient_id, kind=e.emailed))  # fmt: skip
    if e.feedback is not None:
        feedback_at = at + timedelta(hours=5)
        session.add(Feedback(recipient_id=recipient_id, event_id=event.id, value=e.feedback,
                             via=FeedbackVia.EMAIL, created_at=feedback_at))  # fmt: skip


def _noise(session: Session, src: Source, now: datetime) -> None:
    assert src.id is not None
    session.add(Change(source_id=src.id, added_text="7 tips for writing invoices that get paid "
                       "faster", size=48, outcome=ChangeOutcome.NOISE,
                       detected_at=now - timedelta(days=1)))  # fmt: skip


def _runs(session: Session, now: datetime, broken: Source) -> None:
    for i, (hours_ago, trigger, status, cost) in enumerate([
        (51, RunTrigger.SCHEDULED, RunStatus.DONE, 0.0188),
        (30, RunTrigger.MANUAL, RunStatus.DONE, 0.0951),
        (27, RunTrigger.SCHEDULED, RunStatus.DONE, 0.0276),
        (3, RunTrigger.SCHEDULED, RunStatus.PARTIAL, 0.0412),
    ]):  # fmt: skip
        started = now - timedelta(hours=hours_ago)
        run = Run(trigger=trigger, status=status, started_at=started,
                  finished_at=started + timedelta(seconds=95 + 40 * i), cost_usd=cost,
                  input_tokens=int(cost * 600_000), output_tokens=int(cost * 60_000))  # fmt: skip
        session.add(run)
        session.flush()
        assert run.id is not None
        partial = int(status is RunStatus.PARTIAL)
        stages = [
            ("fetch", 12, 12 - partial, partial, {"snapshots": 4}),
            ("detect", 5, 5, 0, {"changes": 3, "cosmetic": 2}),
            ("classify", 3, 3, 0, {"events": 2, "noise": 1}),
            ("cluster", 2, 2, 0, {"new": 1, "merged": 1}),
            ("score", 1, 1, 0, {"scored": 1}),
            ("notify", 1, 1, 0, {"emails": 1}),
        ]
        for name, total, done, failed, counts in stages:
            session.add(RunStage(run_id=run.id, stage=name,
                                 status=RunStatus.PARTIAL if failed else RunStatus.DONE,
                                 total=total, done=done, failed=failed,
                                 counts_json=json.dumps(counts), started_at=started,
                                 finished_at=started + timedelta(seconds=60)))  # fmt: skip
        if partial:
            session.add(StageItem(run_id=run.id, stage="fetch", stage_version="1",
                                  item_key=f"{broken.id}:{run.id}", status=ItemStatus.FAILED,
                                  attempts=3, error=broken.last_error))  # fmt: skip
        session.add(LLMCall(run_id=run.id, stage="classify", model="demo-small",
                            prompt_version="classify.v1", input_tokens=run.input_tokens,
                            output_tokens=run.output_tokens, cost_usd=cost,
                            created_at=started))  # fmt: skip
