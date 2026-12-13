"""Profile store: template, versions on save and on hand edits, weights, restore."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine

from radar.enums import EventType
from radar.profile import store
from radar.settings import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=tmp_path / "data")


def test_template_and_config_weights_seed_the_first_version(
    engine: Engine, settings: Settings
) -> None:
    profile = store.current(engine, settings)
    assert profile.text == store.template() and "## Key features" in profile.text
    assert profile.weight(EventType.FEATURE) == 3 and profile.weight(EventType.OTHER) == 0
    assert store.current(engine, settings).version_id == profile.version_id  # no new version
    assert (settings.data_dir / "profiles" / f"{profile.sha256}.md").exists()


def test_save_hand_edit_weights_and_restore(engine: Engine, settings: Settings) -> None:
    first = store.current(engine, settings)
    saved = store.save(engine, settings, "# Payouts\n\nMarketplace payouts.\n")
    assert saved.version_id != first.version_id
    assert settings.profile_path.read_text() == "# Payouts\n\nMarketplace payouts.\n"

    settings.profile_path.write_text("# Payouts\n\nEdited by hand.\n")
    edited = store.current(engine, settings)
    assert edited.version_id not in (first.version_id, saved.version_id)

    weighted = store.set_weights(engine, settings, {EventType.HIRING: 3})
    assert weighted.weight(EventType.HIRING) == 3 and weighted.text == edited.text
    assert weighted.version_id != edited.version_id
    assert store.current(engine, settings).weight(EventType.HIRING) == 3
    with pytest.raises(ValueError, match="0 \\(ignore\\) to 3"):
        store.set_weights(engine, settings, {EventType.HIRING: 4})

    restored = store.restore(engine, settings, saved.version_id)
    assert settings.profile_path.read_text() == "# Payouts\n\nMarketplace payouts.\n"
    assert store.current(engine, settings).version_id == restored.version_id == saved.version_id
    assert store.current(engine, settings).weight(EventType.HIRING) == 1  # that version's weights
    assert store.versions(engine)[0].id == saved.version_id


def test_empty_profile_is_refused(engine: Engine, settings: Settings) -> None:
    with pytest.raises(ValueError, match="empty"):
        store.save(engine, settings, "   \n")
