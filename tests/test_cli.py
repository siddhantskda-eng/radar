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


def test_packaged_profile_template_matches_example() -> None:
    packaged = REPO / "src" / "radar" / "profile" / "template.md"
    assert packaged.read_text(encoding="utf-8") == (REPO / "profile.example.md").read_text(
        encoding="utf-8"
    )
