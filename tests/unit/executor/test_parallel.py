"""Tests for the pure parallel lifecycle scheduling primitives."""

from __future__ import annotations

import random
from concurrent.futures import Future
from typing import TYPE_CHECKING

import pytest
from craft_parts.executor import parallel
from craft_parts.executor.parallel import OrderedEmitter, Outcome, Scheduler

if TYPE_CHECKING:
    from pathlib import Path


class ScriptedPool:
    """Complete outstanding futures in a deterministic scripted order."""

    def __init__(self, monkeypatch, script=None):
        self._script = list(script or [])
        self._outstanding: dict[int, Future[Outcome]] = {}
        self.launched: list[int] = []
        monkeypatch.setattr(parallel, "wait", self.wait)

    def launch(self, index: int) -> Future[Outcome]:
        future: Future[Outcome] = Future()
        self._outstanding[index] = future
        self.launched.append(index)
        return future

    def wait(self, futures, return_when=None):
        assert return_when is parallel.FIRST_COMPLETED
        index, ok = next(
            (
                (candidate, success)
                for candidate, success in self._script
                if candidate in self._outstanding
            ),
            (next(iter(self._outstanding)), True),
        )
        self._script = [item for item in self._script if item != (index, ok)]
        future = self._outstanding.pop(index)
        future.set_result(Outcome(index, ok=ok))
        return {future}, set()


def test_serial_lowest_runs_random_backward_dags_in_order(monkeypatch) -> None:
    rng = random.Random(42)  # noqa: S311 - deterministic test data
    for _ in range(50):
        count = rng.randint(1, 12)
        prerequisites = [set() for _ in range(count)]
        for index in range(count):
            for earlier in range(index):
                if rng.random() < 0.25:
                    prerequisites[index].add(earlier)
        pool = ScriptedPool(monkeypatch)
        outcomes = Scheduler(prerequisites, slots=1).run(pool.launch)
        assert pool.launched == list(range(count))
        assert all(outcome is not None and outcome.ok for outcome in outcomes)


def test_slots_bound(monkeypatch) -> None:
    pool = ScriptedPool(monkeypatch)
    running = 0
    peak = 0

    def launch(index):
        nonlocal peak, running
        running += 1
        peak = max(peak, running)
        return pool.launch(index)

    def on_done(outcome):
        nonlocal running
        running -= 1

    Scheduler([set() for _ in range(10)], slots=3).run(launch, on_done)
    assert peak == 3


def test_failure_drain_keeps_lower_ready_actions(monkeypatch) -> None:
    pool = ScriptedPool(
        monkeypatch, script=[(0, True), (1, True), (4, False), (2, True), (3, True)]
    )
    outcomes = Scheduler([set() for _ in range(6)], slots=3).run(pool.launch)
    assert outcomes[4] is not None
    assert not outcomes[4].ok
    assert outcomes[3] is not None
    assert outcomes[3].ok
    assert outcomes[5] is None


def test_any_policy_runs_every_action(monkeypatch) -> None:
    pool = ScriptedPool(monkeypatch)
    outcomes = Scheduler([set() for _ in range(8)], slots=2, policy="any").run(
        pool.launch
    )
    assert sorted(pool.launched) == list(range(8))
    assert all(outcome is not None and outcome.ok for outcome in outcomes)


def test_forward_prerequisite_is_rejected() -> None:
    with pytest.raises(ValueError, match="forward prerequisite"):
        Scheduler([{1}, set()], slots=2)


def test_emitter_orders_output(tmp_path: Path) -> None:
    written = []
    emitter = OrderedEmitter(
        4, lambda index, out, err: written.append((index, out, err))
    )
    for index in (2, 0, 1, 3):
        out_path = tmp_path / f"{index}.out"
        err_path = tmp_path / f"{index}.err"
        out_path.write_text(f"o{index}")
        err_path.write_text(f"e{index}")
        emitter.add(Outcome(index, ok=True, out_path=out_path, err_path=err_path))
    emitter.close()
    assert written == [(i, f"o{i}", f"e{i}") for i in range(4)]


def test_emitter_stops_at_failure(tmp_path: Path) -> None:
    written = []
    emitter = OrderedEmitter(4, lambda index, out, err: written.append(index))
    emitter.add(Outcome(2, ok=False))
    emitter.add(Outcome(0, ok=True))
    emitter.add(Outcome(1, ok=True))
    emitter.add(Outcome(3, ok=True))
    emitter.close()
    assert written == [0, 1, 2]
