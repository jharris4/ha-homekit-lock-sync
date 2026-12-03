"""The locks in Apple Home, as last sent by the Mac script.

Home Assistant cannot ask HomeClaw for them: HomeClaw listens on the Mac's loopback only.
The Mac script lists them with homeclaw-cli and sends them with the
`homekit_lock_sync.set_apple_locks` action; "Add lock" offers them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

STORAGE_KEY = f"{DOMAIN}.apple_locks"
STORAGE_VERSION = 1
DATA_APPLE_LOCKS = f"{DOMAIN}_apple_locks"


@dataclass(frozen=True)
class AppleLock:
    """One lock accessory in Apple Home."""

    id: str
    name: str
    room: str | None = None
    # From Apple's HomeKit store on the Mac; absent when the script could not read it.
    model: str | None = None
    device_id: str | None = None

    @property
    def label(self) -> str:
        return f"{self.name} ({self.room})" if self.room else self.name


class AppleLocks:
    """The last list sent, kept in Home Assistant's storage."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._loaded = False
        self.locks: list[AppleLock] = []
        self.updated: datetime | None = None

    async def async_load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        data = await self._store.async_load()
        if data:
            # A list stored before model and device_id existed has neither.
            self.locks = [
                AppleLock(
                    lock["id"],
                    lock["name"],
                    lock.get("room"),
                    model=lock.get("model"),
                    device_id=lock.get("device_id"),
                )
                for lock in data.get("locks", [])
            ]
            self.updated = dt_util.parse_datetime(data["updated"]) if data.get("updated") else None

    async def async_set(self, locks: list[AppleLock]) -> None:
        self._loaded = True
        self.locks = sorted(locks, key=lambda lock: (lock.name.casefold(), lock.room or ""))
        self.updated = dt_util.utcnow()
        await self._store.async_save(
            {
                "updated": self.updated.isoformat(),
                "locks": [
                    {
                        "id": lock.id,
                        "name": lock.name,
                        "room": lock.room,
                        "model": lock.model,
                        "device_id": lock.device_id,
                    }
                    for lock in self.locks
                ],
            }
        )

    def by_name(self, name: str) -> AppleLock | None:
        """The lock with this Apple Home name, if exactly one has it."""
        found = [lock for lock in self.locks if lock.name == name]
        return found[0] if len(found) == 1 else None

    def by_id(self, lock_id: str | None) -> AppleLock | None:
        """The lock with this HomeClaw id, if the list has it."""
        return next((lock for lock in self.locks if lock.id == lock_id), None)

    async def async_remove(self) -> None:
        self.locks = []
        self.updated = None
        await self._store.async_remove()


async def async_get_apple_locks(hass: HomeAssistant) -> AppleLocks:
    """The shared list, loaded from storage on first use."""
    if (apple_locks := hass.data.get(DATA_APPLE_LOCKS)) is None:
        apple_locks = hass.data[DATA_APPLE_LOCKS] = AppleLocks(hass)
    await apple_locks.async_load()
    return apple_locks
