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

"""Tests for the opt-in lifecycle parallel execution API."""

from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from craft_parts import errors, main
from craft_parts.executor.executor import ExecutionContext
from craft_parts.parallel.scheduler import Outcome, RunResult

if TYPE_CHECKING:
    from pathlib import Path


def _plain_action(label: str) -> Any:
    return SimpleNamespace(
        label=label,
        part_name=label,
        action_type=SimpleNamespace(name="RUN"),
        step=SimpleNamespace(name="BUILD"),
    )


def _default_executor(tmp_path: Path) -> Any:
    return SimpleNamespace(
        _project_info=SimpleNamespace(dirs=SimpleNamespace(work_dir=tmp_path)),
        execute=lambda _action, **_kwargs: None,
        prologue=lambda: None,
        epilogue=lambda: None,
    )


def _context(
    tmp_path: Path,
    actions: list[Any],
    slots: int = 2,
    *,
    executor: Any | None = None,
    prerequisites: list[frozenset[int]] | None = None,
    footprints: list[Any] | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        executor=executor or _default_executor(tmp_path),
        slots=slots,
        actions=actions,
        prerequisites=(
            prerequisites
            if prerequisites is not None
            else [frozenset() for _ in actions]
        ),
        footprints=(
            footprints
            if footprints is not None
            else [
                SimpleNamespace(reads=frozenset(), writes=frozenset()) for _ in actions
            ]
        ),
    )


def test_parallel_execution_requires_the_saved_action_objects(tmp_path: Path) -> None:
    saved = [_plain_action("saved")]
    context = _context(tmp_path, saved)

    with pytest.raises(errors.ParallelExecutionError, match="most recent plan"):
        context.execute([_plain_action("different")])


def test_parallel_execution_rejects_actions_out_of_plan_order(
    tmp_path: Path,
) -> None:
    plan = [_plain_action("a"), _plain_action("b")]
    context = _context(tmp_path, plan)

    with pytest.raises(errors.ParallelExecutionError, match="most recent plan"):
        context.execute([plan[1], plan[0]])


def test_execution_context_rejects_mismatched_prerequisites(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="prerequisites and actions"):
        ExecutionContext(
            executor=_default_executor(tmp_path),
            slots=2,
            actions=[_plain_action("a")],
            prerequisites=[],
        )


def test_execution_context_rejects_mismatched_footprints(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="footprints and actions"):
        ExecutionContext(
            executor=_default_executor(tmp_path),
            slots=2,
            actions=[_plain_action("a")],
            footprints=[],
        )


def test_parallel_execution_requires_footprints_and_prerequisites(
    tmp_path: Path,
) -> None:
    plan = [_plain_action("a")]
    context = ExecutionContext(
        executor=_default_executor(tmp_path),
        slots=2,
        actions=plan,
        prerequisites=[frozenset()],
    )

    with pytest.raises(
        errors.ParallelExecutionError, match="prerequisites and footprints"
    ):
        context.execute(plan)


def test_parallel_execution_accepts_ordered_plan_subset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = [_plain_action("a"), _plain_action("b"), _plain_action("c")]
    footprints = [SimpleNamespace(reads=frozenset(), writes=frozenset()) for _ in plan]
    captured: dict[str, Any] = {}

    class StubSlotExecutor:
        def __init__(self, _context, actions, prerequisites, **kwargs):
            captured["actions"] = actions
            captured["prerequisites"] = prerequisites
            captured["footprints"] = kwargs["footprints"]

        def run(self):
            count = len(captured["actions"])
            return RunResult([Outcome(i, ok=True) for i in range(count)], [])

    monkeypatch.setattr("craft_parts.executor.executor.SlotExecutor", StubSlotExecutor)
    context = _context(
        tmp_path,
        plan,
        prerequisites=[frozenset(), frozenset({0}), frozenset({1})],
        footprints=footprints,
    )

    context.execute([plan[0], plan[2]])

    assert captured["actions"] == [plan[0], plan[2]]
    # the edge plan[2] -> plan[1] -> plan[0] survives the subset remap
    assert captured["prerequisites"] == [frozenset(), frozenset({0})]
    assert captured["footprints"] == [footprints[0], footprints[2]]


def test_parallel_execution_forwards_policies_to_slot_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = [_plain_action("a")]
    captured: dict[str, Any] = {}

    class StubSlotExecutor:
        def __init__(self, _context, actions, prerequisites, **kwargs):
            captured["overlay_policy"] = kwargs["overlay_policy"]
            captured["prime_policy"] = kwargs["prime_policy"]

        def run(self):
            return RunResult([Outcome(0, ok=True)], [])

    monkeypatch.setattr("craft_parts.executor.executor.SlotExecutor", StubSlotExecutor)
    context = ExecutionContext(
        executor=_default_executor(tmp_path),
        slots=2,
        actions=plan,
        prerequisites=[frozenset()],
        footprints=[SimpleNamespace(reads=frozenset(), writes=frozenset())],
        overlay_policy="aggressive",
        prime_policy="aggressive",
    )

    context.execute(plan)

    assert captured["overlay_policy"] == "aggressive"
    assert captured["prime_policy"] == "aggressive"


def test_execution_context_rejects_unknown_overlay_policy(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown overlay policy"):
        ExecutionContext(
            executor=_default_executor(tmp_path),
            slots=2,
            overlay_policy="reckless",
        )


def test_execution_context_rejects_unknown_prime_policy(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown prime policy"):
        ExecutionContext(
            executor=_default_executor(tmp_path),
            slots=2,
            prime_policy="reckless",
        )


def test_parallel_execution_raises_on_action_failure(tmp_path: Path) -> None:
    actions = [_plain_action("foo")]

    class Executor:
        _project_info = SimpleNamespace(dirs=SimpleNamespace(work_dir=tmp_path))

        def prologue(self):
            pass

        def epilogue(self):
            pass

        def execute(self, _action, **_kwargs):
            raise RuntimeError("action blew up")

    context = _context(tmp_path, actions, executor=Executor())

    with pytest.raises(errors.ParallelActionError, match="action blew up") as excinfo:
        context.execute(actions)

    assert excinfo.value.description == "build foo"
    assert excinfo.value.error_type == "RuntimeError"
    assert (tmp_path / ".parallel-logs" / "0000.traceback").exists()
    assert excinfo.value.log_file == tmp_path / ".parallel-logs" / "0000.traceback"


def test_parallel_execution_accepts_subprocess_devnull(tmp_path: Path) -> None:
    actions = [_plain_action("noisy")]

    class Executor:
        _project_info = SimpleNamespace(dirs=SimpleNamespace(work_dir=tmp_path))

        def execute(self, _action, **_kwargs):
            os.write(1, b"noisy output\n")

    context = _context(tmp_path, actions, executor=Executor())

    context.execute(actions, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_slots_must_be_positive(tmp_path: Path) -> None:
    executor = _default_executor(tmp_path)
    with pytest.raises(ValueError, match="at least 1"):
        ExecutionContext(executor=executor, slots=0)


def test_parallel_execution_forwards_on_dispatch_to_slot_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = [_plain_action("a"), _plain_action("b")]
    captured: dict[str, Any] = {}

    class StubSlotExecutor:
        def __init__(self, _context, actions, prerequisites, **kwargs):
            captured["on_dispatch"] = kwargs["on_dispatch"]

        def run(self):
            on_dispatch = captured["on_dispatch"]
            on_dispatch(0, 0)
            on_dispatch(1, 1)
            return RunResult([Outcome(i, ok=True) for i in range(len(plan))], [])

    monkeypatch.setattr("craft_parts.executor.executor.SlotExecutor", StubSlotExecutor)
    context = _context(tmp_path, plan)
    dispatched: list[tuple[int, int | None]] = []

    context.execute(
        plan, on_dispatch=lambda index, slot: dispatched.append((index, slot))
    )

    assert dispatched == [(0, 0), (1, 1)]


def test_parallel_execution_forwards_on_complete_to_slot_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = [_plain_action("a")]
    captured: dict[str, Any] = {}

    class StubSlotExecutor:
        def __init__(self, _context, actions, prerequisites, **kwargs):
            captured["on_complete"] = kwargs["on_complete"]

        def run(self):
            captured["on_complete"](0, 1, True)
            return RunResult([Outcome(0, ok=True)], [])

    monkeypatch.setattr("craft_parts.executor.executor.SlotExecutor", StubSlotExecutor)
    context = _context(tmp_path, plan)
    completed: list[tuple[int, int | None, bool]] = []

    context.execute(
        plan,
        on_complete=lambda index, slot, ok: completed.append((index, slot, ok)),
    )

    assert completed == [(0, 1, True)]


def test_serial_execution_reports_no_slot(tmp_path: Path) -> None:
    plan = [_plain_action("a"), _plain_action("b")]
    context = _context(tmp_path, plan, slots=1)
    dispatched: list[tuple[int, int | None]] = []

    context.execute(
        plan, on_dispatch=lambda index, slot: dispatched.append((index, slot))
    )

    assert dispatched == [(0, None), (1, None)]


def test_serial_execution_reports_completion_for_each_action(tmp_path: Path) -> None:
    plan = [_plain_action("a"), _plain_action("b")]
    context = _context(tmp_path, plan, slots=1)
    completed: list[tuple[int, int | None, bool]] = []

    context.execute(
        plan,
        on_complete=lambda index, slot, ok: completed.append((index, slot, ok)),
    )

    assert completed == [(0, None, True), (1, None, True)]


def test_serial_callbacks_report_only_actions_actually_executed(tmp_path: Path) -> None:
    plan = [_plain_action("a"), _plain_action("b"), _plain_action("c")]
    events = []

    def execute(action, **_kwargs):
        events.append(("execute", action.label))
        if action.label == "b":
            raise RuntimeError("failed")

    context = _context(
        tmp_path, plan, slots=1, executor=SimpleNamespace(execute=execute)
    )
    with pytest.raises(RuntimeError, match="failed"):
        context.execute(
            plan,
            on_dispatch=lambda index, slot: events.append(("dispatch", index, slot)),
            on_complete=lambda index, slot, ok: events.append(
                ("done", index, slot, ok)
            ),
        )

    assert events == [
        ("dispatch", 0, None),
        ("execute", "a"),
        ("done", 0, None, True),
        ("dispatch", 1, None),
        ("execute", "b"),
        ("done", 1, None, False),
    ]


def test_cli_parses_slots(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["craft-parts", "--slots", "3", "build"])

    options = main._parse_arguments()

    assert options.slots == 3
    assert options.parallel_policy == "conservative"
    assert options.command == "build"


def test_cli_parses_parallel_policy(monkeypatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["craft-parts", "--slots", "3", "--parallel-policy", "aggressive", "build"],
    )

    options = main._parse_arguments()

    assert options.parallel_policy == "aggressive"


@pytest.mark.parametrize(
    ("slot", "expected"),
    [(0, "<slot 0>"), (1, "<slot 1>"), (2, "<slot 2>")],
)
def test_dispatch_label(slot: int, expected: str) -> None:
    assert main._format_dispatch_label(slot) == expected
