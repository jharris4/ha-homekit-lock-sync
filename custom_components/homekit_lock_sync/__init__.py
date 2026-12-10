"""HomeKit Lock Sync: HomeKit locks that stay paired to Apple Home, reached through HomeKit Bridge."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.const import Platform
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .apple_locks import AppleLock, async_get_apple_locks
from .command_key import CommandKey
from .const import DOMAIN, RequestKind
from .hub import AnswerChannel, HomeKitSyncConfigEntry, Hub, async_remove_reports
from .points import Point
from .reachability import async_remove_stored
from .rules import Bridged, LockSpec, build_apple_rules

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.SENSOR,
    Platform.SWITCH,
]

SERVICE_APPLE_RULES = "apple_rules"
SERVICE_SET_APPLE_LOCKS = "set_apple_locks"

SET_APPLE_LOCKS_SCHEMA = vol.Schema(
    {
        vol.Required("locks"): [
            vol.Schema(
                {
                    vol.Required("id"): cv.string,
                    vol.Required("name"): cv.string,
                    vol.Optional("room"): vol.Any(None, cv.string),
                    # From Apple's own HomeKit store on the Mac, when the script could
                    # read it: the lock's model and its HomeKit device id, which its
                    # `_hap._udp` record carries too.
                    vol.Optional("model"): vol.Any(None, cv.string),
                    vol.Optional("device_id"): vol.Any(None, cv.string),
                },
                extra=vol.REMOVE_EXTRA,
            )
        ]
    }
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions: the Apple-side scene and rule list, and the Mac script's
    list of locks in Apple Home."""

    @callback
    def apple_rules(call: ServiceCall) -> ServiceResponse:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="not_loaded"
            )
        hub: Hub = entries[0].runtime_data
        return apple_rules_for(hub)

    hass.services.async_register(
        DOMAIN,
        SERVICE_APPLE_RULES,
        apple_rules,
        supports_response=SupportsResponse.ONLY,
    )

    async def set_apple_locks(call: ServiceCall) -> None:
        apple_locks = await async_get_apple_locks(hass)
        def text(lock: dict, key: str) -> str | None:
            return (lock.get(key) or "").strip() or None

        await apple_locks.async_set(
            [
                AppleLock(
                    lock["id"],
                    lock["name"].strip(),
                    text(lock, "room"),
                    model=text(lock, "model"),
                    device_id=text(lock, "device_id"),
                )
                for lock in call.data["locks"]
                if lock["name"].strip()
            ]
        )

    async_register_admin_service(
        hass, DOMAIN, SERVICE_SET_APPLE_LOCKS, set_apple_locks, schema=SET_APPLE_LOCKS_SCHEMA
    )
    return True


def apple_rules_for(hub: Hub) -> dict:
    """The scene and rule list for the hub's locks, named as Apple Home shows them."""

    def bridged(point: Point | AnswerChannel | CommandKey) -> Bridged:
        name = point.apple_name if isinstance(point, Point) else point.name
        return Bridged(name, point.homekit_serial)

    specs = [
        LockSpec(
            apple_name=lock.apple_name,
            homeclaw_id=lock.homeclaw_id,
            status=bridged(lock.status),
            status_adopted=lock.status.adopted,
            jammed=bridged(lock.jammed) if lock.jammed is not None else None,
            unknown=bridged(lock.unknown) if lock.unknown is not None else None,
            lock_command=bridged(lock.lock_command),
            lock_command_adopted=lock.lock_command.adopted,
            unlock_command=bridged(lock.unlock_command),
            unlock_command_adopted=lock.unlock_command.adopted,
            state_request=bridged(lock.state_request),
            battery_request=bridged(lock.battery_request),
            command_key=bridged(lock.command_key) if lock.command_key is not None else None,
        )
        for lock in hub.locks.values()
    ]
    return build_apple_rules(
        bridged(hub.channels[RequestKind.STATE]),
        bridged(hub.channels[RequestKind.BATTERY]),
        specs,
    )


async def async_migrate_entry(hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> bool:
    """1.2: hide the Apple-facing entities made before they were created hidden.

    Done once, so one made visible again later stays visible. One the user hid is left
    as theirs.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if entity.domain in (Platform.LIGHT, Platform.SWITCH) and entity.hidden_by is None:
                registry.async_update_entity(
                    entity.entity_id, hidden_by=er.RegistryEntryHider.INTEGRATION
                )
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> bool:
    """Create the hub, its entities and start polling."""
    hub = Hub(hass, entry)
    entry.runtime_data = hub
    hub.async_restore_early()
    await hub.pinger.async_prepare()
    await hub.async_load_reports()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    hub.async_start()
    entry.async_on_unload(hub.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> None:
    """Options or subentries changed: rebuild everything."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> bool:
    """Unload the entities; the hub stops through async_on_unload. The keys are cleared
    first, while their entities can still tell HomeKit Bridge."""
    for lock in entry.runtime_data.locks.values():
        lock.async_release_key()
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> None:
    """Forget the list of locks in Apple Home, what the reachability checks found and
    the locks' missed reports, with the entry."""
    await (await async_get_apple_locks(hass)).async_remove()
    await async_remove_stored(hass)
    await async_remove_reports(hass)
