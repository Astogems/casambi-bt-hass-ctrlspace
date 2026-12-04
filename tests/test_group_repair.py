"""Tests for deciding which group members need a direct command.

Like the curtain tests, the module has no Home Assistant or CasambiBt imports
and is loaded straight from its file.
"""

import importlib.util
from pathlib import Path
import sys

_PATH = (
    Path(__file__).parent.parent / "custom_components" / "casambi_bt" / "group_repair.py"
)
_SPEC = importlib.util.spec_from_file_location("group_repair", _PATH)
assert _SPEC is not None
assert _SPEC.loader is not None
gr = importlib.util.module_from_spec(_SPEC)
sys.modules["group_repair"] = gr
_SPEC.loader.exec_module(gr)

OFF = gr.RepairAction.OFF
ON = gr.RepairAction.ON
LEVEL = gr.RepairAction.LEVEL


def dimmer(device_id, level, online=True):
    """A dimmable member at ``level`` (0 means off)."""
    return gr.MemberState(device_id, online, level > 0, True, level)


def switch(device_id, on, online=True):
    """A switch-only member."""
    return gr.MemberState(device_id, online, on, False, None)


def plan(members, **target):
    return [
        (r.device_id, r.action, r.level)
        for r in gr.plan_repairs(members, gr.GroupTarget(**target))
    ]


def test_off_repairs_only_members_still_on() -> None:
    members = [dimmer(1, 0), dimmer(2, 180), switch(3, True), switch(4, False)]
    assert plan(members, on=False) == [(2, OFF, None), (3, OFF, None)]


def test_offline_members_are_skipped() -> None:
    assert plan([dimmer(1, 180, online=False)], on=False) == []
    assert plan([dimmer(1, 0, online=False)], on=True, level=200) == []


def test_level_zero_means_off() -> None:
    assert plan([dimmer(1, 90)], on=True, level=0) == [(1, OFF, None)]


def test_explicit_level_fixes_off_and_wrong_level() -> None:
    members = [dimmer(1, 200), dimmer(2, 0), dimmer(3, 120), dimmer(4, 202)]
    assert plan(members, on=True, level=200) == [(2, LEVEL, 200), (3, LEVEL, 200)]


def test_explicit_level_turns_on_switch_members() -> None:
    members = [switch(1, False), switch(2, True)]
    assert plan(members, on=True, level=150) == [(1, ON, None)]


def test_plain_on_brings_stragglers_to_common_level() -> None:
    members = [dimmer(1, 140), dimmer(2, 140), dimmer(3, 90), dimmer(4, 0)]
    assert plan(members, on=True) == [(4, LEVEL, 140)]


def test_plain_on_without_reference_restores_last_level() -> None:
    members = [dimmer(1, 0), switch(2, False), switch(3, True)]
    assert plan(members, on=True) == [(1, ON, None), (2, ON, None)]


def test_nothing_to_do_when_every_member_followed() -> None:
    assert plan([dimmer(1, 140), switch(2, True)], on=True) == []
    assert plan([dimmer(1, 0), switch(2, False)], on=False) == []
