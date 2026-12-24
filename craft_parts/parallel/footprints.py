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

"""Read/write footprints of lifecycle actions.

A footprint is the set of resources an action reads and the set it writes.
Two actions conflict if one writes a resource the other reads or writes.  The
prerequisites of an action are the earlier actions it conflicts with, so the
footprints must over-approximate what the action really touches.

The footprints come in tiers.  ``COARSE`` describes craft-parts as it is.  The
other tiers describe opt-in execution modes that change what an action may
see, and are only valid if the executor implements them.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from craft_parts.infos import ProjectVarInfo

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from craft_parts.parts import Part

PROJECT_VARS = "project-vars"
OVERLAY = "overlay"
STAGE = "stage"
PRIME = "prime"

_SCRIPTLET_KEYS = {
    "PULL": ("override_pull",),
    "OVERLAY": ("override_overlay", "overlay_script"),
    "BUILD": ("override_build",),
    "STAGE": ("override_stage",),
    "PRIME": ("override_prime",),
}


class Tier(enum.Enum):
    """How finely the shared trees are split into resources."""

    COARSE = "coarse"
    """craft-parts as implemented: one shared stage tree and one prime tree."""

    STRICT_DEPS = "strict-deps"
    """Per-part stage trees.  A build sees only the stage trees of the parts it
    depends on (transitively), and the collision check compares a part with
    the parts already staged rather than with every install dir."""

    PER_PART_PRIME = "per-part-prime"
    """STRICT_DEPS, plus per-part prime trees merged at the end."""


@dataclass(frozen=True)
class Footprint:
    """The resources an action reads and writes."""

    reads: frozenset[str]
    writes: frozenset[str]

    def conflicts_with(self, other: Footprint) -> bool:
        """Whether the two actions must keep their plan order."""
        return bool(
            self.writes & (other.reads | other.writes) or self.reads & other.writes
        )


@dataclass(frozen=True)
class PlanContext:
    """Facts about the parts that the footprints depend on."""

    part_names: tuple[str, ...]
    dependencies: Mapping[str, frozenset[str]]
    """Transitive `after` dependencies of each part."""
    has_overlay: frozenset[str] = frozenset()
    viewers: frozenset[str] = frozenset()
    """Parts with overlay visibility (parts.has_overlay_visibility)."""
    organizes_to_overlay: frozenset[str] = frozenset()
    project_var_parts: frozenset[str] = frozenset()
    """Parts that adopt (may set) a project variable."""
    scriptlets: Mapping[str, frozenset[str]] = field(default_factory=dict)
    """Steps for which each part has a user scriptlet."""

    @classmethod
    def from_parts(
        cls,
        part_list: Iterable[Part],
        *,
        viewers: Iterable[Part],
        project_vars: ProjectVarInfo | None = None,
    ) -> PlanContext:
        """Build the context from craft-parts `Part` objects."""
        from craft_parts import parts as cp_parts  # noqa: PLC0415

        parts = list(part_list)
        deps = {
            part.name: frozenset(
                dependency.name
                for dependency in cp_parts.part_dependencies(
                    part, part_list=parts, recursive=True
                )
            )
            for part in parts
        }
        scriptlets = {
            part.name: frozenset(
                step
                for step, keys in _SCRIPTLET_KEYS.items()
                if any(getattr(part.spec, key, None) is not None for key in keys)
            )
            for part in parts
        }
        return cls(
            part_names=tuple(part.name for part in parts),
            dependencies=deps,
            has_overlay=frozenset(part.name for part in parts if part.has_overlay),
            viewers=frozenset(part.name for part in viewers),
            organizes_to_overlay=frozenset(
                part.name for part in parts if part.organizes_to_overlay
            ),
            project_var_parts=frozenset(_project_var_parts(project_vars)),
            scriptlets=scriptlets,
        )


def _project_var_parts(project_vars: ProjectVarInfo | None) -> set[str]:
    """Collect the part names that adopt a project variable."""
    if project_vars is None:
        return set()
    found: set[str] = set()
    for value in project_vars.root.values():
        if isinstance(value, ProjectVarInfo):
            found |= _project_var_parts(value)
        elif value.part_name:
            found.add(value.part_name)
    return found


def src(part: str) -> str:
    """Return the source-tree resource for a part."""
    return f"src:{part}"


def inst(part: str) -> str:
    """Return the install-tree resource for a part."""
    return f"install:{part}"


def stage_of(part: str) -> str:
    """Return the per-part stage-tree resource for a part."""
    return f"stage:{part}"


def prime_of(part: str) -> str:
    """Return the per-part prime-tree resource for a part."""
    return f"prime:{part}"


def resources(ctx: PlanContext, tier: Tier = Tier.COARSE) -> frozenset[str]:  # noqa: ARG001
    """All resources a plan over these parts can touch."""
    res = {OVERLAY, PROJECT_VARS, STAGE, PRIME}
    for part in ctx.part_names:
        res |= {src(part), inst(part), stage_of(part), prime_of(part)}
    return frozenset(res)


def footprint(  # noqa: PLR0912, PLR0915
    part: str,
    step: str,
    action_type: str,
    ctx: PlanContext,
    tier: Tier = Tier.COARSE,
    *,
    has_project_vars: bool = False,
) -> Footprint:
    """Return the footprint of an action.

    :param part: The part name.
    :param step: The step name, e.g. ``"BUILD"``.
    :param action_type: The action type name, e.g. ``"RUN"`` or ``"SKIP"``.
    :param has_project_vars: Whether a SKIP action carries project variables
        to restore.
    """
    reads: set[str] = set()
    writes: set[str] = set()

    if action_type == "SKIP":
        if has_project_vars:
            writes.add(PROJECT_VARS)
        return Footprint(frozenset(reads), frozenset(writes))

    viewer = part in ctx.viewers
    strict = tier in (Tier.STRICT_DEPS, Tier.PER_PART_PRIME)

    if step == "PULL":
        writes.add(src(part))
    elif step == "OVERLAY":
        reads |= {src(part), OVERLAY}
        writes.add(OVERLAY)
    elif step == "BUILD":
        reads.add(src(part))
        if strict:
            reads |= {stage_of(dep) for dep in ctx.dependencies.get(part, ())}
        else:
            reads.add(STAGE)
        writes.add(inst(part))
        if viewer or part in ctx.organizes_to_overlay:
            reads.add(OVERLAY)
            writes.add(OVERLAY)
    elif step == "STAGE":
        reads.add(inst(part))
        if strict:
            reads |= {stage_of(p) for p in ctx.part_names}
            writes.add(stage_of(part))
        else:
            reads |= {inst(p) for p in ctx.part_names} | {STAGE}
            writes.add(STAGE)
        if part in ctx.has_overlay or part in ctx.organizes_to_overlay:
            reads.add(OVERLAY)
    elif step == "PRIME":
        if strict:
            reads |= {stage_of(p) for p in ctx.part_names}
        else:
            reads.add(STAGE)
        if tier == Tier.PER_PART_PRIME:
            writes.add(prime_of(part))
        else:
            reads.add(PRIME)
            writes.add(PRIME)
    else:
        raise ValueError(f"unknown step {step!r}")

    reads.add(inst(part))
    if strict:
        reads |= {stage_of(dep) for dep in ctx.dependencies.get(part, ())}
    else:
        reads.add(STAGE)

    if action_type == "RERUN":
        order = ["PULL", "OVERLAY", "BUILD", "STAGE", "PRIME"]
        cleaned = set(order[order.index(step) :])
        reads.add(OVERLAY)
        if "OVERLAY" in cleaned:
            writes.add(OVERLAY)
        if "BUILD" in cleaned:
            writes.add(inst(part))
        if "STAGE" in cleaned:
            reads.add(inst(part))
            if strict:
                reads.add(stage_of(part))
                writes.add(stage_of(part))
            else:
                reads.add(STAGE)
                writes.add(STAGE)
        if tier == Tier.PER_PART_PRIME:
            writes.add(prime_of(part))
        else:
            reads.add(PRIME)
            writes.add(PRIME)

    if part in ctx.project_var_parts:
        reads.add(PROJECT_VARS)
        writes.add(PROJECT_VARS)
    elif step in ctx.scriptlets.get(part, ()):
        reads.add(PROJECT_VARS)

    return Footprint(frozenset(reads), frozenset(writes))
