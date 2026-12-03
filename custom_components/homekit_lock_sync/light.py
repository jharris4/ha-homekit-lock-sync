"""The shared answer dimmers Apple writes to, and each lock's command key."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .command_key import CommandKey
from .entity import is_new_entity, lock_device, remove_left_over, unexpose_new_entity
from .hub import AnswerChannel, HomeKitSyncConfigEntry, Hub
from .synced_lock import SyncedLock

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
    for lock in hub.locks.values():
        if (key := lock.command_key) is not None:
            async_add_entities(
                [KeyLight(lock, key, is_new_entity(hass, Platform.LIGHT, key.unique_id))],
                config_subentry_id=lock.subentry_id,
            )
        # A lock with both commands adopted has no key: leave none behind.
        remove_left_over(
            hass,
            entry.entry_id,
            Platform.LIGHT,
            lock.subentry_id,
            {key.unique_id} if key is not None else set(),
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


class KeyLight(LightEntity):
    """A lock's command key. Only the integration sets it: whatever is written from
    outside, the key is put back to what it should be at once."""

    _attr_should_poll = False
    _attr_entity_registry_visible_default = False
    _attr_has_entity_name = False
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}  # noqa: RUF012
    _attr_color_mode = ColorMode.BRIGHTNESS

    def __init__(self, lock: SyncedLock, key: CommandKey, new: bool) -> None:
        self._key = key
        self._new = new
        self._attr_name = key.name
        self._attr_unique_id = key.unique_id
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"light.{key.object_id}"

    async def async_added_to_hass(self) -> None:
        if self._new:
            unexpose_new_entity(self.hass, self.entity_id)
            self._new = False
        self._key.entity = self

    async def async_will_remove_from_hass(self) -> None:
        self._key.entity = None

    @property
    def is_on(self) -> bool:
        return self._key.is_on

    @property
    def brightness(self) -> int | None:
        return self._key.brightness

    async def async_turn_on(self, **kwargs: Any) -> None:
        _LOGGER.info("%s: written from outside; put back", self.entity_id)
        self._key.put_back()

    async def async_turn_off(self, **kwargs: Any) -> None:
        _LOGGER.info("%s: written from outside; put back", self.entity_id)
        self._key.put_back()
