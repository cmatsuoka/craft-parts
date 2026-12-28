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

"""Pure scheduling primitives for parallel lifecycle execution."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from pathlib import Path

    from craft_parts.infos import ProjectVarInfo

__all__ = ["OrderedEmitter", "Outcome", "RunResult", "Scheduler"]


@dataclass(frozen=True)
class Outcome:
    """The result of one planned action."""

    index: int
    ok: bool
    error_type: str | None = None
    error_message: str | None = None
    out_path: Path | None = None
    err_path: Path | None = None
    project_vars: ProjectVarInfo | None = None


class Scheduler:
    """Dispatch actions when their prerequisites have completed.

    After a failure, actions with an index greater than or equal to the lowest
    failing index are not newly dispatched.  Actions already running are
    allowed to finish, matching the serial-prefix failure policy.
    """

    def __init__(
        self,
        prerequisites: Sequence[Collection[int]],
        slots: int,
        policy: str = "lowest",
        priority: Callable[[int], int] | None = None,
    ) -> None:
        if slots < 1:
            raise ValueError("slots must be at least 1")
        if policy not in {"lowest", "any"}:
            raise ValueError(f"unknown policy {policy!r}")
        for index, prereq in enumerate(prerequisites):
            forward = sorted(j for j in prereq if j >= index)
            if forward:
                raise ValueError(f"forward prerequisite for action {index}: {forward}")
        self._prerequisites = [frozenset(p) for p in prerequisites]
        self._slots = slots
        self._policy = policy
        self._priority = priority

    def run(
        self,
        launch: Callable[[int], Future[Outcome]],
        on_done: Callable[[Outcome], None] | None = None,
    ) -> list[Outcome | None]:
        """Run the plan and return outcomes aligned with plan indices."""
        n = len(self._prerequisites)
        pending = set(range(n))
        running: dict[Future[Outcome], int] = {}
        done: set[int] = set()
        limit = n
        outcomes: list[Outcome | None] = [None] * n

        while pending or running:
            candidates = [
                i for i in pending if i < limit and self._prerequisites[i] <= done
            ]
            priority = self._priority
            if priority is None:
                ready = sorted(candidates, reverse=self._policy == "any")
            else:
                ready = sorted(
                    candidates,
                    key=lambda i: (
                        priority(i),
                        -i if self._policy == "any" else i,
                    ),
                )
            while ready and len(running) < self._slots:
                index = ready.pop(0)
                pending.remove(index)
                future = launch(index)
                running[future] = index
                # Parent-process actions complete inside launch().  If one
                # already failed, stop dispatching so no action with a higher
                # index starts after the failure point (relevant under the
                # aggressive overlay policy, where other actions may be ready
                # alongside a serial action).
                if future.done() and _failed(future):
                    break

            if not running:
                break

            finished, _ = wait(list(running), return_when=FIRST_COMPLETED)
            for future in finished:
                index = running.pop(future)
                try:
                    outcome = future.result()
                except BaseException as exc:  # noqa: BLE001 - record worker errors
                    outcome = Outcome(
                        index,
                        ok=False,
                        error_type=type(exc).__name__,
                        error_message=str(exc),
                    )
                outcomes[index] = outcome
                if outcome.ok:
                    done.add(index)
                else:
                    limit = min(limit, index)
                if on_done is not None:
                    on_done(outcome)

        return outcomes


class OrderedEmitter:
    """Release captured action output in plan order."""

    def __init__(self, count: int, write: Callable[[int, str, str], None]) -> None:
        self._count = count
        self._write = write
        self._stop_after = count - 1
        self._ready: dict[int, Outcome] = {}
        self._next = 0

    @property
    def emitted(self) -> int:
        """Return the number of actions released so far."""
        return self._next

    def add(self, outcome: Outcome) -> None:
        """Buffer an outcome and release every now-contiguous result."""
        if not outcome.ok:
            self._stop_after = min(self._stop_after, outcome.index)
        self._ready[outcome.index] = outcome
        self._flush()

    def _flush(self) -> None:
        while self._next <= self._stop_after and self._next in self._ready:
            outcome = self._ready.pop(self._next)
            self._write(self._next, _read(outcome.out_path), _read(outcome.err_path))
            self._next += 1

    def close(self) -> None:
        """Assert that every outcome up to the failure cutoff was emitted."""
        self._flush()
        if self._next <= self._stop_after:
            raise AssertionError(
                f"output for action {self._next} was never emitted "
                f"(stop_after={self._stop_after}, count={self._count})"
            )


def _failed(future: Future[Outcome]) -> bool:
    if future.exception() is not None:
        return True
    return not future.result().ok


def _read(path: Path | None) -> str:
    if path is None or not path.is_file():
        return ""
    return path.read_text(errors="replace")


@dataclass
class RunResult:
    """Results and completion trace from a slot executor run."""

    outcomes: list[Outcome | None]
    events: list[tuple[str, int]]

    @property
    def failure_index(self) -> int | None:
        """Return the lowest failed action index, if any."""
        failed = sorted(
            outcome.index
            for outcome in self.outcomes
            if outcome is not None and not outcome.ok
        )
        return failed[0] if failed else None

    @property
    def max_concurrent(self) -> int:
        """Return the peak number of running actions in the trace."""
        current = peak = 0
        for kind, _ in self.events:
            current += 1 if kind == "start" else -1
            peak = max(peak, current)
        return peak
