"""Runner and run lock: resume, retries, cancel, one run at a time, stale takeover."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from sqlalchemy import Engine
from sqlmodel import Session, select

from radar import pipeline
from radar.db.models import Run, StageItem
from radar.db.types import utcnow
from radar.enums import ItemStatus, RunStatus, RunTrigger
from radar.pipeline import lock
from radar.pipeline.runner import Runner
from radar.settings import Settings
from radar.stages.base import StageContext, StageResult
from tests.fakeweb import FakeWeb


class FakeStage:
    name = "fake"
    version = "1"
    needs_llm = False
    needs_mailer = False

    def __init__(self, keys: list[str], *, fail_times: dict[str, int] | None = None) -> None:
        self.keys = keys
        self.fail_times = dict(fail_times or {})
        self.processed: list[str] = []

    def pending(self, session: Session, run: Run, ctx: StageContext) -> list[str]:
        return self.keys

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        if self.fail_times.get(item_key, 0) > 0:
            self.fail_times[item_key] -= 1
            raise RuntimeError("boom")
        self.processed.append(item_key)
        return StageResult(ok=True)


def new_run(engine: Engine, *, cancel: bool = False) -> int:
    with Session(engine) as s:
        r = Run(trigger=RunTrigger.MANUAL, cancel_requested=cancel)
        s.add(r)
        s.commit()
        assert r.id is not None
        return r.id


def execute(engine: Engine, tmp_path: Path, stage: FakeStage, run_id: int) -> RunStatus:
    settings = Settings(data_dir=tmp_path / "data")
    assert lock.try_acquire(engine, run_id)
    runner = Runner(engine, settings, [stage], fetcher_factory=FakeWeb().factory(), retry_backoff=0)
    return asyncio.run(runner.execute(run_id))


def test_items_done_for_this_version_are_skipped(engine: Engine, tmp_path: Path) -> None:
    run_id = new_run(engine)
    with Session(engine) as s:
        s.add(StageItem(stage="fake", stage_version="1", item_key="a", status=ItemStatus.DONE))
        s.add(StageItem(stage="fake", stage_version="0", item_key="b", status=ItemStatus.DONE))
        s.commit()
    stage = FakeStage(["a", "b", "c"])
    assert execute(engine, tmp_path, stage, run_id) is RunStatus.DONE
    assert sorted(stage.processed) == ["b", "c"]


def test_errors_are_retried_twice_then_failed(engine: Engine, tmp_path: Path) -> None:
    stage = FakeStage(["flaky", "broken"], fail_times={"flaky": 1, "broken": 99})
    status = execute(engine, tmp_path, stage, new_run(engine))
    assert status is RunStatus.PARTIAL
    with Session(engine) as s:
        items = {i.item_key: i for i in s.exec(select(StageItem)).all()}
    assert (items["flaky"].status, items["flaky"].attempts) == (ItemStatus.DONE, 2)
    assert (items["broken"].status, items["broken"].attempts) == (ItemStatus.FAILED, 3)
    assert items["broken"].error is not None and "boom" in items["broken"].error


def test_failed_item_is_retried_by_the_next_run(engine: Engine, tmp_path: Path) -> None:
    stage = FakeStage(["x"], fail_times={"x": 3})
    execute(engine, tmp_path, stage, new_run(engine))
    assert stage.processed == []
    execute(engine, tmp_path, stage, new_run(engine))
    assert stage.processed == ["x"]


def test_cancel_before_start(engine: Engine, tmp_path: Path) -> None:
    stage = FakeStage(["a"])
    assert execute(engine, tmp_path, stage, new_run(engine, cancel=True)) is RunStatus.CANCELLED
    assert stage.processed == []


def test_lock_released_after_run(engine: Engine, tmp_path: Path) -> None:
    run_id = new_run(engine)
    execute(engine, tmp_path, FakeStage([]), run_id)
    assert lock.current_holder(engine) is None


def test_one_run_at_a_time(engine: Engine, tmp_path: Path) -> None:
    first = new_run(engine)
    assert lock.try_acquire(engine, first)
    settings = Settings(data_dir=tmp_path / "data")
    assert (
        pipeline.start_run(engine, settings, trigger=RunTrigger.SCHEDULED, background=False) is None
    )
    with Session(engine) as s:
        assert len(s.exec(select(Run)).all()) == 1  # the refused run left no row


def test_stale_lock_is_taken_over_and_old_run_interrupted(engine: Engine) -> None:
    old = new_run(engine)
    assert lock.try_acquire(engine, old, now=utcnow() - timedelta(minutes=10))
    new = new_run(engine)
    assert lock.try_acquire(engine, new)
    with Session(engine) as s:
        old_run = s.get(Run, old)
        assert old_run is not None and old_run.status is RunStatus.INTERRUPTED
    assert lock.current_holder(engine) == new


def test_live_lock_is_not_taken_over(engine: Engine) -> None:
    holder = new_run(engine)
    assert lock.try_acquire(engine, holder)
    assert not lock.try_acquire(engine, new_run(engine))
    assert lock.heartbeat(engine, holder)


def test_background_run_finishes(engine: Engine, tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path / "data")
    run_id = pipeline.start_run(
        engine, settings, trigger=RunTrigger.MANUAL, fetcher_factory=FakeWeb().factory()
    )
    assert run_id is not None
    for _ in range(100):
        progress = pipeline.run_progress(engine, run_id)
        if progress and not progress.running:
            break
        asyncio.run(asyncio.sleep(0.05))
    progress = pipeline.run_progress(engine, run_id)
    assert progress is not None and progress.run.status is RunStatus.DONE
    assert [s.stage for s in progress.stages] == [
        "discover",
        "fetch",
        "detect",
        "classify",
        "cluster",
        "score",
        "notify",
    ]


class SerialStage(FakeStage):
    """Records overlap: items sharing a serial key must never run at the same time."""

    def __init__(self, keys: list[str]) -> None:
        super().__init__(keys)
        self.running: dict[str, int] = {}
        self.overlap: list[str] = []
        self.concurrent_groups = 0

    def serial_key(self, item_key: str) -> str:
        return item_key.split("-")[0]

    async def process(self, item_key: str, ctx: StageContext) -> StageResult:
        group = self.serial_key(item_key)
        if self.running.get(group):
            self.overlap.append(item_key)
        self.running[group] = self.running.get(group, 0) + 1
        self.concurrent_groups = max(
            self.concurrent_groups, sum(1 for v in self.running.values() if v)
        )
        await asyncio.sleep(0.01)
        self.running[group] -= 1
        self.processed.append(item_key)
        return StageResult(ok=True)


def test_serial_key_runs_a_group_in_order_one_at_a_time(engine: Engine, tmp_path: Path) -> None:
    stage = SerialStage(["a-1", "b-1", "a-2", "a-3", "b-2"])
    assert execute(engine, tmp_path, stage, new_run(engine)) is RunStatus.DONE
    assert stage.overlap == []
    assert [k for k in stage.processed if k.startswith("a")] == ["a-1", "a-2", "a-3"]
    assert stage.concurrent_groups == 2  # different keys still run side by side
