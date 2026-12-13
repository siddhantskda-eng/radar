"""Evals (`radar eval`): labelled cases in `evals/cases/`, run through the real code.

- detect: normalize, diff and the cosmetic filter on before/after page texts. No model.
- classify: changes go through the classify stage (prompt, schema, evidence check).
- cluster: candidate events go through the cluster stage (entities and embeddings).
- relevance: events go through the score stage against one profile.

Each model-backed section runs the stage itself, on a temporary database, through
`pipeline.start_run`, so the numbers measure what Radar does, not a copy of it. Without an
OpenAI key and `models.small` only the detect section runs. Cases are fictional.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import combinations
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine
from sqlmodel import Session, col, select

from radar import pipeline
from radar.db import repo
from radar.db.models import CandidateEvent, Change, Event, FeedItem, Run, Source
from radar.db.session import open_db
from radar.db.types import utcnow
from radar.detect.diff import detect
from radar.detect.normalize import compile_patterns, to_blocks
from radar.enums import (
    ChangeOutcome,
    EventType,
    EvidenceSide,
    FetchMethod,
    RunTrigger,
    SourceKind,
    SourceLabel,
    SourceStatus,
)
from radar.llm.client import LLMFactory
from radar.llm.evidence import quote_found
from radar.pipeline.registry import stage_named
from radar.profile import store as profile_store
from radar.settings import Settings

SECTIONS = ("detect", "classify", "cluster", "relevance")
NOISE = "noise"
LABELS = [t.value for t in EventType] + [NOISE]


@dataclass
class Section:
    name: str
    cases: int
    metrics: list[tuple[str, str]] = field(default_factory=list)  # (metric, value)
    misses: list[str] = field(default_factory=list)  # one line per wrong case
    tables: list[str] = field(default_factory=list)  # extra markdown
    skipped: str | None = None


@dataclass
class EvalReport:
    sections: list[Section]
    models: dict[str, str | None]
    cost_usd: float = 0.0

    @property
    def cases(self) -> int:
        return sum(s.cases for s in self.sections)


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text())


def _pct(n: int, d: int) -> str:
    return f"{100 * n / d:.0f}% ({n}/{d})" if d else "n/a"


# --- detect ---------------------------------------------------------------------------------


def eval_detect(cases: list[dict[str, Any]], settings: Settings) -> Section:
    patterns = compile_patterns(settings.detect.ignore_patterns)
    section = Section("detect", len(cases))
    tp = fp = fn = tn = 0  # positive = "a real change"
    for case in cases:
        before = to_blocks(case["before"], patterns)
        after = to_blocks(case["after"], patterns)
        result = detect(before, after, min_chars=settings.detect.min_chars)
        predicted = "change" if result.changed else "cosmetic"
        expected = case["expected"]
        if expected == "change":
            tp, fn = tp + (predicted == "change"), fn + (predicted != "change")
        else:
            tn, fp = tn + (predicted == "cosmetic"), fp + (predicted != "cosmetic")
        if predicted != expected:
            section.misses.append(
                f"{case['id']}: expected {expected}, got {predicted} ({result.outcome.value})"
            )
    section.metrics = [
        ("Accuracy", _pct(tp + tn, len(cases))),
        ("Cosmetic filter precision (dropped diffs that were cosmetic)", _pct(tn, tn + fn)),
        ("Real changes kept (recall)", _pct(tp, tp + fn)),
        ("Cosmetic diffs dropped", _pct(tn, tn + fp)),
    ]
    return section


# --- helpers for model-backed sections ------------------------------------------------------


@dataclass
class _Env:
    engine: Engine
    settings: Settings
    llm_factory: LLMFactory
    run_ids: list[int] = field(default_factory=list)

    def run(self, stage: str) -> None:
        run_id = pipeline.start_run(
            self.engine, self.settings, trigger=RunTrigger.MANUAL, background=False,
            stages=[stage_named(stage)], llm_factory=self.llm_factory,
        )  # fmt: skip
        assert run_id is not None
        self.run_ids.append(run_id)

    def cost(self) -> float:
        with Session(self.engine) as session:
            runs = session.exec(select(Run).where(col(Run.id).in_(self.run_ids))).all()
            return sum(r.cost_usd for r in runs)


def _competitors(session: Session, names: dict[str, str]) -> dict[str, int]:
    ids: dict[str, int] = {}
    for name, domain in names.items():
        c = repo.add_competitor(session, name=name, domain=domain)
        assert c.id is not None
        ids[name] = c.id
    return ids


def _source(
    session: Session, competitor_id: int, domain: str, label: str, kind: str, key: str
) -> Source:
    kind_ = SourceKind(kind)
    method = FetchMethod.RSS if kind_ in (SourceKind.FEED, SourceKind.NEWS) else FetchMethod.PAGE
    return repo.add_source(
        session, competitor_id=competitor_id, url=f"https://{domain}/{label}/{key}",
        kind=kind_, method=method, label=SourceLabel(label), status=SourceStatus.APPROVED,
    )  # fmt: skip


def _f1(pairs: list[tuple[str, str]], label: str) -> tuple[float, int]:
    tp = sum(e == label and p == label for e, p in pairs)
    fp = sum(e != label and p == label for e, p in pairs)
    fn = sum(e == label and p != label for e, p in pairs)
    support = tp + fn
    if tp == 0:
        return 0.0, support
    precision, recall = tp / (tp + fp), tp / (tp + fn)
    return 2 * precision * recall / (precision + recall), support


# --- classify -------------------------------------------------------------------------------


def eval_classify(data: dict[str, Any], env: _Env) -> Section:
    cases: list[dict[str, Any]] = data["cases"]
    now = utcnow()
    change_case: dict[int, dict[str, Any]] = {}
    with Session(env.engine) as session:
        comp = _competitors(session, data["competitors"])
        for case in cases:
            domain = data["competitors"][case["competitor"]]
            src = _source(session, comp[case["competitor"]], domain, case["label"],
                          case["kind"], case["id"])  # fmt: skip
            assert src.id is not None
            item_id = None
            if case["kind"] in ("feed", "news"):
                item = FeedItem(source_id=src.id, guid=case["id"], url=src.url,
                                title=case.get("title", ""), publisher=case.get("publisher"),
                                published_at=now - timedelta(days=1))  # fmt: skip
                session.add(item)
                session.flush()
                item_id = item.id
            added, removed = case.get("added", "").strip(), case.get("removed", "").strip()
            change = Change(source_id=src.id, feed_item_id=item_id, added_text=added,
                            removed_text=removed, size=len(added) + len(removed),
                            detected_at=now)  # fmt: skip
            session.add(change)
            session.flush()
            assert change.id is not None
            change_case[change.id] = case
        session.commit()

    env.run("classify")

    section = Section("classify", len(cases))
    pairs: list[tuple[str, str]] = []
    sides_ok = sides = kept = verbatim = dropped = 0
    with Session(env.engine) as session:
        for change_id, case in change_case.items():
            row = session.get(Change, change_id)
            assert row is not None
            change_row = row
            expected = case["expected_type"]
            candidate = session.exec(
                select(CandidateEvent).where(CandidateEvent.change_id == change_id)
            ).first()
            if change_row.outcome is ChangeOutcome.EVENT and candidate is not None:
                predicted = candidate.event_type.value
                kept += 1
                text = (
                    change_row.added_text
                    if candidate.evidence_side is EvidenceSide.ADDED
                    else change_row.removed_text
                )
                verbatim += quote_found(candidate.evidence_quote, text)
                if expected != NOISE:
                    sides += 1
                    want = case.get("expected_side", "added")
                    sides_ok += candidate.evidence_side.value == want
                    if candidate.evidence_side.value != want:
                        got = candidate.evidence_side.value
                        section.misses.append(f"{case['id']}: evidence from {got}, expected {want}")
            elif change_row.outcome is ChangeOutcome.NOISE:
                predicted = NOISE
            else:
                predicted = change_row.outcome.value  # no_evidence, refused, or pending (failed)
                dropped += change_row.outcome is ChangeOutcome.NO_EVIDENCE
            pairs.append((expected, predicted))
            if predicted != expected:
                section.misses.append(f"{case['id']}: expected {expected}, got {predicted}")
    correct = sum(e == p for e, p in pairs)
    section.metrics = [
        ("Type accuracy (noise included)", _pct(correct, len(pairs))),
        ("Macro F1 over types", f"{_macro_f1(pairs):.2f}"),
        ("Evidence side correct", _pct(sides_ok, sides)),
        ("Kept events quoting the source verbatim (groundedness)", _pct(verbatim, kept)),
        ("Dropped by the evidence check", str(dropped)),
    ]
    rows = ["| Type | F1 | Cases |", "| --- | --- | --- |"]
    for label in LABELS:
        f1, support = _f1(pairs, label)
        if support:
            rows.append(f"| {label} | {f1:.2f} | {support} |")
    section.tables.append("\n".join(rows))
    return section


def _macro_f1(pairs: list[tuple[str, str]]) -> float:
    scores = [f1 for label in LABELS for f1, support in [_f1(pairs, label)] if support]
    return sum(scores) / len(scores) if scores else 0.0


# --- cluster --------------------------------------------------------------------------------


def eval_cluster(data: dict[str, Any], env: _Env) -> Section:
    cases: list[dict[str, Any]] = data["candidates"]
    start = utcnow() - timedelta(days=3)
    by_candidate: dict[int, dict[str, Any]] = {}
    with Session(env.engine) as session:
        comp = _competitors(session, data["competitors"])
        sources: dict[tuple[str, str], Source] = {}
        for i, case in enumerate(cases):
            key = (case["competitor"], case["source"])
            if key not in sources:
                label, kind = _cluster_source(case["source"])
                domain = data["competitors"][case["competitor"]]
                sources[key] = _source(session, comp[case["competitor"]], domain, label, kind,
                                       case["source"])  # fmt: skip
            src = sources[key]
            assert src.id is not None
            text = f"{case['title']}. {case['summary']}"
            change = Change(source_id=src.id, added_text=text, size=len(text),
                            outcome=ChangeOutcome.EVENT,
                            detected_at=start + timedelta(minutes=10 * i))  # fmt: skip
            session.add(change)
            session.flush()
            assert change.id is not None
            entities = {k: case.get("entities", {}).get(k, []) for k in
                        ("features", "partners", "regions", "plans", "prices")}  # fmt: skip
            candidate = CandidateEvent(change_id=change.id, event_type=EventType(case["type"]),
                                       title=case["title"], summary=case["summary"],
                                       entities_json=json.dumps(entities),
                                       evidence_quote=case["title"],
                                       prompt_version="eval")  # fmt: skip
            session.add(candidate)
            session.flush()
            assert candidate.id is not None
            by_candidate[candidate.id] = case
        session.commit()

    env.run("cluster")

    with Session(env.engine) as session:
        event_of = {
            cid: session.get(CandidateEvent, cid).event_id  # type: ignore[union-attr]
            for cid in by_candidate
        }
    tp = fp = fn = 0
    for a, b in combinations(by_candidate, 2):
        same_story = by_candidate[a]["story"] == by_candidate[b]["story"]
        merged = event_of[a] is not None and event_of[a] == event_of[b]
        tp += same_story and merged
        fp += merged and not same_story
        fn += same_story and not merged
    section = Section("cluster", len(cases))
    stories = len({c["story"] for c in cases})
    events = len({e for e in event_of.values() if e is not None})
    section.metrics = [
        ("Pairwise precision (merged pairs that are one story)", _pct(tp, tp + fp)),
        ("Pairwise recall (same-story pairs merged)", _pct(tp, tp + fn)),
        ("Events made / stories", f"{events} / {stories}"),
        ("Embeddings", "on" if env.settings.models.embedding else "off (entities only)"),
    ]
    groups: dict[int | None, list[str]] = {}
    for cid, case in by_candidate.items():
        groups.setdefault(event_of[cid], []).append(f"{case['id']} ({case['story']})")
    for members in groups.values():
        stories_in = {m.split("(")[1] for m in members}
        if len(stories_in) > 1:
            section.misses.append("merged different stories: " + ", ".join(members))
    for story in sorted({c["story"] for c in cases}):
        ids = [cid for cid, c in by_candidate.items() if c["story"] == story]
        if len({event_of[i] for i in ids}) > 1:
            names = ", ".join(by_candidate[i]["id"] for i in ids)
            section.misses.append(f"split story {story}: {names}")
    return section


def _cluster_source(source: str) -> tuple[str, str]:
    return {
        "changelog": ("changelog", "page"),
        "blog": ("blog", "feed"),
        "news": ("news_search", "news"),
        "newsroom": ("newsroom", "feed"),
        "pricing": ("pricing", "pricing"),
    }[source]


# --- relevance ------------------------------------------------------------------------------


def eval_relevance(data: dict[str, Any], env: _Env) -> Section:
    cases: list[dict[str, Any]] = data["events"]
    profile_store.save(env.engine, env.settings, data["profile"])
    now = utcnow() - timedelta(hours=1)
    by_event: dict[int, dict[str, Any]] = {}
    with Session(env.engine) as session:
        comp = _competitors(session, data["competitors"])
        for case in cases:
            event = Event(competitor_id=comp[case["competitor"]],
                          event_type=EventType(case["type"]), title=case["title"],
                          summary=case["summary"], credibility=1.0, first_seen_at=now,
                          updated_at=now)  # fmt: skip
            session.add(event)
            session.flush()
            assert event.id is not None
            by_event[event.id] = case
        session.commit()

    env.run("score")

    with Session(env.engine) as session:
        scores: dict[str, int] = {
            by_event[e.id]["id"]: e.score if e.score is not None else -1
            for e in session.exec(select(Event)).all()
            if e.id in by_event
        }
    ranked = sorted(scores, key=lambda i: -scores[i])
    human = list(data["top5"])
    hits = len(set(ranked[:5]) & set(human))
    section = Section("relevance", len(cases))
    section.metrics = [("Top-5 agreement with the human ranking", _pct(hits, 5))]
    rows = ["| Event | Score | Human top 5 |", "| --- | --- | --- |"]
    titles = {c["id"]: c["title"] for c in cases}
    for i in ranked:
        rows.append(f"| {titles[i]} | {scores[i]} | {'yes' if i in human else ''} |")
    section.tables.append("\n".join(rows))
    for i in human:
        if i not in ranked[:5]:
            section.misses.append(f"{i}: in the human top 5, ranked {ranked.index(i) + 1}")
    return section


# --- running and reporting ------------------------------------------------------------------


def run_evals(
    cases_dir: Path,
    settings: Settings,
    *,
    llm_factory: LLMFactory | None,
    only: Sequence[str] = SECTIONS,
    progress: Callable[[str], None] = lambda _: None,
) -> EvalReport:
    """Run the chosen sections. With llm_factory=None, model-backed sections are skipped."""
    models = {
        "small": settings.models.small,
        "balanced": settings.models.balanced,
        "embedding": settings.models.embedding,
    }
    report = EvalReport(sections=[], models=models)
    if "detect" in only:
        progress("detect")
        report.sections.append(eval_detect(_load(cases_dir / "detect.yaml"), settings))
    model_sections = [s for s in SECTIONS[1:] if s in only]
    if not model_sections:
        return report
    if llm_factory is None:
        for name in model_sections:
            data = _load(cases_dir / f"{name}.yaml")
            n = len(data.get("cases") or data.get("candidates") or data.get("events") or [])
            report.sections.append(
                Section(name, n, skipped="needs OPENAI_API_KEY in .env and models.small")
            )
        return report
    runners = {"classify": eval_classify, "cluster": eval_cluster, "relevance": eval_relevance}
    with tempfile.TemporaryDirectory(prefix="radar-eval-") as tmp:
        for name in model_sections:
            progress(name)
            # A fresh database per section, so sections never see each other's rows.
            data_dir = Path(tmp) / name
            section_settings = settings.model_copy(update={"data_dir": data_dir})
            engine = open_db(data_dir / "radar.db")
            env = _Env(engine, section_settings, llm_factory)
            try:
                report.sections.append(runners[name](_load(cases_dir / f"{name}.yaml"), env))
                report.cost_usd += env.cost()
            finally:
                engine.dispose()
    return report


def to_markdown(report: EvalReport, *, date: str) -> str:
    models = ", ".join(f"{k}: `{v}`" for k, v in report.models.items() if v) or "none"
    lines = [
        "# Eval results",
        "",
        f"Run on {date} over {report.cases} labelled cases (fictional companies). "
        f"Models: {models}. OpenAI cost: USD {report.cost_usd:.4f}.",
        "Run again with `radar eval`. Cases are in `evals/cases/`.",
        "",
        "## Summary",
        "",
        "| Section | Metric | Result |",
        "| --- | --- | --- |",
    ]
    for s in report.sections:
        if s.skipped:
            lines.append(f"| {s.name} | (skipped) | {s.skipped} |")
        for metric, value in s.metrics:
            lines.append(f"| {s.name} | {metric} | {value} |")
    for s in report.sections:
        if s.skipped:
            continue
        lines += ["", f"## {s.name.capitalize()} ({s.cases} cases)", ""]
        for table in s.tables:
            lines += [table, ""]
        if s.misses:
            lines.append("Misses:")
            lines += [f"- {m}" for m in s.misses]
        else:
            lines.append("No misses.")
    return "\n".join(lines) + "\n"
