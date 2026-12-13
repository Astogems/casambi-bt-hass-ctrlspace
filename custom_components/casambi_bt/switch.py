"""Configuration switches for Casambi units."""

from __future__ import annotations

import logging
from typing import Any, cast

from CasambiBt import Unit

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import CasambiApi
from .const import DOMAIN, SIGNAL_CURTAIN_REVERSED
from .cover import _profile_for
from .entities import CasambiUnitEntity, TypedEntityDescription

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create a "Reverse direction" switch for every curtain motor."""
    casa_api: CasambiApi = hass.data[DOMAIN][config_entry.entry_id]
    async_add_entities(
        CasambiCurtainReverse(casa_api, u)
        for u in casa_api.get_units()
        if _profile_for(u) is not None
    )


class CasambiCurtainReverse(CasambiUnitEntity, SwitchEntity, RestoreEntity):
    """Flips which end of a curtain's travel Home Assistant treats as open.

    This changes how positions are read and written (0 % closed, 100 % open).
    The motor's own open, close and stop commands are not affected.
    """

    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:swap-horizontal"

    def __init__(self, api: CasambiApi, unit: Unit) -> None:
        """Initialize the switch."""
        desc = TypedEntityDescription(
            key=unit.uuid, name="Reverse direction", entity_type="cover-reverse"
        )
        super().__init__(api, desc, unit)

    @property
    def _uuid(self) -> str:
        return cast("Unit", self._obj).uuid

    @property
    def is_on(self) -> bool:
        """Return True if the curtain's direction is reversed."""
        return self._api.curtain_reversed.get(self._uuid, False)

    def _set(self, reversed_: bool) -> None:
        self._api.curtain_reversed[self._uuid] = reversed_
        async_dispatcher_send(
            self.hass,
            SIGNAL_CURTAIN_REVERSED.format(self._api.conf_entry.entry_id, self._uuid),
        )

    async def async_added_to_hass(self) -> None:
        """Restore the last state."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self._set(last.state == STATE_ON)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Reverse the curtain's direction."""
        self._set(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Use the curtain's default direction."""
        self._set(False)
        self.async_write_ha_state()
