"""The diagnostics download: what it shows, and that nothing in it names or locates
anything in the home."""

from __future__ import annotations

import json
import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.input_boolean import DOMAIN as INPUT_BOOLEAN
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.components.diagnostics import _get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.homekit_lock_sync.const import DOMAIN

from .conftest import FakeLock, FakePing, HapCache, advance, lock_subentry, setup_entry

# Made up, and each distinctive enough that finding it anywhere in the download is a
# leak: the names, Apple names, room, ids, instance names and addresses of two locks.
PORCH = "Zanzibar Porch"
PORCH_APPLE = "Quokka Porch Lock"
PORCH_ID = "AA:11:22:33:44:01"
PORCH_INSTANCE = "Marmalade Encode"
PORCH_ADDRESS = "fd7e:1234:5678::a1"
PORCH_HELPER = "input_boolean.wombat_status"
SHED = "Kestrel Shed"
SHED_ID = "BB:11:22:33:44:02"
SHED_INSTANCE = "Gooseberry Encode"
SHED_ADDRESS = "2a02:1810::b2"
ROOM = "Pelican Room"
APPLE_ID = "HC-ID-NARWHAL"
# The shed stores its HomeClaw id; Apple Home has it under another name.
SHED_HOMECLAW_ID = "HC-ID-OCELOT"
SHED_APPLE = "Ocelot Gate"
# Another lock in Apple Home with the shed's Apple name: not the shed, which stores its id.
OTHER_SHED_ID = "HC-ID-PLATYPUS"
SECRETS = (
    PORCH,
    PORCH_APPLE,
    PORCH_ID,
    PORCH_INSTANCE,
    PORCH_ADDRESS,
    PORCH_HELPER,
    SHED,
    SHED_ID,
    SHED_INSTANCE,
    SHED_ADDRESS,
    ROOM,
    APPLE_ID,
    SHED_HOMECLAW_ID,
    SHED_APPLE,
    OTHER_SHED_ID,
    # The words alone, which entity ids and keys are made from.
    "zanzibar",
    "quokka",
    "wombat",
    "kestrel",
    "marmalade",
    "gooseberry",
    "pelican",
    "narwhal",
    "ocelot",
    "platypus",
)


@pytest.fixture
def quiet_access_log(monkeypatch: pytest.MonkeyPatch) -> None:
    """aiohttp's access log fails with an error under freezegun's clock (its local time
    has no UTC offset), and the suite fails a test on any logged error."""
    monkeypatch.setattr(logging.getLogger("aiohttp.access"), "disabled", True)


async def _setup(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
):
    assert await async_setup_component(
        hass, INPUT_BOOLEAN, {INPUT_BOOLEAN: {"wombat_status": {"name": "Wombat status"}}}
    )
    hap_cache.add(PORCH_INSTANCE, PORCH_ID, addresses=(PORCH_ADDRESS,))
    hap_cache.add(SHED_INSTANCE, SHED_ID, addresses=(SHED_ADDRESS,))
    fake_ping.alive = {PORCH_ADDRESS}
    entry = await setup_entry(
        hass,
        lock_subentry(
            PORCH, apple_name=PORCH_APPLE, device_id=PORCH_ID, status_entity=PORCH_HELPER
        ),
        lock_subentry(SHED, device_id=SHED_ID, homeclaw_id=SHED_HOMECLAW_ID),
    )
    apple = fake_apple(FakeLock("zanzibar_porch"), FakeLock("kestrel_shed"))
    apple.use_helpers(
        "zanzibar_porch",
        PORCH_HELPER,
        "switch.hkls_zanzibar_porch_lock",
        "switch.hkls_zanzibar_porch_unlock",
    )
    await hass.services.async_call(
        DOMAIN,
        "set_apple_locks",
        {
            "locks": [
                {
                    "id": APPLE_ID,
                    "name": PORCH_APPLE.lower(),
                    "room": ROOM,
                    "model": "Lock 1",
                    "device_id": PORCH_ID,
                },
                {"id": SHED_HOMECLAW_ID, "name": SHED_APPLE},
                {"id": OTHER_SHED_ID, "name": SHED},
            ]
        },
        blocking=True,
    )
    # The first round of requests and of pings, then two more rounds of pings.
    await advance(hass, freezer, 120)
    await hass.async_block_till_done(wait_background_tasks=True)
    await advance(hass, freezer, 600, step=10)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


@pytest.mark.usefixtures("quiet_access_log")
async def test_nothing_names_or_locates_the_home(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """The whole download, Home Assistant's own parts included, holds none of the names,
    ids, instance names or addresses the setup used, in any case."""
    entry = await _setup(hass, freezer, hap_cache, fake_ping, fake_apple)
    payload = await _get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = json.dumps(payload).casefold()
    assert [secret for secret in SECRETS if secret.casefold() in text] == []
    # The address parts too, in case an address is written another way.
    assert "1234:5678" not in text and "2a02" not in text


@pytest.mark.usefixtures("quiet_access_log")
async def test_what_it_shows(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    entry = await _setup(hass, freezer, hap_cache, fake_ping, fake_apple)
    data = (await _get_diagnostics_for_config_entry(hass, hass_client, entry))["data"]

    assert data["entry"]["state"] == "loaded"
    assert data["entry"]["options"]["state_interval"] == 15

    porch, shed = data["locks"]
    assert (porch["lock"], shed["lock"]) == ("lock 1", "lock 2")
    # The Apple list has the porch's Apple name in other case, and the shed's exactly
    # (another lock's).
    assert porch["apple_name_in_apple_list"] == "ignoring case"
    assert shed["apple_name_in_apple_list"] == "exact"
    assert porch["device_id"] == "**REDACTED**"
    # Only the shed stores a HomeClaw id, and the Apple list has it.
    assert (porch["homeclaw_id"], porch["homeclaw_id_in_apple_list"]) == (None, None)
    assert (shed["homeclaw_id"], shed["homeclaw_id_in_apple_list"]) == ("**REDACTED**", True)
    assert porch["available"] is True and porch["is_locked"] is True
    assert porch["state_misses"] == 0 and porch["battery"] == 100
    assert porch["doubted_battery"] is None and porch["battery_asked_again"] == 0
    # The first answer corrected the porch's helper, which is not counted, and the
    # integration writing the helper is no report.
    for lock in (porch, shed):
        assert lock["missed_reports"] == 0
        assert lock["reports_may_be_lost"] is False
        assert lock["last_report_at"] is None
        assert lock["reports_missed_issue"] is False
    assert porch["switches"]["status"] == {
        "adopted": True,
        "domain": "input_boolean",
        "state": "on",
    }
    assert porch["switches"]["jammed"] is None
    assert porch["switches"]["state_request"] == {
        "adopted": False,
        "is_on": False,
        "entity_id_as_expected": True,
    }
    assert porch["command_key"]["held"] is None
    assert porch["command_key"]["entity_id_as_expected"] is True

    # The porch answers pings; the shed never has.
    assert porch["reachability"] == {
        "instance": "**REDACTED**",
        "address": "**REDACTED**",
        "address_kind": "unique local",
        "replied": True,
        "reachable": True,
        "failed_checks": 0,
        "checked": True,
        "last_check": "reply",
        "last_reply": porch["reachability"]["last_reply"],
        "rounds_never_replied": 0,
    }
    assert porch["reachability"]["last_reply"] is not None
    assert shed["reachability"]["address_kind"] == "global"
    assert shed["reachability"]["replied"] is False
    assert shed["reachability"]["last_check"] == "no reply"
    assert shed["reachability"]["rounds_never_replied"] >= 2

    # The shed is matched by its HomeClaw id, the porch by its Apple name; the lock with
    # the shed's Apple name is not the shed.
    assert data["apple_list"]["locks"] == [
        {"added_as": None, "room": None, "model": None, "device_id": None},
        {"added_as": "lock 2", "room": None, "model": None, "device_id": None},
        {
            "added_as": "lock 1",
            "room": "**REDACTED**",
            "model": "Lock 1",
            "device_id": "**REDACTED**",
        }
    ]

    hub = data["hub"]
    assert hub["link"] is True and hub["last_sync"] is not None
    assert hub["phase"] in ("idle", "gap")
    assert hub["battery_held"] is False
    assert hub["answer_dimmers"]["state"]["entity_id_as_expected"] is True
    assert hub["reachability"] == {
        "can_ping": True,
        "privileged": True,
        "route_down": False,
        "send_down": False,
    }


async def test_entry_not_loaded(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """An entry that is not loaded still gives its options and locks, without the
    hub's state."""
    entry = await setup_entry(hass, lock_subentry(PORCH, device_id=PORCH_ID))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    data = (await _get_diagnostics_for_config_entry(hass, hass_client, entry))["data"]
    assert data["entry"]["state"] == "not_loaded"
    assert "hub" not in data
    assert data["locks"] == [
        {
            "lock": "lock 1",
            "subentry_id": data["locks"][0]["subentry_id"],
            "apple_name_in_apple_list": "no",
            "homeclaw_id": None,
            "homeclaw_id_in_apple_list": None,
            "device_id": "**REDACTED**",
        }
    ]
