"""Battery per lock and the time of the last answered request."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import dt as dt_util

from .const import BATTERY_BANDS, DOMAIN
from .entity import lock_device
from .hub import HomeKitSyncConfigEntry, Hub, band_range
from .synced_lock import SyncedLock


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    hub = entry.runtime_data
    async_add_entities([LastSyncSensor(hub)])
    for lock in hub.locks.values():
        async_add_entities([BatterySensor(lock)], config_subentry_id=lock.subentry_id)


@dataclass
class BatteryData(ExtraStoredData):
    """Kept across restarts even while the sensor is unavailable."""

    band: int | None
    answered_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"band": self.band, "answered_at": self.answered_at}


class BatterySensor(SensorEntity, RestoreEntity):
    """Battery in ten-point bands, showing the top of the band."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, lock: SyncedLock) -> None:
        self._lock = lock
        self._attr_name = f"{lock.name} Lock battery"
        self._attr_unique_id = f"{lock.subentry_id}-battery"
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"sensor.{lock.key}_lock_battery"

    async def async_added_to_hass(self) -> None:
        if (extra := await self.async_get_last_extra_data()) and self._lock.battery is None:
            data = extra.as_dict()
            if data.get("band") in BATTERY_BANDS:
                self._lock.battery = data["band"]
            if data.get("answered_at"):
                self._lock.battery_at = dt_util.parse_datetime(data["answered_at"])
        self.async_on_remove(self._lock.async_add_listener(self.async_write_ha_state))

    @property
    def extra_restore_state_data(self) -> BatteryData:
        at = self._lock.battery_at
        return BatteryData(self._lock.battery, at.isoformat() if at else None)

    @property
    def available(self) -> bool:
        return self._lock.battery_available

    @property
    def native_value(self) -> int | None:
        return self._lock.battery

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        band, at = self._lock.battery, self._lock.battery_at
        return {
            "range": band_range(band) if band is not None else None,
            "answered_at": at.isoformat() if at else None,
        }


class LastSyncSensor(SensorEntity, RestoreEntity):
    """When a request was last answered (the heartbeat)."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, hub: Hub) -> None:
        self._hub = hub
        self._attr_name = "HomeKit Lock Sync last sync"
        self._attr_unique_id = f"{hub.entry.entry_id}-last_sync"
        self.entity_id = f"sensor.{DOMAIN}_last_sync"

    async def async_added_to_hass(self) -> None:
        if (last := await self.async_get_last_state()) and self._hub.last_sync is None:
            self._hub.last_sync = dt_util.parse_datetime(last.state)
        self.async_on_remove(self._hub.async_add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> datetime | None:
        return self._hub.last_sync
