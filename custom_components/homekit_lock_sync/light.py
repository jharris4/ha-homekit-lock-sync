"""The shared answer dimmers Apple writes to."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .hub import AnswerChannel, HomeKitSyncConfigEntry, Hub

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    hub = entry.runtime_data
    async_add_entities(AnswerLight(hub, channel) for channel in hub.channels.values())


class AnswerLight(LightEntity):
    """Brightness only. A brightness written from outside is an answer; turning off and
    brightness 0 from outside are ignored, because only the integration resets it."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(self, hub: Hub, channel: AnswerChannel) -> None:
        self._hub = hub
        self._channel = channel
        self._attr_name = channel.name
        self._attr_unique_id = channel.unique_id
        self.entity_id = f"light.{channel.object_id}"

    async def async_added_to_hass(self) -> None:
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
