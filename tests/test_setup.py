"""Setup, entity ids and names, the Apple rule list, reload, unload and removal."""

from __future__ import annotations

from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
from homeassistant.components.homeassistant.exposed_entities import (
    KNOWN_ASSISTANTS,
    async_expose_entity,
    async_should_expose,
)
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.homekit_lock_sync.const import DOMAIN

from .conftest import lock_subentry, setup_entry

OWN_SWITCHES = (
    "status",
    "jammed",
    "unknown",
    "lock",
    "unlock",
    "state_request",
    "battery_request",
)


async def test_entities_for_two_locks(hass: HomeAssistant) -> None:
    """Every entity gets its expected entity id and friendly name."""
    entry = await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))
    assert entry.state is ConfigEntryState.LOADED

    for key, name in (("front_door", "Front Door"), ("side_gate", "Side Gate")):
        assert hass.states.get(f"lock.{key}_lock").name == f"{name} Lock"
        assert hass.states.get(f"sensor.{key}_lock_battery").name == f"{name} Lock battery"
        for suffix in OWN_SWITCHES:
            assert hass.states.get(f"switch.hkls_{key}_{suffix}") is not None
        assert hass.states.get(f"switch.hkls_{key}_status").name == f"{name} Lock status"
        assert hass.states.get(f"switch.hkls_{key}_jammed").name == f"{name} Lock jammed"
        assert hass.states.get(f"switch.hkls_{key}_unknown").name == f"{name} Lock unknown"
        assert hass.states.get(f"switch.hkls_{key}_lock").name == f"{name} Lock action lock"
        assert hass.states.get(f"switch.hkls_{key}_unlock").name == f"{name} Lock action unlock"
        assert (
            hass.states.get(f"switch.hkls_{key}_state_request").name
            == f"{name} Lock state request"
        )
        assert (
            hass.states.get(f"switch.hkls_{key}_battery_request").name
            == f"{name} Lock battery request"
        )
        assert (
            hass.states.get(f"light.hkls_{key}_command_key").name == f"{name} Lock command key"
        )

    assert hass.states.get("light.hkls_state_answer").name == "HKLS state answer"
    assert hass.states.get("light.hkls_battery_answer").name == "HKLS battery answer"
    assert hass.states.get("binary_sensor.homekit_lock_sync_link").state == STATE_UNKNOWN
    assert hass.states.get("sensor.homekit_lock_sync_last_sync").state == STATE_UNKNOWN

    # A fresh lock has no status yet; the request and command switches start off.
    assert hass.states.get("lock.front_door_lock").state == STATE_UNKNOWN
    assert hass.states.get("switch.hkls_front_door_lock").state == "off"
    assert hass.states.get("switch.hkls_front_door_state_request").state == "off"
    assert hass.states.get("light.hkls_state_answer").state == "off"
    assert hass.states.get("light.hkls_front_door_command_key").state == "off"


async def test_apple_facing_entities_are_created_hidden(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Hidden by the integration, with no entity category and not disabled, also those
    of a lock added later. The other entities are not hidden."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(**lock_subentry("Side Gate")))
    await hass.async_block_till_done()

    for entity_id in [*_apple_facing("front_door"), *_apple_facing("side_gate")]:
        entity = entity_registry.async_get(entity_id)
        assert entity is not None, entity_id
        assert entity.hidden_by is er.RegistryEntryHider.INTEGRATION, entity_id
        assert entity.entity_category is None
        assert entity.disabled_by is None
    for entity_id in (
        "lock.front_door_lock",
        "sensor.front_door_lock_battery",
        "binary_sensor.homekit_lock_sync_link",
        "sensor.homekit_lock_sync_last_sync",
    ):
        assert entity_registry.async_get(entity_id).hidden_by is None, entity_id


async def test_update_hides_the_entities_of_an_existing_install(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """An entry from before 1.2 has its Apple-facing entities visible. The update hides
    them once: one the user hid stays theirs, and one made visible afterwards stays
    visible over a reload."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    # Make it the install from before: everything visible, the entry at 1.1.
    assert await hass.config_entries.async_unload(entry.entry_id)
    for entity_id in _apple_facing("front_door"):
        entity_registry.async_update_entity(entity_id, hidden_by=None)
    by_user = "switch.hkls_front_door_jammed"
    entity_registry.async_update_entity(by_user, hidden_by=er.RegistryEntryHider.USER)
    hass.config_entries.async_update_entry(entry, minor_version=1)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.minor_version == 2
    for entity_id in _apple_facing("front_door"):
        assert hass.states.get(entity_id) is not None, entity_id
        expected = (
            er.RegistryEntryHider.USER
            if entity_id == by_user
            else er.RegistryEntryHider.INTEGRATION
        )
        assert entity_registry.async_get(entity_id).hidden_by is expected, entity_id
    assert entity_registry.async_get("lock.front_door_lock").hidden_by is None
    assert entity_registry.async_get("sensor.front_door_lock_battery").hidden_by is None

    entity_registry.async_update_entity("switch.hkls_front_door_unlock", hidden_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get("switch.hkls_front_door_unlock").hidden_by is None
    assert (
        entity_registry.async_get("switch.hkls_front_door_lock").hidden_by
        is er.RegistryEntryHider.INTEGRATION
    )


async def test_devices(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """One device per lock, on its subentry. The shared entities have none, so Home
    Assistant does not put a device name in front of their names."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    subentry_id = next(iter(entry.subentries))
    lock_device = device_registry.async_get_device_by_identifier(
        (DOMAIN, subentry_id), entry.entry_id
    )
    assert lock_device is not None
    assert lock_device.name == "Front Door"
    assert lock_device.config_entry_id == entry.entry_id
    assert lock_device.config_subentry_id == subentry_id
    lock_entity = entity_registry.async_get("lock.front_door_lock")
    assert lock_entity.device_id == lock_device.id
    assert lock_entity.config_subentry_id == subentry_id
    assert entity_registry.async_get("light.hkls_state_answer").device_id is None
    key_light = entity_registry.async_get("light.hkls_front_door_command_key")
    assert key_light.device_id == lock_device.id
    assert key_light.config_subentry_id == subentry_id
    assert hass.states.get("binary_sensor.homekit_lock_sync_link").name == "HomeKit Lock Sync link"


async def test_existing_entity_id_gets_a_suffix(hass: HomeAssistant) -> None:
    """During the trial the template lock still holds lock.<door>_lock, so the new lock
    gets lock.<door>_lock_2 until the swap-over renames it."""
    hass.states.async_set("lock.front_door_lock", "locked")
    await setup_entry(hass, lock_subentry("Front Door"))
    assert hass.states.get("lock.front_door_lock_2") is not None
    assert hass.states.get("switch.hkls_front_door_status") is not None


async def test_adopted_helpers_make_no_switches(hass: HomeAssistant) -> None:
    """With the three pickers filled in, only the request switches are made."""
    await async_setup_component(
        hass,
        "input_boolean",
        {
            "input_boolean": {
                "lock_front_door_status": {"name": "Front Door Lock status"},
                "lock_front_door_action_lock": {"name": "Front Door Lock action lock"},
                "lock_front_door_action_unlock": {"name": "Front Door Lock action unlock"},
            }
        },
    )
    await setup_entry(
        hass,
        lock_subentry(
            "Front Door",
            status_entity="input_boolean.lock_front_door_status",
            lock_entity="input_boolean.lock_front_door_action_lock",
            unlock_entity="input_boolean.lock_front_door_action_unlock",
        ),
    )
    for suffix in ("status", "jammed", "unknown", "lock", "unlock"):
        assert hass.states.get(f"switch.hkls_front_door_{suffix}") is None
    for suffix in ("state_request", "battery_request"):
        assert hass.states.get(f"switch.hkls_front_door_{suffix}") is not None
    # No command switch of its own, so no rule from the Mac script and no key.
    assert hass.states.get("light.hkls_front_door_command_key") is None
    assert hass.states.get("lock.front_door_lock").state == "unlocked"


async def test_adopting_helpers_removes_the_own_entities(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """The switches and the key a helper replaces leave the registry instead of
    staying behind as no longer provided. Dropping the helpers makes them again: Home
    Assistant gives back their registry settings (the rename, hidden), and they are set
    not exposed again, as new ones are."""
    await _expose_new_on_everywhere(hass)
    await async_setup_component(
        hass,
        "input_boolean",
        {
            "input_boolean": {
                "door_status": {"name": "Front Door Lock status"},
                "door_lock": {"name": "Front Door Lock action lock"},
                "door_unlock": {"name": "Front Door Lock action unlock"},
            }
        },
    )
    entry = await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))
    subentry_id = next(i for i, s in entry.subentries.items() if s.title == "Front Door")
    entity_registry.async_update_entity("switch.hkls_front_door_status", name="Renamed")
    async_expose_entity(hass, "conversation", "switch.hkls_front_door_status", True)

    async def change(**adopted: str) -> None:
        hass.config_entries.async_update_subentry(
            entry,
            entry.subentries[subentry_id],
            data={**lock_subentry("Front Door", **adopted)["data"]},
        )
        await hass.async_block_till_done()

    def gone(*entity_ids: str) -> None:
        for entity_id in entity_ids:
            assert hass.states.get(entity_id) is None, entity_id
            assert entity_registry.async_get(entity_id) is None, entity_id

    status = ("status", "jammed", "unknown")
    commands = ("lock", "unlock")
    key = "light.hkls_front_door_command_key"

    # The status adopted: its three switches go, the commands and the key stay.
    await change(status_entity="input_boolean.door_status")
    gone(*(f"switch.hkls_front_door_{suffix}" for suffix in status))
    for suffix in commands:
        assert hass.states.get(f"switch.hkls_front_door_{suffix}").state != "unavailable"
    assert hass.states.get(key).state != "unavailable"

    # Both commands adopted too: their switches and the key go.
    await change(
        status_entity="input_boolean.door_status",
        lock_entity="input_boolean.door_lock",
        unlock_entity="input_boolean.door_unlock",
    )
    gone(*(f"switch.hkls_front_door_{suffix}" for suffix in commands), key)
    for suffix in ("state_request", "battery_request"):
        assert hass.states.get(f"switch.hkls_front_door_{suffix}").state != "unavailable"
    # The other lock keeps everything.
    for entity_id in _apple_facing("side_gate"):
        assert hass.states.get(entity_id).state != "unavailable", entity_id

    # Dropped again: made again, with the registry settings they had.
    await change()
    for suffix in (*status, *commands):
        entity_id = f"switch.hkls_front_door_{suffix}"
        entity = entity_registry.async_get(entity_id)
        assert hass.states.get(entity_id).state != "unavailable", entity_id
        assert entity.hidden_by is er.RegistryEntryHider.INTEGRATION, entity_id
        assert entity.name == ("Renamed" if suffix == "status" else None), entity_id
        assert not async_should_expose(hass, "conversation", entity_id), entity_id
    assert entity_registry.async_get(key).hidden_by is er.RegistryEntryHider.INTEGRATION


async def test_apple_rules_action(hass: HomeAssistant) -> None:
    """The action returns the shared scenes and 12 rules per lock, using the names Apple
    Home shows, plus the per-lock pieces for whatever was not adopted. A lock with its
    own status gets four state rules, one per lock state, and scenes that write the
    status, jammed and unknown switches together."""
    await async_setup_component(
        hass,
        "input_boolean",
        {
            "input_boolean": {
                "front_status": {"name": "Front Door Lock status"},
                "front_lock": {"name": "Front Door Lock action lock"},
                "front_unlock": {"name": "Front Door Lock action unlock"},
            }
        },
    )
    await setup_entry(
        hass,
        lock_subentry(
            "Front Door",
            apple_name="Front Door",
            status_entity="input_boolean.front_status",
            lock_entity="input_boolean.front_lock",
            unlock_entity="input_boolean.front_unlock",
        ),
        lock_subentry("Side Gate", apple_name="Garden Gate"),
    )
    result = await hass.services.async_call(
        DOMAIN, "apple_rules", {}, blocking=True, return_response=True
    )
    assert result["prefix"] == "zz HKLS"
    scenes = {scene["name"]: scene for scene in result["scenes"]}
    rules = {rule["name"]: rule for rule in result["rules"]}

    shared = {"zz HKLS locked", "zz HKLS unlocked", "zz HKLS jammed", "zz HKLS unknown"} | {
        f"zz HKLS battery {band}" for band in range(10, 101, 10)
    }
    assert shared <= set(scenes)
    for name, value in (("jammed", "25"), ("unknown", "75"), ("unlocked", "50")):
        assert scenes[f"zz HKLS {name}"]["actions"] == [
            {
                "accessory": {
                    "name": "HKLS state answer",
                    "category": "lightbulb",
                    "serial_number": "light.hkls_state_answer",
                },
                "characteristic": "brightness",
                "value": value,
            }
        ]
    assert scenes["zz HKLS locked"]["actions"] == [
        {
            "accessory": {
                "name": "HKLS state answer",
                "category": "lightbulb",
                "serial_number": "light.hkls_state_answer",
            },
            "characteristic": "brightness",
            "value": "100",
        }
    ]
    assert scenes["zz HKLS battery 70"]["actions"][0]["accessory"]["name"] == "HKLS battery answer"

    # Adopted lock: only the 12 request rules.
    front = [name for name in rules if name.startswith("zz HKLS Front Door ")]
    assert len(front) == 12
    assert rules["zz HKLS Front Door locked"] == {
        "name": "zz HKLS Front Door locked",
        "trigger": {
            "accessory": {
                "name": "Front Door Lock state request",
                "category": "switch",
                "serial_number": "switch.hkls_front_door_state_request",
            },
            "characteristic": "power",
            "value": "true",
        },
        "conditions": [
            {
                "accessory": {"name": "Front Door", "category": "lock"},
                "characteristic": "lock_current_state",
                "operator": "==",
                "value": "locked",
            }
        ],
        "scene": "zz HKLS locked",
    }
    assert rules["zz HKLS Front Door unlocked"]["conditions"][0]["operator"] == "!="
    assert rules["zz HKLS Front Door battery 60"]["conditions"] == [
        {
            "accessory": {"name": "Front Door", "category": "lock"},
            "characteristic": "battery_level",
            "operator": ">",
            "value": "50",
        },
        {
            "accessory": {"name": "Front Door", "category": "lock"},
            "characteristic": "battery_level",
            "operator": "<=",
            "value": "60",
        },
    ]
    assert [c["operator"] for c in rules["zz HKLS Front Door battery 100"]["conditions"]] == [">"]
    assert [c["operator"] for c in rules["zz HKLS Front Door battery 10"]["conditions"]] == ["<="]

    # Own switches: the lock goes by its Apple name; four state rules, each with an ==
    # condition so exactly one answers; plus report and command rules.
    gate = [name for name in rules if name.startswith("zz HKLS Garden Gate ")]
    assert len(gate) == 4 + 10 + 4 + 2
    for state in ("locked", "unlocked", "jammed", "unknown"):
        rule = rules[f"zz HKLS Garden Gate {state}"]
        assert rule["conditions"] == [
            {
                "accessory": {"name": "Garden Gate", "category": "lock"},
                "characteristic": "lock_current_state",
                "operator": "==",
                "value": state,
            }
        ]
        assert rule["scene"] == f"zz HKLS {state}"
        assert rule["trigger"]["accessory"]["serial_number"] == "switch.hkls_side_gate_state_request"
    status = {
        "name": "Side Gate Lock status",
        "category": "switch",
        "serial_number": "switch.hkls_side_gate_status",
    }
    jammed = {
        "name": "Side Gate Lock jammed",
        "category": "switch",
        "serial_number": "switch.hkls_side_gate_jammed",
    }
    unknown = {
        "name": "Side Gate Lock unknown",
        "category": "switch",
        "serial_number": "switch.hkls_side_gate_unknown",
    }
    for state, values in (
        ("on", ("true", "false", "false")),
        ("off", ("false", "false", "false")),
        ("jammed", ("false", "true", "false")),
        ("unknown", ("false", "false", "true")),
    ):
        assert scenes[f"zz HKLS Garden Gate status {state}"]["actions"] == [
            {"accessory": accessory, "characteristic": "power", "value": value}
            for accessory, value in zip((status, jammed, unknown), values)
        ]
    for state, scene in (
        ("locked", "on"),
        ("unlocked", "off"),
        ("jammed", "jammed"),
        ("unknown", "unknown"),
    ):
        rule = rules[f"zz HKLS Garden Gate reports {state}"]
        assert rule["trigger"]["value"] == state
        assert rule["scene"] == f"zz HKLS Garden Gate status {scene}"
    assert rules["zz HKLS Garden Gate lock command"]["trigger"]["accessory"] == {
        "name": "Side Gate Lock action lock",
        "category": "switch",
        "serial_number": "switch.hkls_side_gate_lock",
    }
    assert scenes["zz HKLS Garden Gate unlock"]["actions"][0]["value"] == "0"
    # Each command rule runs only while the lock's own key is on at the command's
    # brightness: 37 for lock, 73 for unlock.
    key = {
        "name": "Side Gate Lock command key",
        "category": "lightbulb",
        "serial_number": "light.hkls_side_gate_command_key",
    }
    for command, value in (("lock", "37"), ("unlock", "73")):
        assert rules[f"zz HKLS Garden Gate {command} command"]["conditions"] == [
            {"accessory": key, "characteristic": "power", "operator": "==", "value": "true"},
            {"accessory": key, "characteristic": "brightness", "operator": "==", "value": value},
        ]
    # The lock with adopted helpers has no command rule, and nothing names a key for it.
    assert not any(name.startswith("zz HKLS Front Door") and "command" in name for name in rules)
    assert "front_door_command_key" not in str(result)
    assert len(scenes) == 14 + 6
    # Every rule's scene is in the list, and every name has the prefix.
    assert all(rule["scene"] in scenes for rule in rules.values())
    assert all(name.startswith("zz HKLS ") for name in [*scenes, *rules])


async def test_apple_rules_only_adopted_locks(hass: HomeAssistant) -> None:
    """With every status adopted, nothing answers 25 or 75, so the shared jammed and
    unknown scenes are not wanted: 12 shared scenes, as before."""
    await async_setup_component(
        hass,
        "input_boolean",
        {"input_boolean": {"front_status": {"name": "Front Door Lock status"}}},
    )
    await setup_entry(
        hass, lock_subentry("Front Door", status_entity="input_boolean.front_status")
    )
    result = await hass.services.async_call(
        DOMAIN, "apple_rules", {}, blocking=True, return_response=True
    )
    scenes = {scene["name"] for scene in result["scenes"]}
    assert "zz HKLS jammed" not in scenes and "zz HKLS unknown" not in scenes
    # The two command scenes of the switches that were not adopted.
    assert len(scenes) == 12 + 2
    rules = {rule["name"]: rule for rule in result["rules"]}
    # Those two rules check the lock's key, which it has for its own command switches.
    assert hass.states.get("light.hkls_front_door_command_key") is not None
    for command in ("lock", "unlock"):
        conditions = rules[f"zz HKLS Front Door {command} command"]["conditions"]
        assert [c["characteristic"] for c in conditions] == ["power", "brightness"]
    assert "zz HKLS Front Door jammed" not in rules
    assert rules["zz HKLS Front Door unlocked"]["conditions"][0]["operator"] == "!="
    assert not any(" reports " in name for name in rules)


async def test_apple_rules_without_entry(hass: HomeAssistant) -> None:
    """The action says so when nothing is set up."""
    await async_setup_component(hass, DOMAIN, {})
    import pytest

    from homeassistant.exceptions import ServiceValidationError

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "apple_rules", {}, blocking=True, return_response=True
        )


async def test_unload_and_remove(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """Unloading leaves nothing running; removing deletes the registry entries."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert hass.states.get("lock.front_door_lock").state == "unavailable"

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get("lock.front_door_lock") is None
    assert entity_registry.async_get("switch.hkls_front_door_status") is None


async def test_adding_and_removing_a_lock_reloads(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """A new subentry brings its entities; removing it takes them away."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    data = lock_subentry("Side Gate")
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(**data))
    await hass.async_block_till_done()
    assert hass.states.get("lock.side_gate_lock") is not None

    subentry_id = next(
        sid for sid, sub in entry.subentries.items() if sub.unique_id == "side_gate"
    )
    hass.config_entries.async_remove_subentry(entry, subentry_id)
    await hass.async_block_till_done()
    assert entity_registry.async_get("lock.side_gate_lock") is None
    assert hass.states.get("lock.side_gate_lock") is None
    assert hass.states.get("lock.front_door_lock") is not None


async def _expose_new_on_everywhere(hass: HomeAssistant) -> None:
    """Set up the exposure store, as a real Home Assistant does at start, with "Expose new
    entities" on for every assistant."""
    assert await async_setup_component(hass, "homeassistant", {})
    for assistant in KNOWN_ASSISTANTS:
        hass.data[DATA_EXPOSED_ENTITIES].async_set_expose_new_entities(assistant, True)


def _apple_facing(key: str) -> list[str]:
    return [
        *(f"switch.hkls_{key}_{suffix}" for suffix in OWN_SWITCHES),
        f"light.hkls_{key}_command_key",
        "light.hkls_state_answer",
        "light.hkls_battery_answer",
    ]


async def test_new_apple_facing_entities_are_not_exposed(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> None:
    """With "Expose new entities" on, the Apple-facing entities are still exposed to no
    voice assistant, also those of a lock added later. The lock itself is left alone."""
    await _expose_new_on_everywhere(hass)
    # Control: another switch is exposed by default.
    hass.states.async_set("switch.other", "off")
    assert async_should_expose(hass, "conversation", "switch.other")

    entry = await setup_entry(hass, lock_subentry("Front Door"))
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(**lock_subentry("Side Gate")))
    await hass.async_block_till_done()

    for entity_id in [*_apple_facing("front_door"), *_apple_facing("side_gate")]:
        assert hass.states.get(entity_id) is not None, entity_id
        for assistant in KNOWN_ASSISTANTS:
            assert not async_should_expose(hass, assistant, entity_id), (entity_id, assistant)
    lock_options = entity_registry.async_get("lock.front_door_lock").options
    assert all(assistant not in lock_options for assistant in KNOWN_ASSISTANTS)


async def test_exposure_chosen_later_is_kept(hass: HomeAssistant) -> None:
    """Only a new entity is set not exposed: one exposed by hand stays exposed after a
    reload."""
    await _expose_new_on_everywhere(hass)
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    async_expose_entity(hass, "conversation", "switch.hkls_front_door_status", True)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert async_should_expose(hass, "conversation", "switch.hkls_front_door_status")
    assert not async_should_expose(hass, "conversation", "switch.hkls_front_door_unlock")
