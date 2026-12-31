# -*- Mode:Python; indent-tabs-mode:nil; tab-width:4 -*-
#
# Copyright 2026 Canonical Ltd.
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License version 3 as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Tests for parallel lifecycle scheduling and slot execution."""

from __future__ import annotations

import os
import random
import sys
import time
from concurrent.futures import Future
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from craft_parts import ProjectVar, ProjectVarInfo
from craft_parts.parallel import scheduler
from craft_parts.parallel.footprints import Footprint
from craft_parts.parallel.scheduler import Outcome, Scheduler
from craft_parts.parallel.slot_executor import SlotExecutor, _mark_slot_output

if TYPE_CHECKING:
    from pathlib import Path


class ScriptedPool:
    """Complete outstanding futures in a deterministic scripted order."""

    def __init__(self, monkeypatch, script=None):
        self._script = list(script or [])
        self._outstanding: dict[int, Future[Outcome]] = {}
        self.launched: list[int] = []
        monkeypatch.setattr(scheduler, "wait", self.wait)

    def launch(self, index: int) -> Future[Outcome]:
        future: Future[Outcome] = Future()
        self._outstanding[index] = future
        self.launched.append(index)
        return future

    def wait(self, futures, return_when=None):
        assert return_when is scheduler.FIRST_COMPLETED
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


class _Part:
    def __init__(
        self,
        name: str,
        *,
        has_overlay: bool = False,
        organizes_to_overlay: bool = False,
        after: tuple[str, ...] = (),
    ) -> None:
        self.name = name
        self.has_overlay = has_overlay
        self.organizes_to_overlay = organizes_to_overlay
        self.spec = SimpleNamespace(after=list(after))
        self.dependencies = list(after)


def _part(
    name: str,
    *,
    has_overlay: bool = False,
    organizes_to_overlay: bool = False,
    after: tuple[str, ...] = (),
) -> _Part:
    return _Part(
        name,
        has_overlay=has_overlay,
        organizes_to_overlay=organizes_to_overlay,
        after=after,
    )


def _footprints(count: int) -> list[Footprint]:
    return [Footprint(reads=frozenset(), writes=frozenset()) for _ in range(count)]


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


def test_slot_executor_streams_worker_output(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="first"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="second"),
    ]

    class Executor:
        def execute(self, action):
            (tmp_path / f"{action.label}.pid").write_text(str(os.getpid()))
            os.write(1, f"{action.label}\n".encode())

    emitted = []
    context = SimpleNamespace(_executor=Executor())
    result = SlotExecutor(
        context,
        actions,
        [set(), {0}],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
        emit=lambda index, out, err: emitted.append((index, out, err)),
    ).run()

    assert [outcome.ok for outcome in result.outcomes if outcome is not None] == [
        True,
        True,
    ]
    assert emitted == [
        (0, "<slot 1> first\n", ""),
        (1, "<slot 1> second\n", ""),
    ]
    assert result.events == [
        ("start", 0),
        ("finish", 0),
        ("start", 1),
        ("finish", 1),
    ]
    parent_pid = os.getpid()
    for label in ("first", "second"):
        assert int((tmp_path / f"{label}.pid").read_text()) != parent_pid


def test_slot_executor_delivers_worker_output_while_action_runs(
    tmp_path: Path,
) -> None:
    ack = tmp_path / "ack"
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="live")

    class Executor:
        def execute(self, _action):
            os.write(1, b"live\n")
            deadline = time.monotonic() + 5
            while not ack.exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("output was not delivered live")
                time.sleep(0.01)

    emitted = []

    def emit(index, out, err):
        emitted.append((index, out, err))
        if out:
            ack.write_text(out)

    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [action],
        [set()],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
        emit=emit,
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    assert emitted == [(0, "<slot 1> live\n", "")]


def test_carriage_return_progress_is_delivered_before_action_finishes(
    tmp_path: Path,
) -> None:
    ack = tmp_path / "ack"
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"))

    def execute(_action):
        os.write(1, b"one\r")
        deadline = time.monotonic() + 5
        while not ack.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError("carriage-return progress was not delivered")
            time.sleep(0.01)
        os.write(1, b"\ntwo\rthree\n")

    emitted = []

    def emit(index, out, err):
        emitted.append((index, out, err))
        if "one" in out:
            ack.touch()

    result = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=execute)),
        [action],
        [set()],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
        emit=emit,
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    # "one" is released by the idle flush while the action still runs. The
    # carriage return stays inside its line, so a redraw stream that keeps
    # arriving ("two\rthree") is delivered as one line instead of each frame
    # becoming a permanent prefixed line.
    assert emitted == [
        (0, "<slot 1> one\r\n", ""),
        (0, "<slot 1> \n", ""),
        (0, "<slot 1> two\rthree\n", ""),
    ]


def test_slot_executor_raises_emit_failure_after_run_completes(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
    ]

    class Executor:
        def execute(self, action):
            # The worker is a forked process: record through the filesystem.
            (tmp_path / f"{action.label}.ran").touch()
            os.write(1, f"{action.label}\n".encode())

    def emit(_index, _out, _err):
        raise RuntimeError("emit failed")

    # A failing emit must not abort the scheduler mid-run: output is dropped
    # after the first failure, the remaining actions still execute, and the
    # error is raised once the run finishes.
    with pytest.raises(RuntimeError, match="emit failed"):
        SlotExecutor(
            SimpleNamespace(_executor=Executor()),
            actions,
            [set(), {0}],
            slots=1,
            log_dir=tmp_path / "logs",
            footprints=_footprints(2),
            emit=emit,
        ).run()

    assert (tmp_path / "a.ran").exists()
    assert (tmp_path / "b.ran").exists()


def test_slot_executor_runs_actions_concurrently(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
    ]

    class Executor:
        def execute(self, action):
            (tmp_path / f"{action.label}.started").write_text("started")
            deadline = time.monotonic() + 5
            while not (
                (tmp_path / "a.started").exists() and (tmp_path / "b.started").exists()
            ):
                if time.monotonic() >= deadline:
                    raise RuntimeError("actions did not overlap")
                time.sleep(0.01)

    context = SimpleNamespace(_executor=Executor())
    result = SlotExecutor(
        context,
        actions,
        [set(), set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert result.max_concurrent == 2


def test_slot_executor_records_worker_failure(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="fail"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="skip"),
    ]

    class Executor:
        def execute(self, action):
            if action.label == "fail":
                raise RuntimeError("worker failed")

    context = SimpleNamespace(_executor=Executor())
    result = SlotExecutor(
        context,
        actions,
        [set(), set()],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
    ).run()

    assert result.failure_index == 0
    assert result.outcomes[0] is not None
    assert result.outcomes[0].error_type == "RuntimeError"
    assert result.outcomes[0].error_message == "worker failed"
    assert result.outcomes[1] is None


def test_slot_executor_runs_overlay_step_in_parent(tmp_path: Path) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="OVERLAY"))
    executed = []

    class Executor:
        def execute(self, value, **_kwargs):
            executed.append(value)

    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(1),
    ).run()

    assert executed == [action]
    assert result.max_concurrent == 1


@pytest.mark.parametrize(
    ("part_name", "step_name"),
    [
        ("overlay", "BUILD"),
        ("overlay", "STAGE"),
        ("viewer", "BUILD"),
        ("organized", "STAGE"),
    ],
)
def test_slot_executor_serializes_overlay_touching_actions(
    tmp_path: Path, part_name: str, step_name: str
) -> None:
    overlay = _part("overlay", has_overlay=True)
    viewer = _part("viewer", after=("overlay",))
    organized = _part("organized", organizes_to_overlay=True)
    part_list = [overlay, viewer, organized]
    action = SimpleNamespace(
        part_name=part_name,
        step=SimpleNamespace(name=step_name),
    )
    executed = []

    def execute(value, **_kwargs):
        executed.append(value)

    context = SimpleNamespace(
        _executor=SimpleNamespace(_part_list=part_list, execute=execute)
    )

    result = SlotExecutor(
        context, [action], [set()], slots=2, log_dir=tmp_path, footprints=_footprints(1)
    ).run()

    assert executed == [action]
    assert result.max_concurrent == 1


def test_slot_executor_runs_plain_stage_action_in_worker(tmp_path: Path) -> None:
    # Stage footprints read "overlay" so stage is ordered after overlay
    # actions, but that ordering hint must not pin stage actions of plain
    # parts to the parent process.
    action = SimpleNamespace(
        part_name="plain",
        step=SimpleNamespace(name="STAGE"),
    )
    executed = []
    dispatched: list[tuple[int, int | None]] = []

    class Executor:
        _part_list = [_part("plain")]

        def execute(self, value, **_kwargs):
            executed.append(value)

    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=[
            Footprint(
                reads=frozenset({"overlay", "install:plain", "stage"}),
                writes=frozenset({"stage"}),
            )
        ],
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    assert executed == []  # executed in the worker process, not the parent
    assert dispatched == [(0, 1)]


def test_slot_executor_runs_overlay_part_stage_action_in_parent(
    tmp_path: Path,
) -> None:
    action = SimpleNamespace(
        part_name="overlay",
        step=SimpleNamespace(name="STAGE"),
    )
    executed = []
    dispatched: list[tuple[int, int | None]] = []

    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _part_list=[_part("overlay", has_overlay=True)],
            execute=lambda value, **_kwargs: executed.append(value),
        )
    )
    result = SlotExecutor(
        context,
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    assert executed == [action]  # executed in the parent process
    assert dispatched == [(0, 0)]


def test_slot_executor_partitions_overlay_actions(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="overlay"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="c"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="d"),
    ]
    footprints = _footprints(len(actions))
    parent_pid = os.getpid()

    def execute(action, **_kwargs):
        if action.label == "overlay":
            assert (tmp_path / "a.finished").exists()
            assert (tmp_path / "b.finished").exists()
            assert not (tmp_path / "c.started").exists()
            assert not (tmp_path / "d.started").exists()
            assert os.getpid() == parent_pid
            (tmp_path / "overlay.finished").write_text("done")
            return
        if action.label in ("c", "d"):
            assert (tmp_path / "overlay.finished").exists()
        (tmp_path / f"{action.label}.started").write_text(str(os.getpid()))
        peers = ("a", "b") if action.label in ("a", "b") else ("c", "d")
        deadline = time.monotonic() + 5
        while not all((tmp_path / f"{peer}.started").exists() for peer in peers):
            if time.monotonic() >= deadline:
                raise RuntimeError("actions did not overlap")
            time.sleep(0.01)
        assert os.getpid() != parent_pid
        (tmp_path / f"{action.label}.finished").write_text(str(os.getpid()))

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        actions,
        [set() for _ in actions],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=footprints,
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert result.max_concurrent == 2
    assert [index for kind, index in result.events if kind == "start"] == list(
        range(len(actions))
    )
    assert (tmp_path / "overlay.finished").exists()


@pytest.mark.parametrize(
    ("overlay_policy", "expected"),
    [
        ("conservative", [set(), set(), {0, 1}, {0, 1, 2}]),
        ("aggressive", [set(), set(), {0}, {1, 2}]),
    ],
)
def test_slot_executor_overlay_policy_prerequisites(
    tmp_path: Path, overlay_policy: str, expected: list[set[int]]
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="PULL"), label="pull-a"),
        SimpleNamespace(step=SimpleNamespace(name="PULL"), label="pull-b"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="overlay-a"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="overlay-b"),
    ]
    footprints = [
        Footprint(reads=frozenset(), writes=frozenset({"src:a"})),
        Footprint(reads=frozenset(), writes=frozenset({"src:b"})),
        Footprint(reads=frozenset({"src:a"}), writes=frozenset({"overlay"})),
        Footprint(reads=frozenset({"src:b"}), writes=frozenset({"overlay"})),
    ]
    executor = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=lambda _a, **_k: None)),
        actions,
        [set(), set(), {0}, {1}],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=footprints,
        overlay_policy=overlay_policy,
    )

    assert executor._effective_prerequisites() == [
        frozenset(items) for items in expected
    ]


def test_slot_executor_rejects_unknown_overlay_policy(tmp_path: Path) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"))

    with pytest.raises(ValueError, match="unknown overlay policy"):
        SlotExecutor(
            SimpleNamespace(_executor=SimpleNamespace()),
            [action],
            [set()],
            slots=2,
            log_dir=tmp_path,
            footprints=_footprints(1),
            overlay_policy="reckless",
        )


@pytest.mark.parametrize(
    ("prime_policy", "expected"),
    [
        ("conservative", [{}, {}, {0, 1}, {2}, {2, 3}, {3, 4}]),
        ("aggressive", [{}, {}, {0, 1}, {2}, {2}, {3, 4}]),
    ],
)
def test_slot_executor_prime_policy_prerequisites(
    tmp_path: Path, prime_policy: str, expected: list[set[int]]
) -> None:
    actions = [
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="PULL")),
        SimpleNamespace(part_name="b", step=SimpleNamespace(name="PULL")),
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="b", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="PRIME")),
        SimpleNamespace(part_name="b", step=SimpleNamespace(name="PRIME")),
    ]
    executor = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=lambda _a, **_k: None)),
        actions,
        [set(), set(), {0, 1}, {2}, {2, 3}, {3, 4}],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
        prime_policy=prime_policy,
    )

    assert executor._effective_prerequisites() == [
        frozenset(items) for items in expected
    ]


def test_slot_executor_rejects_unknown_prime_policy(tmp_path: Path) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"))

    with pytest.raises(ValueError, match="unknown prime policy"):
        SlotExecutor(
            SimpleNamespace(_executor=SimpleNamespace()),
            [action],
            [set()],
            slots=2,
            log_dir=tmp_path,
            footprints=_footprints(1),
            prime_policy="reckless",
        )


def test_aggressive_prime_preserves_non_stage_conflicts_and_duplicate_stages(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="b", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="c", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="STAGE")),
        SimpleNamespace(part_name="a", step=SimpleNamespace(name="PRIME")),
    ]
    footprints = [
        Footprint(frozenset(), frozenset({"stage"})),
        Footprint(frozenset(), frozenset({"stage", "project-vars"})),
        Footprint(frozenset(), frozenset({"stage", "prime"})),
        Footprint(frozenset(), frozenset()),  # duplicate STAGE SKIP
        Footprint(frozenset({"stage", "project-vars"}), frozenset({"prime"})),
    ]
    executor = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace()),
        actions,
        [set(), {0}, {1}, set(), {2, 3}],
        slots=2,
        log_dir=tmp_path,
        footprints=footprints,
        overlay_policy="aggressive",
        prime_policy="aggressive",
    )

    # Keep both stages of a, b's variable write, and c's prime cleanup.
    assert executor._effective_prerequisites()[4] == frozenset({0, 1, 2, 3})


def test_slot_executor_aggressive_prime_policy_primes_after_own_stage(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(
            part_name="a", step=SimpleNamespace(name="PULL"), label="pull-a"
        ),
        SimpleNamespace(
            part_name="b", step=SimpleNamespace(name="PULL"), label="pull-b"
        ),
        SimpleNamespace(
            part_name="a", step=SimpleNamespace(name="STAGE"), label="stage-a"
        ),
        SimpleNamespace(
            part_name="b", step=SimpleNamespace(name="STAGE"), label="stage-b"
        ),
        SimpleNamespace(
            part_name="a", step=SimpleNamespace(name="PRIME"), label="prime-a"
        ),
        SimpleNamespace(
            part_name="b", step=SimpleNamespace(name="PRIME"), label="prime-b"
        ),
    ]
    footprints = [
        Footprint(reads=frozenset(), writes=frozenset({"src:a"})),
        Footprint(reads=frozenset(), writes=frozenset({"src:b"})),
        Footprint(reads=frozenset({"overlay"}), writes=frozenset({"stage"})),
        Footprint(reads=frozenset({"overlay"}), writes=frozenset({"stage"})),
        Footprint(reads=frozenset({"stage", "prime"}), writes=frozenset({"prime"})),
        Footprint(reads=frozenset({"stage", "prime"}), writes=frozenset({"prime"})),
    ]
    parent_pid = os.getpid()
    dispatched: list[tuple[int, int | None]] = []

    def wait_for(path: Path) -> None:
        deadline = time.monotonic() + 5
        while not path.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"timed out waiting for {path.name}")
            time.sleep(0.01)

    def execute(action, **_kwargs):
        if action.label == "stage-a":
            assert os.getpid() != parent_pid
            (tmp_path / "stage-a.done").write_text("done")
        elif action.label == "stage-b":
            assert os.getpid() != parent_pid
            assert (tmp_path / "stage-a.done").exists()
            wait_for(tmp_path / "prime-a.started")
            (tmp_path / "stage-b.done").write_text("done")
        elif action.label == "prime-a":
            assert os.getpid() != parent_pid
            assert (tmp_path / "stage-a.done").exists()
            (tmp_path / "prime-a.started").write_text("started")
            wait_for(tmp_path / "stage-b.done")
            (tmp_path / "prime-a.done").write_text("done")
        elif action.label == "prime-b":
            assert os.getpid() != parent_pid
            assert (tmp_path / "stage-b.done").exists()
            assert (tmp_path / "prime-a.done").exists()
            (tmp_path / "prime-b.done").write_text("done")

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        actions,
        [set(), set(), {0, 1}, {2}, {2, 3}, {3, 4}],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=footprints,
        overlay_policy="aggressive",
        prime_policy="aggressive",
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert (tmp_path / "prime-b.done").exists()
    assert sorted(index for index, _slot in dispatched) == list(range(len(actions)))
    assert all(slot is not None and 1 <= slot <= 2 for _index, slot in dispatched)


def test_slot_executor_aggressive_overlay_policy_overlaps_with_pull(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="PULL"), label="pull-a"),
        SimpleNamespace(step=SimpleNamespace(name="PULL"), label="pull-b"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="overlay-a"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="overlay-b"),
    ]
    footprints = [
        Footprint(reads=frozenset(), writes=frozenset({"src:a"})),
        Footprint(reads=frozenset(), writes=frozenset({"src:b"})),
        Footprint(reads=frozenset({"src:a"}), writes=frozenset({"overlay"})),
        Footprint(reads=frozenset({"src:b"}), writes=frozenset({"overlay"})),
    ]
    parent_pid = os.getpid()
    dispatched: list[tuple[int, int | None]] = []

    def wait_for(path: Path) -> None:
        deadline = time.monotonic() + 5
        while not path.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"timed out waiting for {path.name}")
            time.sleep(0.01)

    def execute(action, **_kwargs):
        if action.label == "pull-b":
            (tmp_path / "pull-b.started").write_text("started")
            wait_for(tmp_path / "overlay-a.started")
            (tmp_path / "pull-b.done").write_text("done")
        elif action.label == "overlay-a":
            assert os.getpid() == parent_pid
            wait_for(tmp_path / "pull-b.started")
            assert not (tmp_path / "pull-b.done").exists()
            (tmp_path / "overlay-a.started").write_text("started")
        elif action.label == "overlay-b":
            assert os.getpid() == parent_pid
            assert (tmp_path / "overlay-a.started").exists()
            assert (tmp_path / "pull-b.done").exists()
            (tmp_path / "overlay-b.done").write_text("done")

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        actions,
        [set(), set(), {0}, {1}],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=footprints,
        overlay_policy="aggressive",
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert (tmp_path / "overlay-b.done").exists()
    assert sorted(index for index, _slot in dispatched) == [0, 1, 2, 3]
    assert all(
        slot is not None and (slot == 0 or 1 <= slot <= 2)
        for _index, slot in dispatched
    )
    slots = dict(dispatched)
    assert slots[1] != slots[2]


def test_parent_action_drains_concurrent_worker_output(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="PULL"), label="worker"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="parent"),
    ]
    started = tmp_path / "parent.started"
    finished = tmp_path / "worker.finished"
    delivered = tmp_path / "worker.delivered"

    def wait_for(path):
        deadline = time.monotonic() + 5
        while not path.exists():
            if time.monotonic() >= deadline:
                raise RuntimeError(f"timed out waiting for {path.name}")
            time.sleep(0.01)

    def execute(action, **_kwargs):
        if action.label == "worker":
            wait_for(started)
            for _ in range(1024):
                os.write(1, b"x" * 1024 + b"\n")
            wait_for(delivered)
            finished.touch()
        else:
            started.touch()
            wait_for(finished)

    emitted = []

    def emit(index, out, err):
        emitted.append((index, out, err))
        delivered.touch()

    result = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=execute)),
        actions,
        [set(), set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(2),
        overlay_policy="aggressive",
        emit=emit,
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert len(emitted) == 1024
    assert all(
        index == 0 and out.startswith("<slot 1> ") and not err
        for index, out, err in emitted
    )


def test_slot_executor_serializes_rerun_actions(tmp_path: Path) -> None:
    action = SimpleNamespace(
        part_name="plain",
        step=SimpleNamespace(name="PULL"),
        action_type=SimpleNamespace(name="RERUN"),
    )
    part = _part("plain")
    executed = []

    def execute(value, **_kwargs):
        executed.append(value)

    context = SimpleNamespace(
        _executor=SimpleNamespace(_part_list=[part], execute=execute)
    )

    result = SlotExecutor(
        context, [action], [set()], slots=2, log_dir=tmp_path, footprints=_footprints(1)
    ).run()

    assert executed == [action]
    assert result.max_concurrent == 1


def test_slot_executor_does_not_serialize_project_vars_actions(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
    ]
    footprints = [
        Footprint(reads=frozenset(), writes=frozenset()),
        Footprint(reads=frozenset({"project-vars"}), writes=frozenset()),
    ]
    parent_pid = os.getpid()

    def execute(action, **_kwargs):
        (tmp_path / f"{action.label}.pid").write_text(str(os.getpid()))

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        actions,
        [set(), set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=footprints,
    ).run()

    # Project variables don't affect scheduling: the scriptlet-reading
    # action still runs in a worker slot.
    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert result.max_concurrent == 2
    for label in ("a", "b"):
        assert int((tmp_path / f"{label}.pid").read_text()) != parent_pid


def test_slot_executor_merges_worker_project_vars(tmp_path: Path) -> None:
    project_vars = ProjectVarInfo.unmarshal({"version": {"value": ""}})
    action = SimpleNamespace(
        step=SimpleNamespace(name="BUILD"), label="a", part_name="part1"
    )

    def execute(_action, **_kwargs):
        project_vars["version"] = ProjectVar(
            value="xx", updated=True, part_name="part1"
        )

    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _project_info=SimpleNamespace(project_vars=project_vars),
            execute=execute,
        )
    )
    result = SlotExecutor(
        context,
        [action],
        [set()],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    version = project_vars["version"]
    assert isinstance(version, ProjectVar)
    assert version.value == "xx"
    assert version.updated


def test_slot_executor_resets_worker_project_vars_between_tasks(
    tmp_path: Path,
) -> None:
    project_vars = ProjectVarInfo.unmarshal({"version": {"value": ""}})
    actions = [
        SimpleNamespace(
            step=SimpleNamespace(name="BUILD"), label="a", part_name="part1"
        ),
        SimpleNamespace(
            step=SimpleNamespace(name="OVERLAY"), label="b", part_name="part2"
        ),
        SimpleNamespace(
            step=SimpleNamespace(name="BUILD"), label="c", part_name="part1"
        ),
    ]
    parent_pid = os.getpid()

    def execute(action, **_kwargs):
        (tmp_path / f"{action.label}.pid").write_text(str(os.getpid()))
        current = project_vars["version"]
        assert isinstance(current, ProjectVar)
        if action.label == "a":
            assert current.value == ""
            project_vars["version"] = ProjectVar(
                value="aa", updated=True, part_name="part1"
            )
        elif action.label == "b":
            assert os.getpid() == parent_pid
            project_vars["version"] = ProjectVar(
                value="bb", updated=True, part_name="part2"
            )
        else:
            # The pooled worker reused for this task inherited its local
            # state from task "a"; without the dispatch-time snapshot the
            # parent's "bb" update (merged after the worker forked) would be
            # invisible here.
            assert os.getpid() != parent_pid
            assert current.value == "bb"

    context = SimpleNamespace(
        _executor=SimpleNamespace(
            _project_info=SimpleNamespace(project_vars=project_vars),
            execute=execute,
        )
    )
    result = SlotExecutor(
        context,
        actions,
        [set(), {0}, {1}],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert (tmp_path / "a.pid").read_text() == (tmp_path / "c.pid").read_text()
    assert (tmp_path / "b.pid").read_text() == str(parent_pid)
    version = project_vars["version"]
    assert isinstance(version, ProjectVar)
    assert version.value == "bb"


def test_slot_executor_notifies_on_dispatch(tmp_path: Path) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
    ]
    dispatched: list[tuple[int, int | None]] = []

    context = SimpleNamespace(
        _executor=SimpleNamespace(execute=lambda _action, **_kwargs: None)
    )
    result = SlotExecutor(
        context,
        actions,
        [set(), set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(len(actions)),
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert dispatched == [(0, 1), (1, 2)]
    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)


def test_slot_executor_reports_completion_before_slot_reuse(tmp_path: Path) -> None:
    actions = [SimpleNamespace(step=SimpleNamespace(name="BUILD")) for _ in range(2)]
    events = []
    result = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=lambda _action: None)),
        actions,
        [set(), {0}],
        slots=1,
        log_dir=tmp_path,
        footprints=_footprints(2),
        on_dispatch=lambda index, slot: events.append(("start", index, slot)),
        on_complete=lambda index, slot, ok: events.append(("done", index, slot, ok)),
    ).run()
    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    assert events == [
        ("start", 0, 1),
        ("done", 0, 1, True),
        ("start", 1, 1),
        ("done", 1, 1, True),
    ]


@pytest.mark.parametrize("parent", [False, True])
def test_slot_output_drained_before_completion_and_reuse(
    tmp_path: Path, parent: bool
) -> None:
    step = SimpleNamespace(name="OVERLAY" if parent else "BUILD")
    actions = [SimpleNamespace(step=step, label=label) for label in ("first", "second")]
    events = []

    def execute(action, **streams):
        os.write(streams.get("stdout", 1), f"{action.label} out\n".encode())
        # A partial line is emitted only when the pipe pump shuts down.
        os.write(streams.get("stderr", 2), f"{action.label} tail".encode())

    result = SlotExecutor(
        SimpleNamespace(_executor=SimpleNamespace(execute=execute)),
        actions,
        [set(), {0}],
        slots=1,
        log_dir=tmp_path,
        footprints=_footprints(2),
        on_dispatch=lambda index, slot: events.append(("start", index, slot)),
        on_complete=lambda index, slot, ok: events.append(("done", index, slot, ok)),
        emit=lambda index, out, err: events.append(("output", index, out, err)),
    ).run()

    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)
    slot = 0 if parent else 1
    for index, label in enumerate(("first", "second")):
        start = events.index(("start", index, slot))
        done = events.index(("done", index, slot, True))
        output = [event for event in events[start + 1 : done] if event[0] == "output"]
        assert sorted(output) == sorted(
            [
                ("output", index, f"<slot {slot}> {label} out\n", ""),
                ("output", index, "", f"<slot {slot}> {label} tail\n"),
            ]
        )
        if index:
            assert events.index(("done", 0, slot, True)) < start
    assert len(events) == 8


def test_slot_executor_reuses_slots_and_reports_serial_actions(
    tmp_path: Path,
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="OVERLAY"), label="b"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="c"),
    ]
    dispatched: list[tuple[int, int | None]] = []

    context = SimpleNamespace(
        _executor=SimpleNamespace(execute=lambda _action, **_kwargs: None)
    )
    result = SlotExecutor(
        context,
        actions,
        [set(), {0}, set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(3),
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    # Worker slots are numbered from 1. Action 1 touches the overlay and
    # runs in the parent, so it reports the main slot while still occupying
    # a lane internally; action 2 reuses that lane afterwards.
    assert dispatched == [(0, 1), (1, 0), (2, 1)]
    assert all(outcome is not None and outcome.ok for outcome in result.outcomes)


def test_slot_executor_serial_fallback_notifies_on_dispatch(
    monkeypatch, tmp_path: Path
) -> None:
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="a"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="b"),
    ]
    dispatched: list[tuple[int, int | None]] = []
    executed = []

    def execute(value, **_kwargs):
        executed.append(value)

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    monkeypatch.setattr("multiprocessing.get_all_start_methods", lambda: ["spawn"])
    result = SlotExecutor(
        context,
        actions,
        [set(), set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(len(actions)),
        on_dispatch=lambda index, slot: dispatched.append((index, slot)),
    ).run()

    assert dispatched == [(0, 0), (1, 0)]
    assert executed == actions
    assert result.max_concurrent == 1


def test_slot_executor_falls_back_without_fork(monkeypatch, tmp_path: Path) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"))
    executed = []

    class Executor:
        def execute(self, value, **_kwargs):
            executed.append(value)

    monkeypatch.setattr("multiprocessing.get_all_start_methods", lambda: ["spawn"])
    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(1),
    ).run()

    assert executed == [action]
    assert result.max_concurrent == 1


def test_slot_executor_allows_plain_part_action(tmp_path: Path) -> None:
    action = SimpleNamespace(
        part_name="plain",
        step=SimpleNamespace(name="BUILD"),
    )
    part = _part("plain")
    executed = []

    class Executor:
        _part_list = [part]

        def execute(self, action):
            executed.append(action)

    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [action],
        [set()],
        slots=1,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    assert executed == []  # executed in the worker process, not the parent


def test_slot_executor_parent_action_output_is_live_and_prefixed(
    tmp_path: Path,
) -> None:
    action = SimpleNamespace(
        part_name="plain",
        step=SimpleNamespace(name="OVERLAY"),
        action_type=SimpleNamespace(name="RUN"),
    )
    emitted = []

    def execute(_value, *, stdout, stderr):
        os.write(stdout, b"parent out\npartial")
        os.write(stderr, b"parent err\n")

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(1),
        stdout=sys.stdout,
        stderr=sys.stderr,
        emit=lambda index, out, err: emitted.append((index, out, err)),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    assert sorted(emitted) == sorted(
        [
            (0, "<slot 0> parent out\n", ""),
            (0, "<slot 0> partial\n", ""),
            (0, "", "<slot 0> parent err\n"),
        ]
    )


def test_slot_executor_captures_parent_in_process_output(tmp_path: Path) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="OVERLAY"))
    emitted = []

    def execute(_value, **_kwargs):
        sys.stdout.write("stream line\n")
        sys.stdout.flush()
        print("print line", flush=True)
        os.write(2, b"fd line\n")

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    result = SlotExecutor(
        context,
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(1),
        emit=lambda index, out, err: emitted.append((index, out, err)),
    ).run()

    assert result.outcomes[0] is not None
    assert result.outcomes[0].ok
    # In-process output (stream writes, print) issued by a parent-process
    # action is captured and prefixed like worker output, not left raw on the
    # terminal.
    assert (0, "<slot 0> stream line\n", "") in emitted
    assert (0, "<slot 0> print line\n", "") in emitted
    assert (0, "", "<slot 0> fd line\n") in emitted


def test_slot_executor_serial_fallback_forwards_streams(
    monkeypatch, tmp_path: Path
) -> None:
    action = SimpleNamespace(step=SimpleNamespace(name="BUILD"))
    calls = []

    def execute(value, **kwargs):
        calls.append((value, kwargs))

    context = SimpleNamespace(_executor=SimpleNamespace(execute=execute))
    monkeypatch.setattr("multiprocessing.get_all_start_methods", lambda: ["spawn"])
    SlotExecutor(
        context,
        [action],
        [set()],
        slots=2,
        log_dir=tmp_path,
        footprints=_footprints(1),
        stdout=sys.stdout,
        stderr=sys.stderr,
    ).run()

    assert calls == [(action, {"stdout": sys.stdout, "stderr": sys.stderr})]


def test_mark_slot_output_terminates_trailing_line() -> None:
    assert _mark_slot_output("tail", 2) == "<slot 2> tail\n"
    assert _mark_slot_output("line\n", 1) == "<slot 1> line\n"
    assert _mark_slot_output("", 1) == ""


def test_slot_executor_clears_stale_logs(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "0001.traceback").write_text("stale")
    actions = [
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="fail"),
        SimpleNamespace(step=SimpleNamespace(name="BUILD"), label="ok"),
    ]

    class Executor:
        def execute(self, action):
            if action.label == "fail":
                raise RuntimeError("boom")

    result = SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        actions,
        [set(), set()],
        slots=1,
        log_dir=logs,
        footprints=_footprints(len(actions)),
    ).run()

    assert result.failure_index == 0
    assert not (logs / "0001.traceback").exists()


def _stage_package_pull_action(
    part_name: str, action_type_name: str = "RUN"
) -> SimpleNamespace:
    return SimpleNamespace(
        label=f"{part_name}-pull",
        part_name=part_name,
        action_type=SimpleNamespace(name=action_type_name),
        step=SimpleNamespace(name="PULL"),
    )


@pytest.mark.parametrize("action_type_name", ["RUN", "RERUN"])
def test_slot_executor_refreshes_package_list_before_stage_package_pulls(
    tmp_path: Path, mocker, action_type_name: str
) -> None:
    cache_dir = tmp_path / "cache"
    calls: list[str] = []
    lock = mocker.patch("craft_parts.packages.Repository.package_cache_lock")
    lock.return_value.__enter__.side_effect = lambda: calls.append("lock")
    refresh = mocker.patch(
        "craft_parts.packages.Repository.refresh_packages_list",
        side_effect=lambda: calls.append("refresh"),
    )
    part = _part("foo")
    part.spec.stage_packages = ["curl"]

    class Executor:
        _part_list = [part]
        _project_info = SimpleNamespace(dirs=SimpleNamespace(cache_dir=cache_dir))

        def execute(self, action, **_kwargs):
            pass

    SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [_stage_package_pull_action("foo", action_type_name)],
        [set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
    ).run()

    refresh.assert_called_once()
    lock.assert_called_once_with(cache_dir)
    assert calls == ["lock", "refresh"]


@pytest.mark.parametrize(
    ("action_type_name", "stage_packages", "stage_slices"),
    [
        ("RUN", [], None),
        ("SKIP", ["curl"], None),
        ("UPDATE", ["curl"], None),
        ("RUN", None, ["package_slice"]),
        ("RUN", ["package_slice"], None),
    ],
)
def test_slot_executor_skips_package_list_refresh_without_stage_package_fetch(
    tmp_path: Path,
    mocker,
    action_type_name: str,
    stage_packages: list[str] | None,
    stage_slices: list[str] | None,
) -> None:
    refresh = mocker.patch("craft_parts.packages.Repository.refresh_packages_list")
    part = _part("foo")
    part.spec.stage_packages = stage_packages
    part.spec.stage_slices = stage_slices

    class Executor:
        _part_list = [part]

        def execute(self, action, **_kwargs):
            pass

    SlotExecutor(
        SimpleNamespace(_executor=Executor()),
        [_stage_package_pull_action("foo", action_type_name)],
        [set()],
        slots=2,
        log_dir=tmp_path / "logs",
        footprints=_footprints(1),
    ).run()

    refresh.assert_not_called()
