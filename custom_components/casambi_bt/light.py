"""Support for Casambi compatible lights."""

from __future__ import annotations

from abc import ABCMeta
import asyncio
from copy import copy
import logging
from typing import Any, Final, cast

from CasambiBt import (
    Casambi,
    ColorSource,
    Group,
    Unit,
    UnitControlType,
    UnitState,
    _operation,
)

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_RGB_COLOR,
    ATTR_RGBW_COLOR,
    ATTR_XY_COLOR,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import CasambiApi
from .const import CONF_IMPORT_GROUPS, DOMAIN
from .entities import (
    CasambiEntity,
    CasambiNetworkGroup,
    CasambiUnitEntity,
    TypedEntityDescription,
)
from .group_repair import (
    GroupTarget,
    MemberState,
    Repair,
    RepairAction,
    plan_repairs,
)

CASA_LIGHT_CTRL_TYPES: Final[list[UnitControlType]] = [
    UnitControlType.DIMMER,
    UnitControlType.RGB,
    UnitControlType.WHITE,
    UnitControlType.ONOFF,
    UnitControlType.TEMPERATURE,
]

_LOGGER = logging.getLogger(__name__)

# After a group command, how long to wait for the members to report their new
# state before checking which ones did not follow. Long enough for the reports
# to come back through the mesh, short enough that a straggler being fixed
# still reads as part of the same action.
GROUP_VERIFY_DELAY: Final = 1.0

# How many rounds of direct commands to send to members that did not follow,
# before giving up and logging a warning.
GROUP_REPAIR_ROUNDS: Final = 2


def _unit_color_modes(unit: Unit) -> set[str]:
    """Return the Home Assistant colour modes a unit supports."""
    supported: set[str] = set()
    unit_modes = [uc.type for uc in unit.unitType.controls]

    if UnitControlType.RGB in unit_modes and UnitControlType.WHITE in unit_modes:
        supported.add(ColorMode.RGBW)
    elif UnitControlType.RGB in unit_modes:
        supported.add(ColorMode.RGB)
    if UnitControlType.TEMPERATURE in unit_modes:
        supported.add(ColorMode.COLOR_TEMP)
    if UnitControlType.XY in unit_modes:
        supported.add(ColorMode.XY)

    if len(supported) == 0:
        if UnitControlType.DIMMER in unit_modes:
            supported.add(ColorMode.BRIGHTNESS)
        elif UnitControlType.ONOFF in unit_modes:
            supported.add(ColorMode.ONOFF)
        else:
            supported.add(ColorMode.UNKNOWN)

    return supported


def _is_light(unit: Unit) -> bool:
    """Return True if the unit is a light rather than, say, a curtain motor."""
    return any(uc.type in CASA_LIGHT_CTRL_TYPES for uc in unit.unitType.controls)


def _is_onoff_only(unit: Unit) -> bool:
    """Return True if the unit can only be switched, not dimmed or coloured."""
    return _unit_color_modes(unit) == {ColorMode.ONOFF}


async def _send_unit_off(casa: Casambi, unit: Unit) -> None:
    """Turn one unit off.

    Units that can only be switched ignore SetLevel 0 for unknown reasons, so
    they get an all-zero SetState instead.
    """
    if _is_onoff_only(unit):
        await casa._send(  # noqa: SLF001
            unit, bytes(unit.unitType.stateLength), _operation.OpCode.SetState
        )
    else:
        await casa.setLevel(unit, 0)


def _member_state(unit: Unit) -> MemberState:
    """Snapshot the last state a unit reported, for plan_repairs."""
    return MemberState(
        device_id=unit.deviceId,
        online=unit.online,
        is_on=unit.is_on,
        has_dimmer=unit.unitType.get_control(UnitControlType.DIMMER) is not None,
        dimmer=unit.state.dimmer if unit.state is not None else None,
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the Casambi light entities."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]

    light_entities: list[CasambiLight] = [
        CasambiLightUnit(casa_api, u) for u in casa_api.get_units(CASA_LIGHT_CTRL_TYPES)
    ]

    group_entities: list[CasambiLight] = []
    if config_entry.data[CONF_IMPORT_GROUPS]:
        # A group made only of curtain motors (or other non-lights) gets no
        # light entity: switching it "off" would drive the motors.
        group_entities = [
            CasambiLightGroup(casa_api, g)
            for g in casa_api.get_groups()
            if not g.units or any(_is_light(u) for u in g.units)
        ]

    async_add_entities(light_entities + group_entities)


class CasambiLight(CasambiEntity, LightEntity, metaclass=ABCMeta):
    """Defines a Casambi light entity base class.

    This class contains common functionality for units and groups.
    """

    def __init__(
        self, api: CasambiApi, description: TypedEntityDescription, obj: Group | Unit
    ) -> None:
        """Initialize a Casambi light entity base class."""

        # Effects and transitions aren't supported
        self._attr_supported_features = LightEntityFeature(0)

        self._attr_color_mode = self._mode_helper(self.supported_color_modes)

        self._obj: Group | Unit
        super().__init__(api, description, obj)

    def _capabilities_helper(self, unit: Unit) -> set[str]:
        return _unit_color_modes(unit)

    def _mode_helper(self, modes: set[ColorMode] | set[str] | None) -> str:
        if modes:
            if ColorMode.RGBW in modes:
                return ColorMode.RGBW
            if ColorMode.RGB in modes:
                return ColorMode.RGB
            if ColorMode.XY in modes:
                return ColorMode.XY
            if ColorMode.COLOR_TEMP in modes:
                return ColorMode.COLOR_TEMP
            if ColorMode.BRIGHTNESS in modes:
                return ColorMode.BRIGHTNESS
            if ColorMode.ONOFF in modes:
                return ColorMode.ONOFF
        return ColorMode.UNKNOWN

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the entity of."""
        await self._api.execute(lambda: self._api.casa.setLevel(self._obj, 0))


class CasambiLightUnit(CasambiLight, CasambiUnitEntity):
    """Defines a Casambi light entity."""

    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize a Casambi light entity."""
        self._attr_supported_color_modes = self._capabilities_helper(unit)

        temp_control = unit.unitType.get_control(UnitControlType.TEMPERATURE)
        if temp_control is not None:
            self._attr_min_color_temp_kelvin = temp_control.min
            self._attr_max_color_temp_kelvin = temp_control.max

        desc = TypedEntityDescription(key=unit.uuid, name=None, entity_type="light")

        self._obj: Unit
        super().__init__(api, desc, unit)

    @property
    def is_on(self) -> bool:
        """Return True if the unit is on."""
        return self._obj.is_on

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the unit."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.dimmer
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the unit."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgbw color of the unit."""
        unit = cast("Unit", self._obj)
        if (
            unit.state is not None
            and unit.state.rgb is not None
            and unit.state.white is not None
        ):
            return (*unit.state.rgb, unit.state.white)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value."""
        unit = cast("Unit", self._obj)
        if unit.state is not None:
            return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the unit."""
        unit = cast("Unit", self._obj)
        self._api.note_command([unit])
        state = copy(unit.state)
        if not state:
            state = UnitState()

        # According to docs (https://developers.home-assistant.io/docs/core/entity/light#turn-on-light-device)
        # we only ever get a single color attribute but there may be other non-color ones.
        set_state = False
        if ATTR_BRIGHTNESS in kwargs:
            state.dimmer = kwargs[ATTR_BRIGHTNESS]
            set_state = True
        if ATTR_RGBW_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGBW_COLOR][:3]
            state.white = kwargs[ATTR_RGBW_COLOR][3]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_RGB_COLOR in kwargs:
            state.rgb = kwargs[ATTR_RGB_COLOR]
            state.colorsource = ColorSource.RGB
            set_state = True
        if ATTR_COLOR_TEMP_KELVIN in kwargs:
            state.temperature = kwargs[ATTR_COLOR_TEMP_KELVIN]
            state.colorsource = ColorSource.TEMPERATURE
            set_state = True
        if ATTR_XY_COLOR in kwargs:
            state.xy = kwargs[ATTR_XY_COLOR]
            state.colorsource = ColorSource.XY
            set_state = True

        if set_state:
            await self._api.execute(lambda: self._api.casa.setUnitState(unit, state))
        else:
            await self._api.execute(lambda: self._api.casa.turnOn(self._obj))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the unit."""
        unit = cast("Unit", self._obj)
        self._api.note_command([unit])
        await self._api.execute(lambda: _send_unit_off(self._api.casa, unit))


class CasambiLightGroup(CasambiLight, CasambiNetworkGroup):
    """Defines a Casambi group entity."""

    def __init__(self, api: CasambiApi, group: Group) -> None:
        """Initialize a Casambi group entity."""

        # Find union of supported color modes.
        supported_modes: set[str] = set()
        for unit in group.units:
            supported_modes = supported_modes.union(self._capabilities_helper(unit))

        # Colour temperature is supported for groups: Casambi.setTemperature
        # takes a Group target and sends the group-addressed SetTemperature
        # opcode. Use the intersection of the member ranges rather than the
        # union, so every value Home Assistant offers is reachable by every
        # unit in the group.
        if ColorMode.COLOR_TEMP in supported_modes:
            temp_controls = []
            for unit in group.units:
                control = unit.unitType.get_control(UnitControlType.TEMPERATURE)
                if control is not None and control.min and control.max:
                    temp_controls.append(control)

            low = max((c.min for c in temp_controls), default=0)
            high = min((c.max for c in temp_controls), default=0)
            if temp_controls and low < high:
                self._attr_min_color_temp_kelvin = low
                self._attr_max_color_temp_kelvin = high
            else:
                # No usable common range, so the mode can't be offered.
                supported_modes.remove(ColorMode.COLOR_TEMP)

        # Home Assistant rejects BRIGHTNESS or ONOFF alongside a real colour
        # mode, which a mixed group can otherwise produce.
        if supported_modes - {ColorMode.BRIGHTNESS, ColorMode.ONOFF}:
            supported_modes -= {ColorMode.BRIGHTNESS, ColorMode.ONOFF}
        elif ColorMode.BRIGHTNESS in supported_modes:
            supported_modes.discard(ColorMode.ONOFF)

        if len(supported_modes) == 0:
            # Fall back to what the units can still do. UNKNOWN is not valid in
            # supported_color_modes and made Home Assistant drop the entity, so
            # the group silently never appeared at all.
            group_modes = {uc.type for u in group.units for uc in u.unitType.controls}
            if UnitControlType.DIMMER in group_modes:
                supported_modes.add(ColorMode.BRIGHTNESS)
            else:
                supported_modes.add(ColorMode.ONOFF)
        self._attr_supported_color_modes = supported_modes

        desc = TypedEntityDescription(
            key=str(group.groudId), name=group.name, entity_type="light"
        )

        # The pending check for members that missed the last group command.
        self._verify_task: asyncio.Task[None] | None = None

        super().__init__(api, desc, group)

    @property
    def is_on(self) -> bool:
        """Return True if any unit in the group is on."""
        return any(u.is_on for u in self._unit_map.values())

    @property
    def brightness(self) -> int | None:
        """Return the brightness of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.DIMMER)
                and unit.state is not None
            ):
                return unit.state.dimmer
        return None

    @property
    def rgb_color(self) -> tuple[int, int, int] | None:
        """Return the rgb color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.state is not None
            ):
                return unit.state.rgb
        return None

    @property
    def rgbw_color(self) -> tuple[int, int, int, int] | None:
        """Return the rgw color of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.RGB)
                and unit.unitType.get_control(UnitControlType.WHITE)
                and unit.state is not None
            ):
                return (*unit.state.rgb, unit.state.white)  # type: ignore[misc]
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """Return the color temperature in Kelvin of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if (
                unit.unitType.get_control(UnitControlType.TEMPERATURE)
                and unit.state is not None
            ):
                return unit.state.temperature
        return None

    @property
    def xy_color(self) -> tuple[float, float] | None:
        """Return the XY color value of the first fitting unit of the group."""
        for unit in self._unit_map.values():
            if unit.unitType.get_control(UnitControlType.XY) and unit.state is not None:
                return unit.state.xy
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on all units in the group."""
        issued_at = self._begin_command()
        target_level: int | None = kwargs.get(ATTR_BRIGHTNESS)

        async def _apply() -> None:
            nonlocal target_level
            casa = self._api.casa
            was_set = False
            if ATTR_BRIGHTNESS in kwargs:
                await casa.setLevel(self._obj, kwargs[ATTR_BRIGHTNESS])
                was_set = True
            if ATTR_RGB_COLOR in kwargs:
                await casa.setColor(self._obj, kwargs[ATTR_RGB_COLOR])
                was_set = True
            elif ATTR_RGBW_COLOR in kwargs:
                rgb, w = kwargs[ATTR_RGBW_COLOR][:3], kwargs[ATTR_RGBW_COLOR][3]
                await casa.setColor(self._obj, rgb)
                await casa.setWhite(self._obj, w)
                was_set = True
            if ATTR_COLOR_TEMP_KELVIN in kwargs:
                await casa.setTemperature(self._obj, kwargs[ATTR_COLOR_TEMP_KELVIN])
                was_set = True

            if not was_set:
                await casa.turnOn(self._obj)
            elif ATTR_BRIGHTNESS not in kwargs:
                # Sync brightness for group so that everything turns on.
                # This might be a bit confusing because the rest isn't synced.
                # A group that is off can report level 0, and setting that
                # would switch it straight back off, so fall back to turnOn.
                brightness = self.brightness
                if brightness:
                    await casa.setLevel(self._obj, brightness)
                    target_level = brightness
                else:
                    await casa.turnOn(self._obj)

        await self._api.execute(_apply)
        self._schedule_verify(GroupTarget(on=True, level=target_level), issued_at)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off all units in the group."""
        issued_at = self._begin_command()
        group = cast("Group", self._obj)
        onoff_only = [u for u in self._unit_map.values() if _is_onoff_only(u)]

        async def _apply() -> None:
            casa = self._api.casa
            # Switch-only members ignore SetLevel 0 (see _send_unit_off), so
            # they get a direct command. It goes first: one packet each, rather
            # than waiting behind every copy of the group command.
            for unit in onoff_only:
                await _send_unit_off(casa, unit)
            await casa.setLevel(group, 0)

        await self._api.execute(_apply)
        self._schedule_verify(GroupTarget(on=False), issued_at)

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any pending check before the group goes away."""
        self._cancel_verify()
        await super().async_will_remove_from_hass()

    def _begin_command(self) -> float:
        """Drop the previous command's pending check and record this one."""
        self._cancel_verify()
        return self._api.note_command(self._unit_map.values())

    def _cancel_verify(self) -> None:
        if self._verify_task is not None and not self._verify_task.done():
            self._verify_task.cancel()
        self._verify_task = None

    def _schedule_verify(self, target: GroupTarget, issued_at: float) -> None:
        group = cast("Group", self._obj)
        self._cancel_verify()
        self._verify_task = self._api.conf_entry.async_create_background_task(
            self.hass,
            self._verify(target, issued_at),
            f"Casambi group {group.groudId} delivery check",
        )

    async def _verify(self, target: GroupTarget, issued_at: float) -> None:
        """Send a direct command to members that did not follow the group command.

        The group command is flooded through the mesh unacknowledged, so a
        member can miss it. Members report their state afterwards; any light
        that is still not in the target state gets the same intent addressed to
        it alone, which the mesh does deliver reliably. Members a newer command
        has touched since are left alone.
        """
        group = cast("Group", self._obj)
        try:
            for attempt in range(GROUP_REPAIR_ROUNDS + 1):
                await asyncio.sleep(GROUP_VERIFY_DELAY)

                units = {
                    u.deviceId: u
                    for u in self._unit_map.values()
                    if _is_light(u) and not self._api.commanded_since(u, issued_at)
                }
                repairs = plan_repairs(
                    [_member_state(u) for u in units.values()], target
                )
                if not repairs:
                    return

                names = ", ".join(units[r.device_id].name for r in repairs)
                if attempt == GROUP_REPAIR_ROUNDS:
                    _LOGGER.warning(
                        "Group %s: %s still did not follow the group command "
                        "after %i direct retries.",
                        group.name,
                        names,
                        GROUP_REPAIR_ROUNDS,
                    )
                    return

                _LOGGER.info(
                    "Group %s: %s did not follow the group command; "
                    "sending a direct command (round %i of %i).",
                    group.name,
                    names,
                    attempt + 1,
                    GROUP_REPAIR_ROUNDS,
                )

                async def _send(
                    repairs: list[Repair] = repairs,
                    units: dict[int, Unit] = units,
                ) -> None:
                    for r in repairs:
                        await self._send_repair(units[r.device_id], r)

                await self._api.execute(_send)
        except asyncio.CancelledError:
            raise
        except Exception:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Checking group %s after a command failed.", group.name, exc_info=True
            )

    async def _send_repair(self, unit: Unit, repair: Repair) -> None:
        casa = self._api.casa
        if repair.action is RepairAction.OFF:
            await _send_unit_off(casa, unit)
        elif repair.action is RepairAction.LEVEL:
            assert repair.level is not None
            await casa.setLevel(unit, repair.level)
        else:
            await casa.turnOn(unit)
