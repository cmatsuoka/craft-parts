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

"""Execute lifecycle plans through forked worker processes."""

from __future__ import annotations

import logging
import multiprocessing
import os
import select
import sys
import threading
import traceback
from concurrent.futures import Future, ProcessPoolExecutor
from contextlib import contextmanager
from enum import Enum
from typing import TYPE_CHECKING

from craft_parts import packages
from craft_parts.infos import ProjectVarInfo
from craft_parts.parts import has_overlay_visibility
from craft_parts.utils import deb_utils

from .scheduler import OrderedEmitter, Outcome, RunResult, Scheduler

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Sequence
    from pathlib import Path
    from typing import Any, TextIO

    from craft_parts.executor.step_handler import Stream
    from craft_parts.parts import Part

__all__ = ["MAIN_SLOT", "OverlayPolicy", "PrimePolicy", "SlotExecutor"]

# Slot label used for actions executed in the orchestrator process. Worker
# slots are reported one-based, so 0 cannot collide with a worker slot.
MAIN_SLOT = 0


class OverlayPolicy(str, Enum):
    """Scheduling policy for actions that touch the overlay.

    ``CONSERVATIVE`` treats each overlay-touching action as a global barrier:
    no overlay work starts until every earlier planned action completed. This
    is the original behavior and the default.

    ``AGGRESSIVE`` only chains overlay-touching actions in plan order, keeping
    their normal prerequisites. A part's overlay can start once its own pull
    finished and earlier overlay layers ran, while unrelated pulls or builds
    are still running.
    """

    CONSERVATIVE = "conservative"
    AGGRESSIVE = "aggressive"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def parse(cls, value: OverlayPolicy | str) -> OverlayPolicy:
        """Return the matching policy, rejecting unknown values."""
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            raise ValueError(f"unknown overlay policy {value!r}") from exc


class PrimePolicy(str, Enum):
    """Scheduling policy for actions that use the shared prime tree.

    ``CONSERVATIVE`` keeps the coarse footprint prerequisites: a PRIME action
    waits for the last STAGE action and for earlier PRIME actions. This is the
    original behavior and the default.

    ``AGGRESSIVE`` removes cross-part STAGE and PRIME prerequisites so a part
    can be primed after its own STAGE action. PRIME actions are still chained
    in plan order. This is experimental because PRIME reads the shared stage
    tree and writes the shared prime tree, so overlapping it with another
    part's STAGE or PRIME can expose a partially updated tree.
    """

    CONSERVATIVE = "conservative"
    AGGRESSIVE = "aggressive"

    def __str__(self) -> str:
        return self.value

    @classmethod
    def parse(cls, value: PrimePolicy | str) -> PrimePolicy:
        """Return the matching policy, rejecting unknown values."""
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            raise ValueError(f"unknown prime policy {value!r}") from exc


_WORKER_EXECUTOR: Any = None
_WORKER_ACTIONS: list[Any] | None = None
_WORKER_LOG_DIR: Path | None = None


@contextmanager
def _capture_fds(out_path: Path, err_path: Path) -> Generator[None]:
    """Capture process and subprocess output by redirecting file descriptors."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved_out, saved_err = os.dup(1), os.dup(2)
    try:
        with out_path.open("wb") as out, err_path.open("wb") as err:
            os.dup2(out.fileno(), 1)
            os.dup2(err.fileno(), 2)
            try:
                yield
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
    finally:
        os.dup2(saved_out, 1)
        os.dup2(saved_err, 2)
        os.close(saved_out)
        os.close(saved_err)


def _stream_fileno(stream: Stream) -> int | None:
    """Return the writable descriptor a stream goes to, if it has one."""
    if isinstance(stream, int):
        return stream if stream >= 0 else None
    if stream is None:
        return None
    try:
        fileno = stream.fileno()
    except (OSError, ValueError):
        return None
    return fileno if fileno >= 0 else None


class _SlotOutputSink:
    """Write prefixed output bytes to a stream resolved before redirection.

    ``stream`` is resolved once, while file descriptors are still
    untouched: ``None`` writes to the default descriptor, descriptors that
    are about to be redirected are written through the copies saved before
    redirection, subprocess sentinels such as ``DEVNULL`` drop the output,
    and streams without a usable descriptor are written through the stream
    object itself.
    """

    def __init__(self, stream: Stream, saved: dict[int, int], default_fd: int) -> None:
        self._fd = -1
        self._text: TextIO | None = None
        if stream is None:
            self._fd = saved[default_fd]
        elif isinstance(stream, int):
            if stream >= 0:
                self._fd = saved.get(stream, stream)
        else:
            fileno = _stream_fileno(stream)
            if fileno is None:
                self._text = stream
            elif fileno in saved:
                self._fd = saved[fileno]
            else:
                # A separate, unredirected descriptor: writing through the
                # stream object cannot feed the pump its own output.
                self._text = stream

    def write(self, data: bytes) -> None:
        """Write ``data``, ignoring failures of the underlying target."""
        if not data:
            return
        if self._text is not None:
            self._text.write(data.decode("utf-8", errors="replace"))
            self._text.flush()
            return
        if self._fd < 0:
            return
        while data:
            try:
                written = os.write(self._fd, data)
            except OSError:
                return
            if not written:
                return
            data = data[written:]


def _pump_lines(
    read_fd: int,
    sink: _SlotOutputSink,
    marker: bytes,
    stop: threading.Event,
) -> None:
    """Forward pipe contents to ``sink``, prefixing each line with ``marker``."""
    pending = bytearray()

    def emit_complete_lines() -> None:
        while True:
            position = pending.find(b"\n")
            if position < 0:
                return
            sink.write(marker + bytes(pending[: position + 1]))
            del pending[: position + 1]

    while not stop.is_set():
        try:
            readable, _, _ = select.select([read_fd], [], [], 0.1)
            if not readable:
                continue
            data = os.read(read_fd, 65536)
        except (OSError, ValueError):
            break
        if not data:
            break  # end of file: every write end was closed
        pending.extend(data)
        emit_complete_lines()

    # The descriptors were restored: drain what is left without blocking.
    while True:
        try:
            readable, _, _ = select.select([read_fd], [], [], 0)
            if not readable:
                break
            data = os.read(read_fd, 65536)
        except (OSError, ValueError):
            break
        if not data:
            break
        pending.extend(data)
        emit_complete_lines()

    if pending:
        # Terminate the trailing partial line so it cannot merge with the
        # output of the next action.
        sink.write(marker + bytes(pending) + b"\n")


@contextmanager
def _live_slot_output(slot: int, stdout: Stream, stderr: Stream) -> Generator[None]:
    """Route all output issued in this process through prefixed live streams.

    Descriptors 1 and 2, plus whatever descriptors ``sys.stdout`` and
    ``sys.stderr`` actually go to (they can differ from 1 and 2, for
    instance under capture harnesses), are redirected to pipes so that
    logging, ``print()``, and subprocess output issued during a
    parent-process action is captured together with the action's stream
    output. Pump threads forward complete lines to the original outputs,
    prefixed with the slot label, as they arrive.
    """
    marker = f"<slot {slot}> ".encode()
    sys.stdout.flush()
    sys.stderr.flush()
    out_fds = list(
        dict.fromkeys(fd for fd in (1, _stream_fileno(sys.stdout)) if fd is not None)
    )
    # A pathological swap of the stdio descriptors must not pipe the same
    # descriptor twice: stdout wins, and stderr falls back to its saved copy.
    err_fds = [
        fd
        for fd in dict.fromkeys(
            fd for fd in (2, _stream_fileno(sys.stderr)) if fd is not None
        )
        if fd not in out_fds
    ]
    saved: dict[int, int] = {fd: os.dup(fd) for fd in (*out_fds, *err_fds)}
    out_read, out_write = os.pipe()
    err_read, err_write = os.pipe()
    stop = threading.Event()
    threads: list[threading.Thread] = []
    try:
        for fd in out_fds:
            os.dup2(out_write, fd)
        for fd in err_fds:
            os.dup2(err_write, fd)
        os.close(out_write)
        os.close(err_write)
        out_write = err_write = -1
        sinks = (
            _SlotOutputSink(stdout, saved, 1),
            _SlotOutputSink(stderr, saved, 2),
        )
        for read_fd, sink in zip((out_read, err_read), sinks, strict=True):
            thread = threading.Thread(
                target=_pump_lines,
                args=(read_fd, sink, marker, stop),
                daemon=True,
            )
            thread.start()
            threads.append(thread)
        yield
    finally:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        finally:
            for fd, original in saved.items():
                os.dup2(original, fd)
            stop.set()
            for thread in threads:
                if thread.is_alive():
                    thread.join(timeout=5)
            for fd in (
                out_write,
                err_write,
                out_read,
                err_read,
                *saved.values(),
            ):
                if fd >= 0:
                    os.close(fd)


def _get_project_vars_snapshot() -> ProjectVarInfo | None:
    """Return a copy of the worker's project variables, if available."""
    if _WORKER_EXECUTOR is None:
        return None
    project_info = getattr(_WORKER_EXECUTOR, "_project_info", None)
    project_vars = getattr(project_info, "project_vars", None)
    if isinstance(project_vars, ProjectVarInfo):
        return project_vars.model_copy(deep=True)
    return None


def _set_project_vars_snapshot(project_vars: ProjectVarInfo) -> None:
    """Replace the current process's project variables with a snapshot."""
    if _WORKER_EXECUTOR is None:
        return
    project_info = getattr(_WORKER_EXECUTOR, "_project_info", None)
    current = getattr(project_info, "project_vars", None)
    if isinstance(current, ProjectVarInfo):
        current.root.clear()
        current.root.update(project_vars.model_copy(deep=True).root)


def _mark_slot_output(text: str, slot: int) -> str:
    """Prefix each output line with the slot that produced it."""
    if not text:
        return text
    if not text.endswith("\n"):
        # Terminate the trailing line so this chunk cannot merge with the
        # output of the next action.
        text += "\n"
    marker = f"<slot {slot}> "
    return "".join(f"{marker}{line}" for line in text.splitlines(keepends=True))


def _worker_run(index: int, project_vars: ProjectVarInfo | None = None) -> Outcome:
    """Execute one action using state inherited from the parent process."""
    if _WORKER_EXECUTOR is None or _WORKER_ACTIONS is None or _WORKER_LOG_DIR is None:
        raise RuntimeError("parallel worker was not initialized")
    out_path = _WORKER_LOG_DIR / f"{index:04d}.out"
    err_path = _WORKER_LOG_DIR / f"{index:04d}.err"
    try:
        if project_vars is not None:
            _set_project_vars_snapshot(project_vars)
        with _capture_fds(out_path, err_path):
            _WORKER_EXECUTOR.execute(_WORKER_ACTIONS[index])
    except BaseException as exc:  # noqa: BLE001 - return worker failures
        (_WORKER_LOG_DIR / f"{index:04d}.traceback").write_text(traceback.format_exc())
        return Outcome(
            index,
            ok=False,
            error_type=type(exc).__name__,
            error_message=str(exc),
            out_path=out_path,
            err_path=err_path,
            project_vars=_get_project_vars_snapshot(),
        )
    return Outcome(
        index,
        ok=True,
        out_path=out_path,
        err_path=err_path,
        project_vars=_get_project_vars_snapshot(),
    )


def _get_part_list(execution_context: object) -> list[Part]:
    executor = getattr(execution_context, "_executor", None)
    return list(getattr(executor, "_part_list", ()))


def _get_cache_dir(execution_context: object) -> Path | None:
    executor = getattr(execution_context, "_executor", None)
    dirs = getattr(getattr(executor, "_project_info", None), "dirs", None)
    return getattr(dirs, "cache_dir", None)


@contextmanager
def _package_cache_lock(execution_context: object) -> Generator[None]:
    cache_dir = _get_cache_dir(execution_context)
    if cache_dir is None:
        yield
        return
    with packages.Repository.package_cache_lock(cache_dir):
        yield


# Overlay work is intrinsically serial while the stack is being assembled:
# each layer is built on top of the layers below it (whiteouts, opaque dirs,
# copy-ups, package installs/scripts), layer order is fixed, and layer hashes
# chain previous layers. Overlay writes are non-commutative and must be
# serialized. Read-only access to a fully assembled stack could in principle
# run concurrently, but the current OverlayManager, mountpoint/workdir, and
# CRAFT_OVERLAY are shared and forked workers share the mount namespace, so
# all overlay-touching actions stay in the parent.
def _action_touches_overlay(action: object, part_list: list[Part]) -> bool:
    step_name = getattr(getattr(action, "step", None), "name", None)
    action_type_name = getattr(getattr(action, "action_type", None), "name", None)
    if step_name == "OVERLAY" or action_type_name == "RERUN":
        return True
    if action_type_name == "SKIP":
        return False

    part_name = getattr(action, "part_name", None)
    part = next(
        (
            candidate
            for candidate in part_list
            if getattr(candidate, "name", None) == part_name
        ),
        None,
    )
    if part is None:
        return False

    has_overlay = bool(getattr(part, "has_overlay", False))
    organizes_to_overlay = bool(getattr(part, "organizes_to_overlay", False))
    if step_name == "STAGE":
        return has_overlay or organizes_to_overlay
    if step_name == "BUILD":
        return (
            has_overlay
            or organizes_to_overlay
            or has_overlay_visibility(part, part_list=part_list)
        )
    return False


def _action_fetches_stage_packages(action: object, part_list: list[Part]) -> bool:
    """Return whether executing action will fetch stage packages.

    Mirrors the conditions under which serial execution reaches
    ``refresh_packages_list``: a pull action that runs the pull handler
    (``UPDATE`` only updates source files) for a part whose effective
    stage package list is not made only of Chisel slices.
    """
    step_name = getattr(getattr(action, "step", None), "name", None)
    if step_name != "PULL":
        return False
    action_type_name = getattr(getattr(action, "action_type", None), "name", None)
    if action_type_name not in ("RUN", "RERUN"):
        return False

    part_name = getattr(action, "part_name", None)
    part = next(
        (
            candidate
            for candidate in part_list
            if getattr(candidate, "name", None) == part_name
        ),
        None,
    )
    if part is None:
        return False

    spec = getattr(part, "spec", None)
    package_names = getattr(spec, "stage_packages", None) or getattr(
        spec, "stage_slices", None
    )
    if not package_names:
        return False
    return not deb_utils.has_slices(package_names)


class SlotExecutor:
    """Execute a saved action plan through forked worker processes.

    Overlay-touching actions stay in the parent process because the overlay
    manager keeps mount and layer state there. By default they also act as
    barriers between the parallel actions surrounding them; the aggressive
    overlay policy only chains them in plan order. Project variables don't
    force actions into the parent process: readers and writers are ordered by
    the prerequisite graph, and updates made by workers are propagated back to
    the parent when the worker completes. The execution context's private
    executor is otherwise inherited by forked workers.
    """

    def __init__(  # noqa: PLR0913
        self,
        execution_context,  # noqa: ANN001
        actions: Sequence[Any],
        prerequisites: Sequence[Collection[int]],
        *,
        slots: int,
        log_dir: Path,
        footprints: Sequence[Any],
        policy: str = "lowest",
        overlay_policy: OverlayPolicy | str = OverlayPolicy.CONSERVATIVE,
        prime_policy: PrimePolicy | str = PrimePolicy.CONSERVATIVE,
        emit: Callable[[int, str, str], None] | None = None,
        on_dispatch: Callable[[int, int], None] | None = None,
        on_complete: Callable[[int, int, bool], None] | None = None,
        stdout: Stream = None,
        stderr: Stream = None,
    ) -> None:
        if len(actions) != len(prerequisites):
            raise ValueError("actions and prerequisites must have the same length")
        if len(footprints) != len(actions):
            raise ValueError("footprints and actions must have the same length")
        part_list = _get_part_list(execution_context)
        self._serial_actions = frozenset(
            index
            for index, (action, footprint) in enumerate(
                zip(actions, footprints, strict=True)
            )
            if _action_touches_overlay(action, part_list)
            or "overlay" in (footprint.reads | footprint.writes)
        )
        self._context = execution_context
        self._actions = list(actions)
        self._prerequisites = list(prerequisites)
        self._slots = slots
        self._policy = policy
        self._overlay_policy = OverlayPolicy.parse(overlay_policy)
        self._prime_policy = PrimePolicy.parse(prime_policy)
        self._log_dir = log_dir
        self._emit = emit or self._default_emit
        self._on_dispatch = on_dispatch
        self._on_complete = on_complete
        self._stdout = stdout
        self._stderr = stderr

    def run(self) -> RunResult:  # noqa: PLR0915
        """Execute the plan and emit captured output in plan order."""
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._clear_stale_logs()
        scheduler = Scheduler(
            self._effective_prerequisites(),
            self._slots,
            self._policy,
            priority=self._scheduler_priority(),
        )
        if "fork" not in multiprocessing.get_all_start_methods():
            logger.warning("fork is unavailable; executing the parallel plan serially")
            return self._run_serial()
        if self._serial_actions:
            logger.info(
                "executing %d overlay-touching action(s) serially in the parent "
                "process",
                len(self._serial_actions),
            )

        global _WORKER_EXECUTOR, _WORKER_ACTIONS, _WORKER_LOG_DIR  # noqa: PLW0603
        _WORKER_EXECUTOR = self._context._executor  # noqa: SLF001
        _WORKER_ACTIONS = self._actions
        _WORKER_LOG_DIR = self._log_dir

        # Refresh the package list in the parent before forking so workers
        # inherit the populated per-process cache entry and the whole run
        # performs at most one refresh, matching serial execution. Only do it
        # when a planned pull will fetch stage packages, i.e. when serial
        # execution would refresh as well. A failure here is not fatal:
        # workers that actually fetch packages retry the refresh themselves,
        # under the package cache lock.
        part_list = _get_part_list(self._context)
        if any(
            _action_fetches_stage_packages(action, part_list)
            for action in self._actions
        ):
            try:
                with _package_cache_lock(self._context):
                    packages.Repository.refresh_packages_list()
            except packages.errors.PackageListRefreshError as exc:
                logger.warning("Could not refresh the package list: %s", exc)

        events: list[tuple[str, int]] = []
        action_slot: dict[int, int] = {}
        output_slot: dict[int, int] = {}

        def emit_with_slot(index: int, out_text: str, err_text: str) -> None:
            slot = output_slot.get(index)
            if slot is not None:
                out_text = _mark_slot_output(out_text, slot)
                err_text = _mark_slot_output(err_text, slot)
            self._emit(index, out_text, err_text)

        emitter = OrderedEmitter(len(self._actions), emit_with_slot)
        # ProcessPoolExecutor doesn't expose which worker process runs a task,
        # so slots are tracked as orchestrator-level lanes numbered 1 to
        # slots: the lowest free lane is assigned at dispatch and released at
        # completion.
        busy_slots: set[int] = set()
        context = multiprocessing.get_context("fork")
        with ProcessPoolExecutor(max_workers=self._slots, mp_context=context) as pool:

            def launch(index: int) -> Future[Outcome]:
                events.append(("start", index))
                slot = next(
                    candidate
                    for candidate in range(1, self._slots + 1)
                    if candidate not in busy_slots
                )
                busy_slots.add(slot)
                action_slot[index] = slot
                report_slot = MAIN_SLOT if index in self._serial_actions else slot
                output_slot[index] = report_slot
                self._notify_dispatch(index, report_slot)
                if index in self._serial_actions:
                    return self._launch_serial_action(index)
                return pool.submit(_worker_run, index, _get_project_vars_snapshot())

            def on_done(outcome: Outcome) -> None:
                events.append(("finish", outcome.index))
                slot = action_slot.get(outcome.index)
                if slot is not None:
                    busy_slots.discard(slot)
                self._merge_project_vars(outcome)
                if self._on_complete is not None:
                    self._on_complete(
                        outcome.index,
                        output_slot.get(outcome.index, MAIN_SLOT),
                        outcome.ok,
                    )
                emitter.add(outcome)

            outcomes = scheduler.run(launch, on_done)

        emitter.close()
        return RunResult(outcomes, events)

    def _merge_project_vars(self, outcome: Outcome) -> None:
        """Merge project variable updates from a worker into the parent."""
        if outcome.project_vars is None:
            return
        executor = getattr(self._context, "_executor", None)
        project_info = getattr(executor, "_project_info", None)
        project_vars = getattr(project_info, "project_vars", None)
        if not isinstance(project_vars, ProjectVarInfo):
            return
        action = self._actions[outcome.index]
        project_vars.update_from(
            outcome.project_vars, getattr(action, "part_name", None)
        )

    def _effective_prerequisites(self) -> list[frozenset[int]]:
        """Apply the overlay and prime scheduling policies to prerequisites."""
        prerequisites = [set(p) for p in self._prerequisites]
        if self._prime_policy is PrimePolicy.AGGRESSIVE:
            self._apply_aggressive_prime_policy(prerequisites)
        if self._overlay_policy is OverlayPolicy.CONSERVATIVE:
            for index in self._serial_actions:
                prerequisites[index].update(range(index))
                for later in range(index + 1, len(prerequisites)):
                    prerequisites[later].add(index)
            return [frozenset(p) for p in prerequisites]

        previous: int | None = None
        for index in sorted(self._serial_actions):
            if previous is not None:
                prerequisites[index].add(previous)
            previous = index
        return [frozenset(p) for p in prerequisites]

    def _apply_aggressive_prime_policy(self, prerequisites: list[set[int]]) -> None:
        """Let each PRIME depend on its own STAGE and chain PRIME actions."""
        prime_indices = [
            index
            for index, action in enumerate(self._actions)
            if getattr(getattr(action, "step", None), "name", None) == "PRIME"
        ]
        for index in prime_indices:
            part_name = getattr(self._actions[index], "part_name", None)
            prerequisites[index] = {
                prereq
                for prereq in prerequisites[index]
                if not (
                    prereq < len(self._actions)
                    and getattr(
                        getattr(self._actions[prereq], "step", None), "name", None
                    )
                    in {"STAGE", "PRIME"}
                    and getattr(self._actions[prereq], "part_name", None) != part_name
                )
            }

        previous: int | None = None
        for index in prime_indices:
            if previous is not None:
                prerequisites[index].add(previous)
            previous = index

    def _scheduler_priority(self) -> Callable[[int], int] | None:
        if self._prime_policy is not PrimePolicy.AGGRESSIVE:
            return None
        return lambda index: (
            0
            if getattr(getattr(self._actions[index], "step", None), "name", None)
            == "PRIME"
            else 1
        )

    def _launch_serial_action(self, index: int) -> Future[Outcome]:
        future: Future[Outcome] = Future()
        future.set_result(self._execute_in_parent(index))
        return future

    def _execute_in_parent(self, index: int, *, capture: bool = True) -> Outcome:
        try:
            if capture:
                with _live_slot_output(MAIN_SLOT, self._stdout, self._stderr):
                    self._context._executor.execute(  # noqa: SLF001
                        self._actions[index]
                    )
            else:
                self._context._executor.execute(  # noqa: SLF001
                    self._actions[index],
                    stdout=self._stdout,
                    stderr=self._stderr,
                )
        except Exception as exc:  # noqa: BLE001 - reported like workers
            (self._log_dir / f"{index:04d}.traceback").write_text(
                traceback.format_exc()
            )
            return Outcome(
                index,
                ok=False,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
        return Outcome(index, ok=True)

    def _clear_stale_logs(self) -> None:
        for index in range(len(self._actions)):
            for suffix in ("out", "err", "traceback"):
                (self._log_dir / f"{index:04d}.{suffix}").unlink(missing_ok=True)

    def _run_serial(self) -> RunResult:
        """Run a guarded plan in the parent process."""
        outcomes: list[Outcome | None] = [None] * len(self._actions)
        events: list[tuple[str, int]] = []
        for index in range(len(self._actions)):
            events.append(("start", index))
            self._notify_dispatch(index, MAIN_SLOT)
            outcome = self._execute_in_parent(index, capture=False)
            outcomes[index] = outcome
            events.append(("finish", index))
            if self._on_complete is not None:
                self._on_complete(index, MAIN_SLOT, outcome.ok)
            if not outcome.ok:
                break
        return RunResult(outcomes, events)

    def _notify_dispatch(self, index: int, slot: int) -> None:
        """Report that an action is about to be dispatched or executed.

        :param slot: The slot reported for the action: worker actions report
            their slot numbered from 1, and actions executed in the parent
            process report ``MAIN_SLOT``. A parent-process action still
            occupies a scheduling lane until it completes.
        """
        if self._on_dispatch is not None:
            self._on_dispatch(index, slot)

    def _default_emit(
        self,
        index: int,  # noqa: ARG002
        out_text: str,
        err_text: str,
    ) -> None:
        if out_text:
            sys.stdout.write(out_text)
            sys.stdout.flush()
        if err_text:
            sys.stderr.write(err_text)
            sys.stderr.flush()
