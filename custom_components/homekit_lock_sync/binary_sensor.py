"""The link (on while the Apple side answers requests), each lock's reachability over
Thread (on while the lock answers pings) and whether each lock's reports arrive late (on
while its changes reach Home Assistant only through state requests)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    DOMAIN as BINARY_SENSOR_DOMAIN,
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .entity import lock_device
from .hub import HomeKitSyncConfigEntry, Hub
from .synced_lock import SyncedLock


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeKitSyncConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    hub = entry.runtime_data
    async_add_entities([LinkSensor(hub)])
    registry = er.async_get(hass)
    for lock in hub.locks.values():
        async_add_entities([ReportsLateSensor(lock)], config_subentry_id=lock.subentry_id)
        if lock.reach is not None:
            async_add_entities([ReachableSensor(lock)], config_subentry_id=lock.subentry_id)
        elif entity_id := registry.async_get_entity_id(
            BINARY_SENSOR_DOMAIN, DOMAIN, ReachableSensor.unique_id_for(lock)
        ):
            # The lock's check was turned off (no device id, or the interval set to 0):
            # leave no unavailable sensor behind.
            registry.async_remove(entity_id)


class LinkSensor(BinarySensorEntity):
    """Unknown until the first answer or until every lock has missed twice."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, hub: Hub) -> None:
        self._hub = hub
        self._attr_name = "HomeKit Lock Sync link"
        self._attr_unique_id = f"{hub.entry.entry_id}-link"
        self.entity_id = f"binary_sensor.{DOMAIN}_link"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._hub.async_add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool | None:
        return self._hub.link


class ReachableSensor(BinarySensorEntity):
    """Whether the lock answers pings over Thread.

    Unknown until the lock has answered a ping once, ever, and after a restart until
    the first check; on after a reply, and still on after one failed check; off after
    FAILS_UNREACHABLE in a row, which is kept across restarts. Unavailable while a check
    says nothing about the lock (no address, no ping sent, the route blamed).
    """

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, lock: SyncedLock) -> None:
        assert lock.reach is not None
        self._lock = lock
        self._reach = lock.reach
        self._attr_name = f"{lock.name} Lock reachable"
        self._attr_unique_id = self.unique_id_for(lock)
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"binary_sensor.{lock.key}_lock_reachable"

    @staticmethod
    def unique_id_for(lock: SyncedLock) -> str:
        return f"{lock.subentry_id}-reachable"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._lock.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return self._lock.hub.pinger.sensor_available(self._reach)

    @property
    def is_on(self) -> bool | None:
        return self._reach.reachable

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        reach = self._reach
        return {
            "device_id": reach.device_id,
            "address": reach.address,
            "instance": reach.instance,
            "ever_replied": reach.replied,
            "last_reply": reach.last_reply.isoformat() if reach.last_reply else None,
            "failed_checks": reach.failed_checks,
        }


class ReportsLateSensor(BinarySensorEntity):
    """On while the lock's last MISSED_REPORTS_WARN changes or more reached Home Assistant
    only as corrections by a state answer, with no report from Apple between them: the
    same moments its repair is raised and deleted. Kept across restarts."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, lock: SyncedLock) -> None:
        self._lock = lock
        self._attr_name = f"{lock.name} Lock reports late"
        self._attr_unique_id = f"{lock.subentry_id}-reports_late"
        self._attr_device_info = lock_device(lock)
        self.entity_id = f"binary_sensor.{lock.key}_lock_reports_late"

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self._lock.async_add_listener(self.async_write_ha_state))

    @property
    def is_on(self) -> bool:
        return self._lock.reports_late

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        lock = self._lock
        return {
            "missed_reports": lock.missed_reports,
            "last_report": lock.last_report_at.isoformat() if lock.last_report_at else None,
        }
