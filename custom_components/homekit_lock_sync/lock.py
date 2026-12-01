"""The lock entity."""

from __future__ import annotations

from typing import Any

from homeassistant.components.lock import LockEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import Command
from .entity import lock_device
from .hub import HomeKitSyncConfigEntry
from .synced_lock import SyncedLock


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for lock in entry.runtime_data.locks.values():
        async_add_entities([HomeKitSyncLock(lock)], config_subentry_id=lock.subentry_id)


class HomeKitSyncLock(LockEntity):
    """A lock paired to Apple Home."""

    _attr_should_poll = False
    _attr_has_entity_name = False

    def __init__(self, lock: SyncedLock) -> None:
        self._lock = lock
        self._attr_name = f"{lock.name} Lock"
        self._attr_unique_id = f"{lock.subentry_id}-lock"
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"lock.{lock.key}_lock"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._lock.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self._lock.available

    @property
    def is_locked(self) -> bool | None:
        return self._lock.is_locked

    @property
    def is_jammed(self) -> bool:
        return self._lock.is_jammed

    @property
    def is_locking(self) -> bool:
        return self._lock.pending is Command.LOCK

    @property
    def is_unlocking(self) -> bool:
        return self._lock.pending is Command.UNLOCK

    async def async_lock(self, **kwargs: Any) -> None:
        await self._lock.async_command(Command.LOCK)

    async def async_unlock(self, **kwargs: Any) -> None:
        await self._lock.async_command(Command.UNLOCK)
