"""The config flow, options and lock subentries, and picking a lock from the list the
Mac script sends."""

from __future__ import annotations

from typing import Any

import pytest
import voluptuous as vol

from homeassistant.auth.models import User
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component

from custom_components.homekit_lock_sync.apple_locks import STORAGE_KEY
from custom_components.homekit_lock_sync.config_flow import suggested_name
from custom_components.homekit_lock_sync.const import DOMAIN

from .conftest import HapCache, lock_subentry, setup_entry

HELPERS = {
    "input_boolean": {
        "door_status": {"name": "Front Door Lock status"},
        "door_lock": {"name": "Front Door Lock action lock"},
        "door_unlock": {"name": "Front Door Lock action unlock"},
    }
}


async def test_user_flow_and_single_instance(hass: HomeAssistant) -> None:
    """The entry is made with the default options; a second one is refused."""
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "HomeKit Lock Sync"
    assert result["options"] == {
        "state_interval": 15,
        "battery_interval": 6,
        "command_timeout": 20,
        "answer_timeout": 30,
        "reachability_interval": 5,
        "ping_timeout": 5,
        "ping_count": 3,
    }
    await hass.async_block_till_done()

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_options_flow_reloads(hass: HomeAssistant) -> None:
    """Changed options take effect through a reload."""
    entry = await setup_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "state_interval": 5,
            "battery_interval": 12,
            "command_timeout": 30,
            "answer_timeout": 20,
            "reachability_interval": 10,
            "ping_timeout": 4,
            "ping_count": 2,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    hub = entry.runtime_data
    assert hub.state_interval.total_seconds() == 300
    assert hub.battery_interval.total_seconds() == 12 * 3600
    assert hub.command_timeout.total_seconds() == 30
    assert hub.answer_timeout.total_seconds() == 20
    assert hub.pinger.interval.total_seconds() == 600
    assert hub.pinger.ping_timeout.total_seconds() == 4
    assert hub.pinger.ping_count == 2


async def _start_lock_flow(hass: HomeAssistant, entry_id: str, step: str = "details") -> dict:
    result = await hass.config_entries.subentries.async_init(
        (entry_id, "lock"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    return result


APPLE_LOCKS = [
    {"id": "ID-GARAGE", "name": "Garage Door Lock", "room": "Garage"},
    {"id": "ID-FRONT", "name": "Front Door", "room": "Hall"},
    # Extra keys from HomeClaw are dropped; a lock may have no room.
    {"id": "ID-SIDE", "name": "Side Gate", "room": None, "category": "lock"},
]


async def _set_apple_locks(hass: HomeAssistant, locks: list[dict[str, Any]]) -> None:
    await hass.services.async_call(DOMAIN, "set_apple_locks", {"locks": locks}, blocking=True)


async def _no_check(hass: HomeAssistant, result: dict) -> dict:
    """Answer the reachability step with "No reachability check"."""
    assert result["step_id"] == "reachability"
    return await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"device_id": "none"}
    )


def _suggested(result: dict) -> dict[str, Any]:
    """The suggested values of a form, by field."""
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


def _options(result: dict) -> list[tuple[str, str]]:
    selector = result["data_schema"].schema["apple_lock"]
    return [(o["value"], o["label"]) for o in selector.config["options"]]


async def test_pick_a_lock_from_apple_home(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The locks sent by the Mac script are offered, sorted, without those already added;
    picking one fills in the form."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    await _set_apple_locks(hass, APPLE_LOCKS)
    stored = hass_storage[STORAGE_KEY]["data"]
    assert [lock["id"] for lock in stored["locks"]] == ["ID-FRONT", "ID-GARAGE", "ID-SIDE"]
    assert stored["locks"][2] == {
        "id": "ID-SIDE",
        "name": "Side Gate",
        "room": None,
        "model": None,
        "device_id": None,
    }

    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    # Front Door is already added under that Apple name.
    assert _options(result) == [
        ("ID-GARAGE", "Garage Door Lock (Garage)"),
        ("ID-SIDE", "Side Gate"),
        ("manual", "Enter manually"),
    ]
    assert result["description_placeholders"]["updated"] != "?"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_lock": "ID-GARAGE"}
    )
    assert result["step_id"] == "details"
    assert _suggested(result) == {"name": "Garage Door", "apple_name": "Garage Door Lock"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Garage Door", "apple_name": "Garage Door Lock"}
    )
    result = await _no_check(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("lock.garage_door_lock") is not None

    # Next time only Side Gate is left.
    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    assert [value for value, _ in _options(result)] == ["ID-SIDE", "manual"]


async def test_pick_enter_manually(hass: HomeAssistant) -> None:
    """"Enter manually" opens the form empty."""
    entry = await setup_entry(hass)
    await _set_apple_locks(hass, APPLE_LOCKS)
    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_lock": "manual"}
    )
    assert result["step_id"] == "details"
    assert _suggested(result) == {}


async def test_no_list_or_all_added_goes_to_the_form(hass: HomeAssistant) -> None:
    """With no list sent, or every listed lock added, the form opens directly."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    await _start_lock_flow(hass, entry.entry_id)
    await _set_apple_locks(hass, [APPLE_LOCKS[1]])
    await _start_lock_flow(hass, entry.entry_id)
    await _set_apple_locks(hass, [])
    await _start_lock_flow(hass, entry.entry_id)


async def test_list_survives_a_restart_and_goes_with_the_entry(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The list is read from storage; removing the entry removes it."""
    hass_storage[STORAGE_KEY] = {
        "version": 1,
        "key": STORAGE_KEY,
        "data": {
            "updated": "2026-11-29T15:00:00+00:00",
            "locks": [{"id": "ID-FRONT", "name": "Front Door", "room": "Hall"}],
        },
    }
    entry = await setup_entry(hass)
    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    assert _options(result)[0] == ("ID-FRONT", "Front Door (Hall)")
    # A list stored before the model and device id existed still loads and is used.
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_lock": "ID-FRONT"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Front Door", "apple_name": "Front Door"}
    )
    assert result["step_id"] == "reachability"

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert STORAGE_KEY not in hass_storage


async def test_set_apple_locks_checks_its_input(
    hass: HomeAssistant, hass_read_only_user: User
) -> None:
    """A lock needs an id and a name; the action is for admins only."""
    await setup_entry(hass)
    with pytest.raises(vol.Invalid):
        await _set_apple_locks(hass, [{"name": "Front Door"}])
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "set_apple_locks",
            {"locks": []},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )


def test_suggested_name() -> None:
    assert suggested_name("Front Door") == "Front Door"
    assert suggested_name("Garage Door Lock") == "Garage Door"
    assert suggested_name("Back Door lock") == "Back Door"
    assert suggested_name("Lock") == "Lock"


async def test_add_lock(hass: HomeAssistant) -> None:
    """Adding a lock makes its entities; the key comes from the name."""
    entry = await setup_entry(hass)
    result = await _start_lock_flow(hass, entry.entry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": " Front Door ", "apple_name": "Front Door"}
    )
    result = await _no_check(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    subentry = next(iter(entry.subentries.values()))
    assert subentry.title == "Front Door"
    assert subentry.unique_id == "front_door"
    assert dict(subentry.data) == {
        "name": "Front Door",
        "key": "front_door",
        "apple_name": "Front Door",
    }
    assert hass.states.get("lock.front_door_lock") is not None
    assert hass.states.get("switch.hkls_front_door_status") is not None


async def test_add_lock_with_helpers(hass: HomeAssistant) -> None:
    """The pickers are stored, and no own switch is made for them."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    entry = await setup_entry(hass)
    result = await _start_lock_flow(hass, entry.entry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Front Door",
            "apple_name": "Front Door",
            "status_entity": "input_boolean.door_status",
            "lock_entity": "input_boolean.door_lock",
            "unlock_entity": "input_boolean.door_unlock",
        },
    )
    result = await _no_check(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert hass.states.get("switch.hkls_front_door_status") is None
    assert hass.states.get("switch.hkls_front_door_state_request") is not None


async def test_lock_flow_errors(hass: HomeAssistant) -> None:
    """Duplicate names, empty names, own switches and one entity twice are refused."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    await async_setup_component(hass, "input_boolean", HELPERS)

    result = await _start_lock_flow(hass, entry.entry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "front door", "apple_name": "Other"}
    )
    assert result["errors"] == {"name": "already_configured"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "!!", "apple_name": "Other"}
    )
    assert result["errors"] == {"name": "invalid_name"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Side Gate",
            "apple_name": "Side Gate",
            "status_entity": "switch.hkls_front_door_status",
        },
    )
    assert result["errors"] == {"status_entity": "own_entity"}

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Side Gate",
            "apple_name": "Side Gate",
            "lock_entity": "input_boolean.door_lock",
            "unlock_entity": "input_boolean.door_lock",
        },
    )
    assert result["errors"] == {"unlock_entity": "same_entity"}


async def test_apple_name_given_and_one_lock_only(hass: HomeAssistant) -> None:
    """An Apple name of only spaces is refused, and so is one another lock has,
    compared ignoring case, in "Add lock" and in reconfigure; reconfigure does not
    compare a lock with itself."""
    entry = await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))

    result = await _start_lock_flow(hass, entry.entry_id)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Garage Door", "apple_name": "   "}
    )
    assert result["errors"] == {"apple_name": "apple_name_empty"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Garage Door", "apple_name": " front door "}
    )
    assert result["errors"] == {"apple_name": "apple_name_taken"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Garage Door", "apple_name": "Garage Door"}
    )
    assert result["step_id"] == "reachability"

    gate = next(i for i, s in entry.subentries.items() if s.title == "Side Gate")
    result = await _reconfigure(hass, entry, gate)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "  ", "device_id": "none"}
    )
    assert result["errors"] == {"apple_name": "apple_name_empty"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "FRONT DOOR", "device_id": "none"}
    )
    assert result["errors"] == {"apple_name": "apple_name_taken"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "side gate", "device_id": "none"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.subentries[gate].data["apple_name"] == "side gate"


async def test_reconfigure_lock(hass: HomeAssistant) -> None:
    """Reconfigure changes the Apple name and the pickers; dropping a picker brings the
    lock's own switch back."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    entry = await setup_entry(
        hass, lock_subentry("Front Door", status_entity="input_boolean.door_status")
    )
    assert hass.states.get("switch.hkls_front_door_status") is None
    subentry_id = next(iter(entry.subentries))

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "lock"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Front Entrance", "device_id": "none"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    subentry = entry.subentries[subentry_id]
    assert dict(subentry.data) == {
        "name": "Front Door",
        "key": "front_door",
        "apple_name": "Front Entrance",
    }
    assert hass.states.get("switch.hkls_front_door_status") is not None
    rules = await hass.services.async_call(
        DOMAIN, "apple_rules", {}, blocking=True, return_response=True
    )
    assert "zz HKLS Front Entrance locked" in {rule["name"] for rule in rules["rules"]}


# --- The reachability check -------------------------------------------------------------

FRONT_ID = "AA:00:00:00:00:01"
GARAGE_ID = "BB:00:00:00:00:02"
GATE_ID = "CC:00:00:00:00:03"


def _records(hap_cache: HapCache) -> None:
    """Three door locks, two of one model, and a contact sensor."""
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 1")
    hap_cache.add("Encode Plus 1", GARAGE_ID, model="Lock 2")
    hap_cache.add("Encode Plus 2", GATE_ID, model="Lock 1")
    hap_cache.add("Contact", "DD:00:00:00:00:04", model="Sensor", category="10")


def _choices(result: dict, field: str = "device_id") -> list[tuple[str, str]]:
    selector = result["data_schema"].schema[field]
    return [(o["value"], o["label"]) for o in selector.config["options"]]


async def _to_reachability(
    hass: HomeAssistant, entry_id: str, pick: str | None, name: str, apple_name: str
) -> dict:
    result = await _start_lock_flow(hass, entry_id, step="pick" if pick else "details")
    if pick:
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"apple_lock": pick}
        )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": name, "apple_name": apple_name}
    )
    assert result["step_id"] == "reachability"
    return result


async def test_reachability_step_by_device_id(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """The door locks' records are listed (not the contact sensor), with "No
    reachability check"; the picked Apple lock's device id is preselected and stored."""
    _records(hap_cache)
    entry = await setup_entry(hass)
    await _set_apple_locks(
        hass,
        [{"id": "ID-GARAGE", "name": "Garage Door", "room": "Garage", "model": "Lock 2",
          "device_id": GARAGE_ID.lower()}],
    )
    result = await _to_reachability(hass, entry.entry_id, "ID-GARAGE", "Garage Door", "Garage Door")
    assert _choices(result) == [
        (FRONT_ID, f"Encode Plus · Lock 1 · {FRONT_ID}"),
        (GARAGE_ID, f"Encode Plus 1 · Lock 2 · {GARAGE_ID}"),
        (GATE_ID, f"Encode Plus 2 · Lock 1 · {GATE_ID}"),
        ("none", "No reachability check"),
    ]
    assert _suggested(result) == {"device_id": GARAGE_ID}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"device_id": GARAGE_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert next(iter(entry.subentries.values())).data["device_id"] == GARAGE_ID
    assert hass.states.get("binary_sensor.garage_door_lock_reachable") is not None


async def test_reachability_step_by_unique_model(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """Without a device id from the Mac, the only record of the lock's model; two
    records of the same model preselect nothing, and a choice is required."""
    _records(hap_cache)
    entry = await setup_entry(hass)
    await _set_apple_locks(
        hass,
        [
            {"id": "ID-GARAGE", "name": "Garage Door", "model": "Lock 2"},
            {"id": "ID-FRONT", "name": "Front Door", "model": "Lock 1"},
        ],
    )
    result = await _to_reachability(hass, entry.entry_id, "ID-GARAGE", "Garage Door", "Garage Door")
    assert _suggested(result) == {"device_id": GARAGE_ID}

    result = await _to_reachability(hass, entry.entry_id, "ID-FRONT", "Front Door", "Front Door")
    assert _suggested(result) == {}
    with pytest.raises(vol.Invalid):
        await hass.config_entries.subentries.async_configure(result["flow_id"], {})


async def test_reachability_step_entered_by_hand(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """A lock entered by hand is looked up in the Apple list by its Apple name."""
    _records(hap_cache)
    entry = await setup_entry(hass)
    await _set_apple_locks(hass, [{"id": "ID-GATE", "name": "Side Gate", "device_id": GATE_ID}])
    result = await _to_reachability(hass, entry.entry_id, "manual", "Gate", "Side Gate")
    assert _suggested(result) == {"device_id": GATE_ID}


async def test_reachability_step_without_records(hass: HomeAssistant) -> None:
    """With no record seen, only "No reachability check", which stores nothing."""
    entry = await setup_entry(hass)
    result = await _to_reachability(hass, entry.entry_id, None, "Front Door", "Front Door")
    assert _choices(result) == [("none", "No reachability check")]
    assert _suggested(result) == {"device_id": "none"}
    result = await _no_check(hass, result)
    await hass.async_block_till_done()
    assert "device_id" not in next(iter(entry.subentries.values())).data
    assert hass.states.get("binary_sensor.front_door_lock_reachable") is None


async def _reconfigure(hass: HomeAssistant, entry, subentry_id: str) -> dict:
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "lock"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": subentry_id},
    )
    assert result["step_id"] == "reconfigure"
    return result


async def test_reconfigure_adds_changes_and_removes_the_check(
    hass: HomeAssistant, hap_cache: HapCache, entity_registry
) -> None:
    _records(hap_cache)
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    subentry_id = next(iter(entry.subentries))
    await _set_apple_locks(hass, [{"id": "ID-FRONT", "name": "Front Door", "device_id": FRONT_ID}])

    # Added: preselected from the Apple list's device id for the lock's Apple name.
    result = await _reconfigure(hass, entry, subentry_id)
    assert _suggested(result)["device_id"] == FRONT_ID
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Front Door", "device_id": FRONT_ID}
    )
    await hass.async_block_till_done()
    assert entry.subentries[subentry_id].data["device_id"] == FRONT_ID
    assert hass.states.get("binary_sensor.front_door_lock_reachable") is not None

    # Changed: the stored id is preselected.
    result = await _reconfigure(hass, entry, subentry_id)
    assert _suggested(result)["device_id"] == FRONT_ID
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Front Door", "device_id": GATE_ID}
    )
    await hass.async_block_till_done()
    assert entry.subentries[subentry_id].data["device_id"] == GATE_ID
    assert hass.states.get("binary_sensor.front_door_lock_reachable").attributes[
        "device_id"
    ] == GATE_ID

    # Removed: no sensor is left behind.
    result = await _reconfigure(hass, entry, subentry_id)
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Front Door", "device_id": "none"}
    )
    await hass.async_block_till_done()
    assert "device_id" not in entry.subentries[subentry_id].data
    assert hass.states.get("binary_sensor.front_door_lock_reachable") is None
    assert entity_registry.async_get("binary_sensor.front_door_lock_reachable") is None


async def test_reconfigure_keeps_an_id_not_seen_now(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 1")
    entry = await setup_entry(hass, lock_subentry("Front Door", device_id=GATE_ID))
    result = await _reconfigure(hass, entry, next(iter(entry.subentries)))
    assert _choices(result) == [
        (FRONT_ID, f"Encode Plus · Lock 1 · {FRONT_ID}"),
        (GATE_ID, f"{GATE_ID} · not seen now"),
        ("none", "No reachability check"),
    ]
    assert _suggested(result)["device_id"] == GATE_ID


async def test_add_lock_offers_the_sent_id_not_another_locks_record(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """Front Door has the only record seen. Side Gate, of the same model, gets the
    device id the Mac script sent, offered as not seen now, and not Front Door's."""
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 1")
    entry = await setup_entry(hass, lock_subentry("Front Door", device_id=FRONT_ID))
    await _set_apple_locks(
        hass, [{"id": "ID-GATE", "name": "Side Gate", "model": "Lock 1", "device_id": GATE_ID}]
    )
    result = await _to_reachability(hass, entry.entry_id, "ID-GATE", "Side Gate", "Side Gate")
    assert _choices(result) == [
        (GATE_ID, f"{GATE_ID} · not seen now"),
        ("none", "No reachability check"),
    ]
    assert _suggested(result) == {"device_id": GATE_ID}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"device_id": GATE_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert sorted(s.data["device_id"] for s in entry.subentries.values()) == [
        FRONT_ID,
        GATE_ID,
    ]


async def test_add_lock_model_among_free_records(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """The model match counts only the records no other lock uses (compared ignoring
    case); a sent device id another lock has chooses nothing."""
    _records(hap_cache)
    entry = await setup_entry(hass, lock_subentry("Front Door", device_id=FRONT_ID.lower()))
    free = [
        (GARAGE_ID, f"Encode Plus 1 · Lock 2 · {GARAGE_ID}"),
        (GATE_ID, f"Encode Plus 2 · Lock 1 · {GATE_ID}"),
        ("none", "No reachability check"),
    ]
    await _set_apple_locks(hass, [{"id": "ID-GATE", "name": "Side Gate", "model": "Lock 1"}])
    result = await _to_reachability(hass, entry.entry_id, "ID-GATE", "Side Gate", "Side Gate")
    assert _choices(result) == free
    assert _suggested(result) == {"device_id": GATE_ID}

    await _set_apple_locks(
        hass, [{"id": "ID-GATE", "name": "Side Gate", "model": "Lock 1", "device_id": FRONT_ID}]
    )
    result = await _to_reachability(hass, entry.entry_id, "ID-GATE", "Side Gate", "Side Gate")
    assert _choices(result) == free
    assert _suggested(result) == {}


async def test_add_lock_refuses_a_record_taken_meanwhile(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """A record another lock took while the form was open is refused on submit."""
    _records(hap_cache)
    entry = await setup_entry(hass)
    first = await _to_reachability(hass, entry.entry_id, None, "Side Gate", "Side Gate")
    second = await _to_reachability(hass, entry.entry_id, None, "Garage Door", "Garage Door")
    await hass.config_entries.subentries.async_configure(second["flow_id"], {"device_id": GATE_ID})
    await hass.async_block_till_done()

    result = await hass.config_entries.subentries.async_configure(
        first["flow_id"], {"device_id": GATE_ID}
    )
    assert result["errors"] == {"device_id": "device_id_taken"}
    assert result["description_placeholders"]["other"] == "Garage Door"
    assert GATE_ID not in [value for value, _ in _choices(result)]
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"device_id": FRONT_ID}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reconfigure_leaves_out_another_locks_record(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """A lock without a stored id is not offered another lock's record, and the model
    match counts only the records no other lock uses."""
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 1")
    entry = await setup_entry(
        hass, lock_subentry("Front Door", device_id=FRONT_ID), lock_subentry("Side Gate")
    )
    await _set_apple_locks(hass, [{"id": "ID-GATE", "name": "Side Gate", "model": "Lock 1"}])
    gate = next(i for i, s in entry.subentries.items() if s.title == "Side Gate")
    result = await _reconfigure(hass, entry, gate)
    assert _choices(result) == [("none", "No reachability check")]
    assert _suggested(result)["device_id"] == "none"

    hap_cache.add("Encode Plus 2", GATE_ID, model="Lock 1")
    result = await _reconfigure(hass, entry, gate)
    assert [value for value, _ in _choices(result)] == [GATE_ID, "none"]
    assert _suggested(result)["device_id"] == GATE_ID


async def test_reconfigure_refuses_another_locks_record(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    """Two locks that already store the same id: each still sees its own record, and
    keeping it is refused until one of them takes another."""
    _records(hap_cache)
    entry = await setup_entry(
        hass,
        lock_subentry("Front Door", device_id=FRONT_ID),
        lock_subentry("Side Gate", device_id=FRONT_ID),
    )
    gate = next(i for i, s in entry.subentries.items() if s.title == "Side Gate")
    result = await _reconfigure(hass, entry, gate)
    assert [value for value, _ in _choices(result)] == [FRONT_ID, GARAGE_ID, GATE_ID, "none"]
    assert _suggested(result)["device_id"] == FRONT_ID
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Side Gate", "device_id": FRONT_ID}
    )
    assert result["errors"] == {"device_id": "device_id_taken"}
    assert result["description_placeholders"]["other"] == "Front Door"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_name": "Side Gate", "device_id": GATE_ID}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.subentries[gate].data["device_id"] == GATE_ID


async def test_set_apple_locks_model_and_device_id(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The action takes an optional model and device id and stores them; empty is
    none."""
    await setup_entry(hass)
    await _set_apple_locks(
        hass,
        [
            {"id": "ID-FRONT", "name": "Front Door", "model": " Lock 1 ", "device_id": FRONT_ID},
            {"id": "ID-GATE", "name": "Side Gate", "model": "", "device_id": None},
        ],
    )
    stored = hass_storage[STORAGE_KEY]["data"]["locks"]
    assert (stored[0]["model"], stored[0]["device_id"]) == ("Lock 1", FRONT_ID)
    assert (stored[1]["model"], stored[1]["device_id"]) == (None, None)


# --- The lock's HomeClaw id -------------------------------------------------------------

TWO_CELLAR_DOORS = [
    {"id": "ID-CELLAR-IN", "name": "Cellar Door", "room": "Cellar"},
    {"id": "ID-CELLAR-GAR", "name": "Cellar Door", "room": "Garage"},
]


def _lock_refs(rules: dict) -> list[dict[str, str]]:
    """Every reference to a real lock in the wanted list."""
    refs = [a["accessory"] for s in rules["scenes"] for a in s["actions"]]
    for rule in rules["rules"]:
        refs.append(rule["trigger"]["accessory"])
        refs.extend(c["accessory"] for c in rule["conditions"])
    return [ref for ref in refs if ref["category"] == "lock"]


async def test_picked_lock_stores_its_homeclaw_id(hass: HomeAssistant) -> None:
    """Of two locks of one name, the one picked is stored by its id, and the wanted
    list carries it. The other is not offered: its name is taken."""
    entry = await setup_entry(hass)
    await _set_apple_locks(hass, [*APPLE_LOCKS, *TWO_CELLAR_DOORS])
    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    assert ("ID-CELLAR-GAR", "Cellar Door (Garage)") in _options(result)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"apple_lock": "ID-CELLAR-GAR"}
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {"name": "Garage Cellar Door", "apple_name": "Cellar Door"}
    )
    result = await _no_check(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert dict(next(iter(entry.subentries.values())).data) == {
        "name": "Garage Cellar Door",
        "key": "garage_cellar_door",
        "apple_name": "Cellar Door",
        "homeclaw_id": "ID-CELLAR-GAR",
    }

    rules = await hass.services.async_call(
        DOMAIN, "apple_rules", {}, blocking=True, return_response=True
    )
    refs = _lock_refs(rules)
    assert refs
    assert all(
        ref == {"name": "Cellar Door", "category": "lock", "homeclaw_id": "ID-CELLAR-GAR"}
        for ref in refs
    )

    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    assert [value for value, _ in _options(result)] == [
        "ID-FRONT",
        "ID-GARAGE",
        "ID-SIDE",
        "manual",
    ]


async def test_picker_hides_by_id_and_by_name_ignoring_case(hass: HomeAssistant) -> None:
    """A lock is added when a lock stores its id (renamed in the Home app since) or has
    its Apple name in any case."""
    entry = await setup_entry(
        hass,
        lock_subentry("Garage", apple_name="Old Garage Name", homeclaw_id="ID-GARAGE"),
        lock_subentry("Front", apple_name="front door"),
    )
    await _set_apple_locks(hass, APPLE_LOCKS)
    result = await _start_lock_flow(hass, entry.entry_id, step="pick")
    assert [value for value, _ in _options(result)] == ["ID-SIDE", "manual"]


async def test_entered_by_hand_gets_the_homeclaw_id_by_name(hass: HomeAssistant) -> None:
    """A lock entered by hand, or picked and then given another Apple name, gets the id
    of the one listed lock with exactly that name; else none."""
    entry = await setup_entry(hass)
    await _set_apple_locks(hass, [*APPLE_LOCKS, *TWO_CELLAR_DOORS])
    for name, choice, apple_name, homeclaw_id in (
        ("Gate", "manual", "Side Gate", "ID-SIDE"),
        ("Shed", "manual", "Shed Door", None),
        ("Front", "ID-GARAGE", "Front Door", "ID-FRONT"),
        ("Cellar", "manual", "Cellar Door", None),
    ):
        result = await _start_lock_flow(hass, entry.entry_id, step="pick")
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"apple_lock": choice}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"name": name, "apple_name": apple_name}
        )
        result = await _no_check(hass, result)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        data = next(s.data for s in entry.subentries.values() if s.title == name)
        assert data.get("homeclaw_id") == homeclaw_id, name


async def test_reconfigure_keeps_replaces_or_drops_the_homeclaw_id(
    hass: HomeAssistant,
) -> None:
    """Saving Reconfigure keeps the id while the Apple name is unchanged and the list has
    the id or is empty; otherwise it takes the id of the one listed lock of the name."""
    entry = await setup_entry(hass, lock_subentry("Front Door", homeclaw_id="ID-OLD"))
    subentry_id = next(iter(entry.subentries))

    async def save(apple_name: str) -> str | None:
        result = await _reconfigure(hass, entry, subentry_id)
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"apple_name": apple_name, "device_id": "none"}
        )
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        return entry.subentries[subentry_id].data.get("homeclaw_id")

    # No list sent: kept.
    assert await save("Front Door") == "ID-OLD"
    # The list has the name under another id (paired again): replaced.
    await _set_apple_locks(hass, APPLE_LOCKS)
    assert await save("Front Door") == "ID-FRONT"
    # Kept while the list has it.
    assert await save("Front Door") == "ID-FRONT"
    # Another Apple name: that lock's id, or none.
    assert await save("Side Gate") == "ID-SIDE"
    assert await save("Shed Door") is None
    # A lock without an id gets one when its name is listed.
    assert await save("Front Door") == "ID-FRONT"
