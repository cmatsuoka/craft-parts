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

"""Integration coverage for opt-in parallel lifecycle execution."""

from __future__ import annotations

import multiprocessing
from typing import TYPE_CHECKING

import craft_parts
import pytest
from craft_parts import ProjectVar, ProjectVarInfo, Step
from craft_parts.parallel.slot_executor import SlotExecutor

if TYPE_CHECKING:
    from pathlib import Path


PARTS = {
    "parts": {
        "alpha": {"plugin": "nil"},
        "beta": {"plugin": "nil"},
    }
}


def _tree(path: Path) -> dict[str, tuple[str, bytes | str | None]]:
    """Return a comparable representation of a project tree."""
    result: dict[str, tuple[str, bytes | str | None]] = {}
    for entry in sorted(path.rglob("*")):
        relative = entry.relative_to(path)
        if relative.parts[0] == ".parallel-logs":
            continue
        if entry.is_symlink():
            result[str(relative)] = (
                "link",
                str(entry.readlink()).replace(str(path), "<root>"),
            )
        elif entry.is_file():
            contents = entry.read_bytes().replace(str(path).encode(), b"<root>")
            result[str(relative)] = ("file", contents)
        elif entry.is_dir():
            result[str(relative)] = ("dir", None)
    return result


def _run(
    work_dir: Path,
    *,
    slots: int,
    overlay_policy: str = "conservative",
    prime_policy: str = "conservative",
    target_step: Step = Step.BUILD,
) -> dict[str, tuple[str, bytes | str | None]]:
    lifecycle = craft_parts.LifecycleManager(
        PARTS,
        application_name="parallel_slots",
        cache_dir=work_dir / "cache",
        work_dir=work_dir,
    )
    actions = lifecycle.plan(target_step)
    with lifecycle.action_executor(
        slots=slots,
        overlay_policy=overlay_policy,
        prime_policy=prime_policy,
    ) as context:
        context.execute(actions)
    return _tree(work_dir)


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="parallel lifecycle execution requires fork",
)
def test_parallel_lifecycle_matches_serial_and_runs_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serial_tree = _run(tmp_path / "serial", slots=1)

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    monkeypatch.setattr(SlotExecutor, "run", capture_run)
    parallel_tree = _run(tmp_path / "parallel", slots=3)

    assert parallel_tree == serial_tree
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="parallel lifecycle execution requires fork",
)
@pytest.mark.parametrize("overlay_policy", ["conservative", "aggressive"])
def test_parallel_lifecycle_with_overlays_runs_concurrently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_overlay_feature,
    overlay_policy: str,
) -> None:
    serial_tree = _run(tmp_path / "serial", slots=1)

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    monkeypatch.setattr(SlotExecutor, "run", capture_run)
    parallel_tree = _run(tmp_path / "parallel", slots=3, overlay_policy=overlay_policy)

    assert parallel_tree == serial_tree
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="parallel lifecycle execution requires fork",
)
def test_parallel_lifecycle_with_aggressive_prime_policy_matches_serial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enable_overlay_feature,
) -> None:
    serial_tree = _run(tmp_path / "serial", slots=1, target_step=Step.PRIME)

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    monkeypatch.setattr(SlotExecutor, "run", capture_run)
    parallel_tree = _run(
        tmp_path / "parallel",
        slots=3,
        overlay_policy="aggressive",
        prime_policy="aggressive",
        target_step=Step.PRIME,
    )

    assert parallel_tree == serial_tree
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="parallel lifecycle execution requires fork",
)
def test_parallel_lifecycle_propagates_project_vars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parts = {
        "parts": {
            "part1": {
                "plugin": "nil",
                "override-build": "craftctl set version=xx",
            },
            "part2": {"plugin": "nil", "after": ["part1"]},
        }
    }

    def run(work_dir: Path, *, slots: int) -> tuple[str | None, dict]:
        lifecycle = craft_parts.LifecycleManager(
            parts,
            application_name="parallel_slots_project_vars",
            cache_dir=work_dir / "cache",
            work_dir=work_dir,
            project_vars=ProjectVarInfo.unmarshal(
                {"version": ProjectVar(value="", part_name="part1").marshal()}
            ),
        )
        actions = lifecycle.plan(Step.BUILD)
        with lifecycle.action_executor(slots=slots) as context:
            context.execute(actions)
        return lifecycle.project_info.get_project_var("version"), _tree(work_dir)

    serial_version, serial_tree = run(tmp_path / "serial", slots=1)

    parallel_result = None
    original_run = SlotExecutor.run

    def capture_run(executor: SlotExecutor):
        nonlocal parallel_result
        parallel_result = original_run(executor)
        return parallel_result

    monkeypatch.setattr(SlotExecutor, "run", capture_run)
    parallel_version, parallel_tree = run(tmp_path / "parallel", slots=2)

    assert serial_version == "xx"
    assert parallel_version == serial_version
    assert parallel_tree == serial_tree
    assert parallel_result is not None
    assert parallel_result.max_concurrent > 1
