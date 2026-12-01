"""Device info shared by the platforms.

Entities here set their entity id and a plain friendly name themselves. The Apple-facing
ones need fixed `hkls_` ids for HomeKit Bridge's include glob, and their friendly name is
the accessory name Apple Home shows.

The shared entities (answer dimmers, link, last sync) have no device: Home Assistant puts
a device's name in front of the name of any entity on it whose name does not already
start with it, and "HKLS state answer" should stay as it is.
"""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .synced_lock import SyncedLock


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

