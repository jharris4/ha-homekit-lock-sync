"""The shared answer dimmers Apple writes to."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import is_new_entity, unexpose_new_entity
from .hub import AnswerChannel, HomeKitSyncConfigEntry, Hub

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    hub = entry.runtime_data
    async_add_entities(
        AnswerLight(hub, channel, is_new_entity(hass, Platform.LIGHT, channel.unique_id))
        for channel in hub.channels.values()
    )


class AnswerLight(LightEntity):
    """Brightness only. A brightness written from outside is an answer; turning off and
    brightness 0 from outside are ignored, because only the integration resets it."""

    _attr_should_poll = False
    _attr_entity_registry_visible_default = False
    _attr_has_entity_name = False
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}  # noqa: RUF012
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(self, hub: Hub, channel: AnswerChannel, new: bool) -> None:
        self._hub = hub
        self._channel = channel
        self._new = new
        self._attr_name = channel.name
        self._attr_unique_id = channel.unique_id
        self.entity_id = f"light.{channel.object_id}"

    async def async_added_to_hass(self) -> None:
        if self._new:
            unexpose_new_entity(self.hass, self.entity_id)
            self._new = False
        self._channel.entity = self

    async def async_will_remove_from_hass(self) -> None:
        self._channel.entity = None

    @property
    def is_on(self) -> bool:
        return self._channel.is_on

    @property
    def brightness(self) -> int | None:
        return self._channel.brightness

    async def async_turn_on(self, **kwargs: Any) -> None:
        if brightness := kwargs.get(ATTR_BRIGHTNESS):
            self._hub.async_answer(self._channel.kind, brightness)
        else:
            _LOGGER.debug("%s: ignoring turn on without a brightness", self.entity_id)

    async def async_turn_off(self, **kwargs: Any) -> None:
        _LOGGER.debug("%s: ignoring turn off", self.entity_id)
