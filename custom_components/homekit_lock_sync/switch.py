"""Apple-facing switches: status, commands and requests."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import STATE_OFF, STATE_ON, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .entity import is_new_entity, lock_device, remove_left_over, unexpose_new_entity
from .hub import HomeKitSyncConfigEntry
from .points import OwnPoint
from .synced_lock import SyncedLock


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    for lock in entry.runtime_data.locks.values():
        async_add_entities(
            [
                PointSwitch(lock, point, is_new_entity(hass, Platform.SWITCH, point.unique_id))
                for point in lock.own_points
            ],
            config_subentry_id=lock.subentry_id,
        )
        remove_left_over(
            hass,
            entry.entry_id,
            Platform.SWITCH,
            lock.subentry_id,
            {point.unique_id for point in lock.own_points},
        )


class PointSwitch(SwitchEntity, RestoreEntity):
    """A switch Apple Home reads or writes. No entity category; created hidden."""

    _attr_should_poll = False
    _attr_entity_registry_visible_default = False
    _attr_has_entity_name = False

    def __init__(self, lock: SyncedLock, point: OwnPoint, new: bool) -> None:
        self._point = point
        self._new = new
        self._attr_name = point.name
        self._attr_unique_id = point.unique_id
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"switch.{point.object_id}"

    @property
    def is_on(self) -> bool | None:
        return self._point.is_on

    async def async_added_to_hass(self) -> None:
        if self._new:
            unexpose_new_entity(self.hass, self.entity_id)
            self._new = False
        self._point.entity = self
        if (
            self._point.restore
            and (last := await self.async_get_last_state())
            and last.state in (STATE_ON, STATE_OFF)
        ):
            self._point.restore_value(last.state == STATE_ON)

    async def async_will_remove_from_hass(self) -> None:
        self._point.entity = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        self._point.set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        self._point.set(False)
