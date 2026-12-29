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

"""Parallel lifecycle scheduling and execution primitives."""

from .footprints import Footprint, PlanContext, Tier, footprint, resources
from .scheduler import OrderedEmitter, Outcome, RunResult, Scheduler
from .slot_executor import MAIN_SLOT, OverlayPolicy, PrimePolicy, SlotExecutor
from .tracker import PrerequisiteTracker

__all__ = [
    "Footprint",
    "MAIN_SLOT",
    "OrderedEmitter",
    "Outcome",
    "OverlayPolicy",
    "PlanContext",
    "PrerequisiteTracker",
    "PrimePolicy",
    "RunResult",
    "Scheduler",
    "SlotExecutor",
    "Tier",
    "footprint",
    "resources",
]
