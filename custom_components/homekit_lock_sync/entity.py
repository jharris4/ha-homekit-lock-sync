"""Device info and voice exposure shared by the platforms.

Entities here set their entity id and a plain friendly name themselves. The Apple-facing
ones need fixed `hkls_` ids for HomeKit Bridge's include glob, and their friendly name is
the accessory name Apple Home shows. They are created hidden, which keeps them off
dashboards and out of area, device and label targets; HomeKit Bridge still shares a
hidden entity that its filter includes by id or by glob.

The shared entities (answer dimmers, link, last sync) have no device: Home Assistant puts
a device's name in front of the name of any entity on it whose name does not already
start with it, and "HKLS state answer" should stay as it is.
"""

from __future__ import annotations

from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
from homeassistant.components.homeassistant.exposed_entities import (
    KNOWN_ASSISTANTS,
    async_expose_entity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .synced_lock import SyncedLock


def is_new_entity(hass: HomeAssistant, platform: str, unique_id: str) -> bool:
    """Whether the entity registry has no entry for this entity yet. Checked before the
    entity is added, as Home Assistant's switch_as_x does."""
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id) is None


def remove_left_over(
    hass: HomeAssistant, entry_id: str, domain: str, subentry_id: str, keep: set[str]
) -> None:
    """Remove the registry entries of a lock's entities in this domain whose unique id
    is not in keep: those an adopted helper replaced. Otherwise they stay behind,
    unavailable, as no longer provided. Made again later, they are new entities."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry_id):
        if (
            entity.domain == domain
            and entity.config_subentry_id == subentry_id
            and entity.unique_id not in keep
        ):
            registry.async_remove(entity.entity_id)


def unexpose_new_entity(hass: HomeAssistant, entity_id: str) -> None:
    """Expose a new Apple-facing entity to no voice assistant.

    Switches and lights are exposed by default when an assistant has "Expose new
    entities" on, and a voice command could then write them: a status switch turned on
    shows an unlocked door as locked. Called once, when the entity is first added, so a later choice to expose it
    stays. The core integration `homeassistant` always sets up the exposure store; only
    a bare test core lacks it.
    """
    if DATA_EXPOSED_ENTITIES not in hass.data:
        return
    for assistant in KNOWN_ASSISTANTS:
        async_expose_entity(hass, assistant, entity_id, False)


def lock_device(lock: SyncedLock) -> DeviceInfo:
    """One device per lock.

    Named without "Lock": Home Assistant shows an entity whose name starts with the
    device name as the device name plus the rest, capitalising the rest's first word if
    it is lowercase. With the device called "Front Door", "Front Door Lock status" stays
    as it is; with "Front Door Lock" it would become "Front Door Lock Status".
    """
    return DeviceInfo(
        identifiers={(DOMAIN, lock.subentry_id)},
        name=lock.name,
        manufacturer="HomeKit Lock Sync",
        model="Lock paired to Apple Home",
    )

