"""The eval harness on the real cases, with a fake model: metrics, misses, the report and
the command. The model's quality is not tested here; `radar eval` measures that."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from radar import evals
from radar.cli import app
from radar.llm.schemas import ChangeClassification, Relevance
from radar.settings import Settings
from tests import fakellm
from tests.fakellm import FakeBackend, classification, relevance

CASES = Path(__file__).resolve().parents[1] / "evals" / "cases"
WRONG = "cls-10-campaign-event"  # the fake answers this one as a feature


def cases() -> list[dict[str, Any]]:
    data: dict[str, Any] = yaml.safe_load((CASES / "classify.yaml").read_text())
    return list(data["cases"])


def oracle(text: str) -> ChangeClassification:
    """Answer as the labels say (one case wrong), quoting the right side verbatim."""
    for case in cases():
        side = case.get("expected_side", "added")
        body = (case.get(side) or case.get("added") or "").strip()
        if body and body.splitlines()[0] in text:
            kind = case["expected_type"]
            if case["id"] == WRONG:
                kind = "feature"
            quote = max(body.splitlines(), key=len)[:200]
            return classification(event_type=kind, evidence_quote=quote,
                                  evidence_side=side if kind != "noise" else "added")  # fmt: skip
    raise AssertionError(f"no case for input: {text[:200]}")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data",  # type: ignore[arg-type]
                    models={"small": "small-model", "embedding": "embed-model"})  # fmt: skip


def test_detect_cases_all_pass_offline(settings: Settings) -> None:
    report = evals.run_evals(CASES, settings, llm_factory=None)
    detect, *skipped = report.sections
    assert detect.misses == []
    assert dict(detect.metrics)["Accuracy"] == "100% (20/20)"
    assert [s.name for s in skipped] == ["classify", "cluster", "relevance"]
    assert all(s.skipped for s in skipped)
    assert report.cases >= 80


def test_model_sections_with_a_fake_model(settings: Settings) -> None:
    backend = FakeBackend(oracle)
    top5 = yaml.safe_load((CASES / "relevance.yaml").read_text())
    human = {e["title"] for e in top5["events"] if e["id"] in top5["top5"]}

    def score(text: str) -> Relevance:
        return relevance(overlap=0.95 if any(t in text for t in human) else 0.05)

    backend.answers[Relevance] = score
    report = evals.run_evals(CASES, settings, llm_factory=fakellm.factory(backend),
                             only=["classify", "cluster", "relevance"])  # fmt: skip
    classify, cluster, rel = report.sections

    metrics = dict(classify.metrics)
    assert metrics["Type accuracy (noise included)"] == "98% (39/40)"
    assert metrics["Evidence side correct"] == "100% (34/34)"
    assert metrics["Kept events quoting the source verbatim (groundedness)"].startswith("100%")
    assert classify.misses == [f"{WRONG}: expected campaign, got feature"]
    assert "| campaign | 0.86 | 4 |" in classify.tables[0]

    assert cluster.cases == 16
    assert dict(cluster.metrics)["Embeddings"] == "on"
    assert dict(cluster.metrics)["Pairwise precision (merged pairs that are one story)"]

    assert dict(rel.metrics)["Top-5 agreement with the human ranking"] == "100% (5/5)"
    assert rel.misses == []

    text = evals.to_markdown(report, date="2026-12-13")
    assert text.startswith("# Eval results\n\nRun on 2026-12-13 over 66 labelled cases")
    assert "| classify | Type accuracy (noise included) | 98% (39/40) |" in text
    assert f"- {WRONG}: expected campaign, got feature" in text


def test_eval_command_offline(tmp_path: Path) -> None:
    out = tmp_path / "results.md"
    result = CliRunner().invoke(app, ["eval", "--cases", str(CASES), "--out", str(out)])
    assert result.exit_code == 0, result.output
    assert "detect     Accuracy: 100% (20/20)" in result.output
    assert "classify   skipped: needs OPENAI_API_KEY" in result.output
    assert out.read_text().startswith("# Eval results")
    bad = CliRunner().invoke(app, ["eval", "--cases", str(CASES), "--only", "vibes"])
    assert bad.exit_code == 1 and "Unknown section vibes" in bad.output
