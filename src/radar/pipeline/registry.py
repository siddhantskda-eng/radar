"""The ordered list of stages a run executes."""

from __future__ import annotations

from radar.stages.base import Stage
from radar.stages.classify import ClassifyStage
from radar.stages.cluster import ClusterStage
from radar.stages.detect import DetectStage
from radar.stages.discover import DiscoverStage
from radar.stages.fetch import FetchStage
from radar.stages.notify import NotifyStage
from radar.stages.score import ScoreStage


def default_stages() -> list[Stage]:
    # Discover runs only for competitors a run names (pipeline.discover); fetch only reads
    # approved sources, so what it proposes waits for the user.
    return [
        DiscoverStage(),
        FetchStage(),
        DetectStage(),
        ClassifyStage(),
        ClusterStage(),
        ScoreStage(),
        NotifyStage(),
    ]


def stage_named(name: str) -> Stage:
    for stage in default_stages():
        if stage.name == name:
            return stage
    known = ", ".join(s.name for s in default_stages())
    raise KeyError(f"no stage {name!r}; stages: {known}")
