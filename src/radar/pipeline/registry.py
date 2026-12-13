"""The ordered list of stages a run executes. Later build steps append detect, classify, …"""

from __future__ import annotations

from radar.stages.base import Stage
from radar.stages.fetch import FetchStage


def default_stages() -> list[Stage]:
    return [FetchStage()]
