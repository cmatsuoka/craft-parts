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

import pytest
from craft_parts.parallel import Footprint, PrerequisiteTracker


def fp(reads=(), writes=()):
    return Footprint(frozenset(reads), frozenset(writes))


def test_read_after_write():
    t = PrerequisiteTracker()
    t.add(fp(writes={"r"}))
    assert t.add(fp(reads={"r"})) == {0}


def test_write_after_read():
    t = PrerequisiteTracker()
    t.add(fp(writes={"r"}))
    t.add(fp(reads={"r"}))
    t.add(fp(reads={"r"}))
    assert t.add(fp(writes={"r"})) == {0, 1, 2}


def test_write_after_write():
    t = PrerequisiteTracker()
    t.add(fp(writes={"r"}))
    assert t.add(fp(writes={"r"})) == {0}


def test_readers_reset_after_write():
    t = PrerequisiteTracker()
    t.add(fp(reads={"r"}))
    t.add(fp(writes={"r"}))
    assert t.add(fp(writes={"r"})) == {1}


def test_independent_actions():
    t = PrerequisiteTracker()
    t.add(fp(reads={"a"}, writes={"x"}))
    assert t.add(fp(reads={"a"}, writes={"y"})) == frozenset()


def test_extra_edges():
    t = PrerequisiteTracker()
    t.add(fp(writes={"x"}))
    assert t.add(fp(writes={"y"}), extra=frozenset({0})) == {0}


def test_forward_extra_edge_rejected():
    t = PrerequisiteTracker()
    with pytest.raises(ValueError, match="forward"):
        t.add(fp(), extra=frozenset({0}))

    assert t.add(fp(writes={"r"})) == frozenset()
