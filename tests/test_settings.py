from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from radar.enums import DigestFrequency, EventType
from radar.settings import Secrets, Settings

REPO = Path(__file__).resolve().parents[1]


def write_config(tmp_path: Path, data: dict[str, object]) -> None:
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def test_defaults_without_config_file() -> None:
    s = Settings()
    assert s.alerts.instant_threshold == 70
    assert s.alerts.daily_cap == 5
    assert s.weights.for_type(EventType.FEATURE) == 3
    assert s.weights.for_type(EventType.OTHER) == 0
    assert s.digest.frequency is DigestFrequency.WEEKLY
    assert s.db_path == Path("data/radar.db")


def test_example_config_is_valid(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        (REPO / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    s = Settings()
    assert s.email.from_address == "alerts@your-domain.com"
    assert s.email.sender_domain == "your-domain.com"
    assert s.cluster.compatible_types == [
        EventType.FEATURE,
        EventType.CAMPAIGN,
        EventType.PARTNERSHIP,
    ]


def test_yaml_values_apply(tmp_path: Path) -> None:
    write_config(tmp_path, {"alerts": {"daily_cap": 3}, "email": {"from": "a@b.io"}})
    s = Settings()
    assert s.alerts.daily_cap == 3
    assert s.alerts.instant_threshold == 70  # untouched keys keep defaults
    assert s.email.from_address == "a@b.io"


def test_env_overrides_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"alerts": {"daily_cap": 3}})
    monkeypatch.setenv("RADAR_ALERTS__DAILY_CAP", "9")
    assert Settings().alerts.daily_cap == 9


@pytest.mark.parametrize(
    "data",
    [
        {"weights": {"feature": 4}},
        {"alerts": {"instant_threshold": 30, "digest_floor": 30}},
        {"scoring": {"type": 0.5}},  # no longer sums to 1
        {"detect": {"ignore_patterns": ["(unclosed"]}},
        {"digest": {"time": "25:00"}},
        {"schedule": {"timezone": "Mars/Olympus"}},
        {"email": {"from": "not-an-email"}},
        {"email": {"public_base_url": "ftp://x"}},
        {"alerts": {"unknown_key": 1}},
    ],
)
def test_invalid_config_is_rejected(tmp_path: Path, data: dict[str, object]) -> None:
    write_config(tmp_path, data)
    with pytest.raises(ValidationError):
        Settings()


def test_public_base_url_trailing_slash_removed(tmp_path: Path) -> None:
    write_config(tmp_path, {"email": {"public_base_url": "https://radar.example.org/"}})
    assert Settings().email.public_base_url == "https://radar.example.org"


def test_secrets_from_dotenv_and_blank_is_none(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-test\nLINK_SECRET=\n", encoding="utf-8")
    secrets = Secrets()
    assert secrets.openai_api_key is not None
    assert secrets.openai_api_key.get_secret_value() == "sk-test"
    assert secrets.link_secret is None
    assert "sk-test" not in repr(secrets)
