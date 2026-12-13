from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from radar.cli import app

REPO = Path(__file__).resolve().parents[1]
runner = CliRunner()


def test_init_creates_data_db_and_profile(tmp_path: Path) -> None:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "data" / "radar.db").exists()
    assert (tmp_path / "data" / "snapshots").is_dir()
    assert (tmp_path / "data" / "logs").is_dir()
    profile = tmp_path / "data" / "profile.md"
    assert profile.read_text(encoding="utf-8").startswith("# My product")

    # Second run migrates nothing and keeps the user's profile.
    profile.write_text("We sell invoicing.\n", encoding="utf-8")
    again = runner.invoke(app, ["init"])
    assert again.exit_code == 0, again.output
    assert "Profile kept" in again.output
    assert profile.read_text(encoding="utf-8") == "We sell invoicing.\n"


def test_init_rejects_invalid_config(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text("weights: {feature: 9}\n", encoding="utf-8")
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 2
    assert "weights.feature" in result.output


def test_config_option(tmp_path: Path) -> None:
    other = tmp_path / "client-a.yaml"
    other.write_text("data_dir: client-a\n", encoding="utf-8")
    result = runner.invoke(app, ["--config", str(other), "init"])
    assert result.exit_code == 0, result.output
    assert (tmp_path / "client-a" / "radar.db").exists()


def test_doctor_offline_exit_code(tmp_path: Path) -> None:
    result = runner.invoke(app, ["doctor", "--offline"])
    assert result.exit_code == 1  # no database, no API key, no link secret
    assert "Database" in result.output
    assert "failed" in result.output


def test_competitor_and_source_commands(tmp_path: Path) -> None:
    assert (
        runner.invoke(app, ["competitor", "add", "Acme", "acme.io", "--priority", "high"]).exit_code
        == 0
    )
    listed = runner.invoke(app, ["competitor", "list"])
    assert "acme.io" in listed.output and "high" in listed.output

    dup = runner.invoke(app, ["competitor", "add", "Acme", "www.acme.io"])
    assert dup.exit_code == 1 and "already" in dup.output

    assert runner.invoke(app, ["competitor", "pause", "1"]).exit_code == 0
    assert "paused" in runner.invoke(app, ["competitor", "list"]).output

    empty = runner.invoke(app, ["source", "list", "1"])
    assert "No sources yet" in empty.output
    missing = runner.invoke(app, ["source", "list", "99"])
    assert missing.exit_code == 1

    assert runner.invoke(app, ["competitor", "remove", "1", "--yes"]).exit_code == 0
    assert "No competitors yet" in runner.invoke(app, ["competitor", "list"]).output


def test_run_with_nothing_due(tmp_path: Path) -> None:
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 0, result.output
    assert "fetch" in result.output and "0/0" in result.output
    assert "detect" in result.output
    assert "done" in result.output


def test_stage_command(tmp_path: Path) -> None:
    ok = runner.invoke(app, ["stage", "detect"])
    assert ok.exit_code == 0, ok.output
    assert "detect" in ok.output and "fetch" not in ok.output
    unknown = runner.invoke(app, ["stage", "nope"])
    assert (
        unknown.exit_code == 1
        and "stages: discover, fetch, detect, classify, cluster, score, notify" in unknown.output
    )


def test_packaged_profile_template_matches_example() -> None:
    packaged = REPO / "src" / "radar" / "profile" / "template.md"
    assert packaged.read_text(encoding="utf-8") == (REPO / "profile.example.md").read_text(
        encoding="utf-8"
    )


def test_recipient_commands_without_email_setup(tmp_path: Path) -> None:
    added = runner.invoke(app, ["recipient", "add", "a@example.com"])
    assert added.exit_code == 0, added.output
    assert "confirmation was not sent" in added.output and "smtp.host" in added.output
    listed = runner.invoke(app, ["recipient", "list"])
    assert "a@example.com" in listed.output and "pending confirmation" in listed.output
    assert runner.invoke(app, ["recipient", "add", "nope"]).exit_code == 1
    resend = runner.invoke(app, ["recipient", "resend", "1"])
    assert resend.exit_code == 1 and "Email is not set up" in resend.output
    assert runner.invoke(app, ["recipient", "remove", "1", "--yes"]).exit_code == 0


def test_recipient_test_instant_needs_email_setup() -> None:
    result = runner.invoke(app, ["recipient", "test", "1", "--instant"])
    assert result.exit_code == 1
