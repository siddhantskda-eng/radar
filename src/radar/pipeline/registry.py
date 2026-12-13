"""The ordered list of stages a run executes. Later build steps append cluster, score, …"""

from __future__ import annotations

from radar.stages.base import Stage
from radar.stages.classify import ClassifyStage
from radar.stages.detect import DetectStage
from radar.stages.fetch import FetchStage


def default_stages() -> list[Stage]:
    return [FetchStage(), DetectStage(), ClassifyStage()]


def stage_named(name: str) -> Stage:
    for stage in default_stages():
        if stage.name == name:
            return stage
    known = ", ".join(s.name for s in default_stages())
    raise KeyError(f"no stage {name!r}; stages: {known}")
