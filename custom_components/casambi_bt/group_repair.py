"""Decide which group members need a direct command after a group command.

A group command is written once to the node Home Assistant is connected to,
which floods it through the Casambi mesh. Nothing acknowledges it, so any
member can miss it and keep its old state while the rest of the group
switches. After a group command the integration waits for the members to
report their state and sends a unit-addressed command, which is reliable, to
each member that did not follow.

Like curtain_profiles, this module imports neither Home Assistant nor
CasambiBt so it can be unit tested on its own.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Final

# How far a reported level may be from the requested one and still count as
# followed. Reports can be a step or two off what was asked for.
LEVEL_TOLERANCE: Final = 2


@dataclass(frozen=True)
class GroupTarget:
    """What a group command asked every member to do."""

    on: bool
    # The brightness the command set, if it set one.
    level: int | None = None


@dataclass(frozen=True)
class MemberState:
    """The last state a group member reported."""

    device_id: int
    online: bool
    is_on: bool
    has_dimmer: bool
    dimmer: int | None


class RepairAction(Enum):
    """The direct command a member needs."""

    OFF = "off"
    # Turn on to the unit's own last level.
    ON = "on"
    # Set an explicit level.
    LEVEL = "level"


@dataclass(frozen=True)
class Repair:
    """A direct command for one member."""

    device_id: int
    action: RepairAction
    level: int | None = None


def plan_repairs(members: Iterable[MemberState], target: GroupTarget) -> list[Repair]:
    """Return the direct commands needed to bring members to the target.

    Offline members are skipped: nothing sent now would reach them.
    """
    members = [m for m in members if m.online]

    if target.level is not None and target.level <= 0:
        target = GroupTarget(on=False)

    if not target.on:
        return [Repair(m.device_id, RepairAction.OFF) for m in members if m.is_on]

    # A member that missed "turn on" may also have a last level of 0, in which
    # case its own turn-on would leave it dark. Bring it to the level the
    # members that did turn on settled at instead.
    reference = target.level if target.level is not None else _common_level(members)

    repairs: list[Repair] = []
    for m in members:
        if m.has_dimmer and target.level is not None:
            if (
                not m.is_on
                or m.dimmer is None
                or abs(m.dimmer - target.level) > LEVEL_TOLERANCE
            ):
                repairs.append(Repair(m.device_id, RepairAction.LEVEL, target.level))
        elif not m.is_on:
            if m.has_dimmer and reference is not None:
                repairs.append(Repair(m.device_id, RepairAction.LEVEL, reference))
            else:
                repairs.append(Repair(m.device_id, RepairAction.ON))
    return repairs


def _common_level(members: Iterable[MemberState]) -> int | None:
    """Return the most common level among members that are on and dimmable."""
    levels = Counter(
        m.dimmer for m in members if m.is_on and m.has_dimmer and m.dimmer
    )
    if not levels:
        return None
    return levels.most_common(1)[0][0]
