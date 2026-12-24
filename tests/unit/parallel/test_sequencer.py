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

"""Tests of prerequisite recording in the craft-parts sequencer."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from craft_parts.infos import ProjectInfo, ProjectVar, ProjectVarInfo
from craft_parts.overlays import LayerHash
from craft_parts.parts import Part
from craft_parts.sequencer import Sequencer
from craft_parts.steps import Step

if TYPE_CHECKING:
    from pathlib import Path


class PlainSequencer(Sequencer):
    """A sequencer that skips prerequisite recording."""

    def _record_action(self, part, step, action):
        pass


def _parts(parts: dict[str, dict[str, object]]) -> list[Part]:
    return [Part(name, {"plugin": "nil", **spec}) for name, spec in parts.items()]


def _sequencer(
    new_dir: Path,
    parts: dict[str, dict[str, object]],
    *,
    project_vars: ProjectVarInfo | None = None,
    base_layer_hash: LayerHash | None = None,
) -> Sequencer:
    info = ProjectInfo(
        application_name="test",
        cache_dir=new_dir,
        project_vars=project_vars,
    )
    return Sequencer(
        part_list=_parts(parts),
        project_info=info,
        base_layer_hash=base_layer_hash,
    )


def _ancestors(prereqs):
    ancestors = []
    for pre in prereqs:
        a = set(pre)
        for j in pre:
            a |= ancestors[j]
        ancestors.append(a)
    return ancestors


def _check(seq: Sequencer, actions) -> list[set[int]]:
    prereqs = seq.prerequisites
    fps = seq.footprints
    assert len(prereqs) == len(actions) == len(fps)
    ancestors = _ancestors(prereqs)
    for i in range(len(actions)):
        assert all(j < i for j in prereqs[i])
        assert seq.sequencer_edges[i] <= ancestors[i]
        for j in range(i):
            if fps[j].conflicts_with(fps[i]):
                assert j in ancestors[i], f"conflict {j} -> {i} not ordered"
    return ancestors


def _index(actions, part, step, kind="RUN"):
    return next(
        i
        for i, a in enumerate(actions)
        if (a.part_name, a.step.name, a.action_type.name) == (part, step, kind)
    )


PROJECTS = [
    {"a": {}, "b": {}},
    {"a": {}, "b": {"after": ["a"]}, "c": {}},
    {"a": {}, "b": {"after": ["a"]}, "c": {"after": ["b"]}},
    {"a": {"after": ["c", "d"]}, "b": {}, "c": {}, "d": {}},
]


@pytest.mark.parametrize("parts", PROJECTS)
def test_plan_is_unchanged(new_dir, parts):
    info = ProjectInfo(application_name="test", cache_dir=new_dir)
    part_list = _parts(parts)
    plain = PlainSequencer(part_list=part_list, project_info=info)
    reference = plain.plan(Step.PRIME)
    seq = Sequencer(part_list=part_list, project_info=info)
    actions = seq.plan(Step.PRIME)
    assert sorted(map(repr, actions)) == sorted(map(repr, reference))
    _check(seq, actions)


@pytest.mark.parametrize("parts", PROJECTS)
def test_prerequisites_are_sufficient(new_dir, parts):
    seq = _sequencer(new_dir, parts)
    actions = seq.plan(Step.PRIME)
    _check(seq, actions)


def test_coarse_build_waits_for_unrelated_stage(new_dir):
    seq = _sequencer(new_dir, {"a": {}, "b": {"after": ["a"]}, "c": {}})
    actions = seq.plan(Step.PRIME)
    ancestors = _check(seq, actions)
    assert _index(actions, "a", "STAGE") in ancestors[_index(actions, "c", "BUILD")]


def test_overlay_steps_are_chained(new_dir, enable_overlay_feature):
    base = new_dir / "base"
    base.mkdir()
    seq = _sequencer(
        new_dir,
        {"a": {"overlay-packages": ["hello"]}, "b": {}, "c": {"after": ["a"]}},
        base_layer_hash=LayerHash(b"base"),
    )
    actions = seq.plan(Step.PRIME)
    ancestors = _check(seq, actions)
    overlays = [
        i
        for i, a in enumerate(actions)
        if a.step == Step.OVERLAY and a.action_type.name != "SKIP"
    ]
    for earlier, later in zip(overlays, overlays[1:], strict=False):
        assert earlier in ancestors[later]
    assert overlays[-1] not in ancestors[_index(actions, "b", "BUILD")]


def test_project_var_owner(new_dir):
    project_vars = ProjectVarInfo.unmarshal(
        {"version": ProjectVar(value="", part_name="a").marshal()}
    )
    seq = _sequencer(
        new_dir,
        {"a": {}, "b": {"override-build": "craftctl get version"}, "c": {}},
        project_vars=project_vars,
    )
    actions = seq.plan(Step.PRIME)
    ancestors = _check(seq, actions)
    assert _index(actions, "a", "BUILD") in ancestors[_index(actions, "b", "BUILD")]
    assert seq.context.project_var_parts == {"a"}
