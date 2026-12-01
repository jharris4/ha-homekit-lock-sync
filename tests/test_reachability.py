"""Reachability over Thread: reading the zeroconf cache, the rounds of pings, the sensor,
and the lock going unavailable while it does not answer."""

from __future__ import annotations

import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components import zeroconf
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.homekit_lock_sync.reachability import (
    _names,
    async_find_record,
    async_lock_records,
)

from .conftest import FakeLock, FakePing, HapCache, advance, lock_subentry, setup_entry

FRONT_ID = "AA:00:00:00:00:01"
GATE_ID = "BB:00:00:00:00:02"
FRONT_ADDRESS = "fd00::a"
GATE_ADDRESS = "fd00::b"
FRONT_SENSOR = "binary_sensor.front_door_lock_reachable"
GATE_SENSOR = "binary_sensor.side_gate_lock_reachable"
FRONT_LOCK = "lock.front_door_lock"
GATE_LOCK = "lock.side_gate_lock"
ROUTE_DOWN = "Home Assistant's route to Thread may be down"


async def _wait(hass: HomeAssistant) -> None:
    """Let a round of checks, which runs as a background task, finish."""
    await hass.async_block_till_done(wait_background_tasks=True)


async def _to(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    await advance(hass, freezer, seconds)
    await _wait(hass)


async def _two_locks(
    hass: HomeAssistant,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    options: dict | None = None,
):
    hap_cache.add("Encode Plus", FRONT_ID, addresses=(FRONT_ADDRESS,))
    hap_cache.add("Encode Plus 1", GATE_ID, addresses=(GATE_ADDRESS,))
    fake_ping.alive = {FRONT_ADDRESS, GATE_ADDRESS}
    entry = await setup_entry(
        hass,
        lock_subentry("Front Door", device_id=FRONT_ID),
        lock_subentry("Side Gate", device_id=GATE_ID),
        options=options,
    )
    # The Apple side answers state and battery requests throughout.
    apple = fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    return entry, apple


def _warnings(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and text in r.getMessage()
    ]


def _infos(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.levelno == logging.INFO and text in r.getMessage()
    ]


# --- Reading the zeroconf cache -----------------------------------------------------------


async def test_record_found_by_device_id_ignoring_case(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 2", addresses=(FRONT_ADDRESS,))
    hap_cache.add("Encode Plus 1", GATE_ID, addresses=(GATE_ADDRESS,))
    record = await async_find_record(hass, FRONT_ID.lower(), None)
    assert record is not None
    assert (record.instance, record.device_id, record.model, record.address) == (
        "Encode Plus",
        FRONT_ID,
        "Lock 2",
        FRONT_ADDRESS,
    )
    assert await async_find_record(hass, "CC:00:00:00:00:03", None) is None


async def test_last_name_is_read_first(hass: HomeAssistant, hap_cache: HapCache) -> None:
    hap_cache.add("Encode Plus", FRONT_ID)
    hap_cache.add("Encode Plus 1", GATE_ID)
    hap_cache.add("Encode Plus 2", "CC:00:00:00:00:03")
    zc = (await zeroconf.async_get_async_instance(hass)).zeroconf
    assert _names(zc, "encode plus 2")[0] == "Encode Plus 2._hap._udp.local."
    assert _names(zc, "Encode Plus 1")[0] == "Encode Plus 1._hap._udp.local."
    # The name last seen is only where to look first: a record under it with another
    # device id is not taken.
    record = await async_find_record(hass, FRONT_ID, "Encode Plus 2")
    assert record is not None and record.instance == "Encode Plus"


async def test_renamed_instance_still_found(hass: HomeAssistant, hap_cache: HapCache) -> None:
    hap_cache.add("Encode Plus", FRONT_ID)
    hap_cache.remove("Encode Plus")
    hap_cache.add("Encode Plus (2)", FRONT_ID, addresses=("fd00::c",))
    record = await async_find_record(hass, FRONT_ID, "Encode Plus")
    assert record is not None
    assert (record.instance, record.address) == ("Encode Plus (2)", "fd00::c")


async def test_link_local_skipped(hass: HomeAssistant, hap_cache: HapCache) -> None:
    hap_cache.add("Encode Plus", FRONT_ID, addresses=("fe80::1", FRONT_ADDRESS, "fd00::9"))
    record = await async_find_record(hass, FRONT_ID, None)
    assert record is not None and record.address == FRONT_ADDRESS
    hap_cache.add("Encode Plus", FRONT_ID, addresses=("fe80::1",))
    record = await async_find_record(hass, FRONT_ID, None)
    assert record is not None and record.address is None


async def test_record_without_id_ignored_and_only_locks_listed(
    hass: HomeAssistant, hap_cache: HapCache
) -> None:
    hap_cache.add("No Id", None)
    hap_cache.add("Encode Plus 1", GATE_ID, model="Lock 1")
    hap_cache.add("Encode Plus", FRONT_ID, model="Lock 2")
    hap_cache.add("Contact", "DD:00:00:00:00:04", category="10")
    assert [(r.instance, r.device_id) for r in await async_lock_records(hass)] == [
        ("Encode Plus", FRONT_ID),
        ("Encode Plus 1", GATE_ID),
    ]
    assert (await async_lock_records(hass))[0].label == f"Encode Plus · Lock 2 · {FRONT_ID}"


# --- The rounds of checks -----------------------------------------------------------------


async def test_first_round_after_start_then_each_interval(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """The first round 90 s after start, then every interval (5 min by default), each
    checking every lock; the sensor is unknown until its first check."""
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    assert hass.states.get(FRONT_SENSOR).state == STATE_UNKNOWN
    await _to(hass, freezer, 89)
    assert fake_ping.calls == []
    await _to(hass, freezer, 1)
    assert sorted(fake_ping.addresses()) == [FRONT_ADDRESS, GATE_ADDRESS]
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert hass.states.get(GATE_SENSOR).state == STATE_ON
    await _to(hass, freezer, 209)
    assert len(fake_ping.calls) == 2
    await _to(hass, freezer, 1)
    assert len(fake_ping.calls) == 4
    await _to(hass, freezer, 300)
    assert len(fake_ping.calls) == 6


async def test_interval_option(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    await _two_locks(hass, hap_cache, fake_ping, fake_apple, {"reachability_interval": 10})
    await _to(hass, freezer, 90)
    assert len(fake_ping.calls) == 2
    await _to(hass, freezer, 500)
    assert len(fake_ping.calls) == 2
    await _to(hass, freezer, 10)
    assert len(fake_ping.calls) == 4


async def test_interval_zero_turns_the_check_off(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    await _two_locks(hass, hap_cache, fake_ping, fake_apple, {"reachability_interval": 0})
    assert hass.states.get(FRONT_SENSOR) is None
    assert hass.states.get(GATE_SENSOR) is None
    await _to(hass, freezer, 700)
    assert fake_ping.calls == []
    assert hass.states.get(FRONT_LOCK).state == "locked"


async def test_stops_at_first_reply_with_timeout_and_count(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """One ping at a time, each waiting the ping timeout, until the first reply or the
    ping count."""
    await _two_locks(
        hass, hap_cache, fake_ping, fake_apple, {"ping_timeout": 7, "ping_count": 4}
    )
    fake_ping.drop[FRONT_ADDRESS] = 2
    fake_ping.alive.discard(GATE_ADDRESS)
    await _to(hass, freezer, 90)
    front = [c for c in fake_ping.calls if c["address"] == FRONT_ADDRESS]
    gate = [c for c in fake_ping.calls if c["address"] == GATE_ADDRESS]
    assert len(front) == 3
    assert len(gate) == 4
    assert all(c["count"] == 1 and c["timeout"] == 7 and c["privileged"] for c in fake_ping.calls)
    assert hass.states.get(FRONT_SENSOR).attributes["failed_checks"] == 0
    assert hass.states.get(GATE_SENSOR).attributes["failed_checks"] == 1


async def test_two_failed_checks_make_the_lock_unavailable(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One failed check keeps the sensor on; two in a row turn it off and make the lock
    unavailable, with one warning; one reply brings both back, with an info line. State
    and battery requests go on meanwhile."""
    _, apple = await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON

    fake_ping.alive.discard(FRONT_ADDRESS)
    await _to(hass, freezer, 210)
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert hass.states.get(FRONT_SENSOR).attributes["failed_checks"] == 1
    assert hass.states.get(FRONT_LOCK).state == "locked"
    assert _warnings(caplog, "unreachable") == []

    await _to(hass, freezer, 300)
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF
    assert hass.states.get(FRONT_SENSOR).attributes["failed_checks"] == 2
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE
    assert hass.states.get(GATE_LOCK).state == "locked"
    assert _warnings(caplog, "unreachable") == [
        (
            "Front Door: no reply to a ping in 2 checks in a row; unreachable, so the lock "
            "is unavailable"
        )
    ]

    # The next check, with the state round at 15 minutes, which still asks the
    # unreachable lock.
    asked = apple.requests().count("switch.hkls_front_door_state_request")
    await _to(hass, freezer, 300)
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF
    assert len(_warnings(caplog, "unreachable")) == 1
    assert apple.requests().count("switch.hkls_front_door_state_request") == asked + 1
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE

    fake_ping.alive.add(FRONT_ADDRESS)
    await _to(hass, freezer, 300)
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert hass.states.get(FRONT_SENSOR).attributes["failed_checks"] == 0
    assert hass.states.get(FRONT_SENSOR).attributes["last_reply"] is not None
    assert hass.states.get(FRONT_LOCK).state == "locked"
    assert _infos(caplog, "answered a ping again") == ["Front Door: answered a ping again; reachable"]


async def test_address_changes_between_checks(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """The address is looked up before every check."""
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    hap_cache.add("Encode Plus", FRONT_ID, addresses=("fd00::c",))
    fake_ping.alive = {"fd00::c", GATE_ADDRESS}
    fake_ping.calls.clear()
    await _to(hass, freezer, 210)
    assert sorted(fake_ping.addresses()) == [GATE_ADDRESS, "fd00::c"]
    state = hass.states.get(FRONT_SENSOR)
    assert state.state == STATE_ON
    assert state.attributes["address"] == "fd00::c"


async def test_missing_record_pings_the_last_address(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    hap_cache.remove("Encode Plus")
    fake_ping.calls.clear()
    await _to(hass, freezer, 210)
    assert sorted(fake_ping.addresses()) == [FRONT_ADDRESS, GATE_ADDRESS]
    state = hass.states.get(FRONT_SENSOR)
    assert (state.state, state.attributes["instance"]) == (STATE_ON, "Encode Plus")


async def test_no_address_since_start(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """A lock whose record has not been seen since start cannot be pinged: its sensor is
    unavailable and its lock untouched. The other lock, checked alone, counts its own
    failures."""
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    hap_cache.remove("Encode Plus 1")
    fake_ping.alive = set()
    await _to(hass, freezer, 90)
    assert fake_ping.addresses() == [FRONT_ADDRESS] * 3
    assert hass.states.get(GATE_SENSOR).state == STATE_UNAVAILABLE
    assert hass.states.get(GATE_LOCK).state != STATE_UNAVAILABLE
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert hass.states.get(FRONT_SENSOR).attributes["failed_checks"] == 1
    await _to(hass, freezer, 210)
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE

    # Its record appears: the sensor comes back with the check.
    hap_cache.add("Encode Plus 1", GATE_ID, addresses=(GATE_ADDRESS,))
    fake_ping.alive = {GATE_ADDRESS}
    await _to(hass, freezer, 300)
    assert hass.states.get(GATE_SENSOR).state == STATE_ON


async def test_every_lock_failing_counts_against_none(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """When every checked lock fails in the same round, the failures do not count: only
    the sensors go unavailable, with one warning, until a lock answers again."""
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    fake_ping.alive = set()
    for _ in range(3):
        await _to(hass, freezer, 300 if _ else 210)
        assert hass.states.get(FRONT_SENSOR).state == STATE_UNAVAILABLE
        assert hass.states.get(GATE_SENSOR).state == STATE_UNAVAILABLE
        assert hass.states.get(FRONT_LOCK).state == "locked"
        assert hass.states.get(GATE_LOCK).state == "locked"
    assert len(_warnings(caplog, ROUTE_DOWN)) == 1
    assert _warnings(caplog, ROUTE_DOWN)[0].startswith("None of the 2 locks answered a ping")
    assert _warnings(caplog, "unreachable") == []

    # One answers: the sensors are back, and the other lock's failure now counts.
    fake_ping.alive = {GATE_ADDRESS}
    await _to(hass, freezer, 300)
    assert _infos(caplog, "route to Thread is back") != []
    assert hass.states.get(GATE_SENSOR).state == STATE_ON
    front = hass.states.get(FRONT_SENSOR)
    assert (front.state, front.attributes["failed_checks"]) == (STATE_ON, 1)


async def test_a_single_lock_failing_counts(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With only one lock checked, its failures are its own."""
    hap_cache.add("Encode Plus", FRONT_ID, addresses=(FRONT_ADDRESS,))
    await setup_entry(hass, lock_subentry("Front Door", device_id=FRONT_ID))
    fake_apple(FakeLock("front_door"))
    await _to(hass, freezer, 90)
    await _to(hass, freezer, 210)
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE
    assert _warnings(caplog, ROUTE_DOWN) == []


async def test_no_socket(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Without any ICMP socket the sensors are unavailable, one warning is logged, and
    the locks are untouched."""
    fake_ping.sockets = set()
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 400)
    assert fake_ping.calls == []
    assert hass.states.get(FRONT_SENSOR).state == STATE_UNAVAILABLE
    assert hass.states.get(GATE_SENSOR).state == STATE_UNAVAILABLE
    assert hass.states.get(FRONT_LOCK).state == "locked"
    assert len(_warnings(caplog, "No ICMP socket can be opened")) == 1


async def test_unprivileged_socket(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """Without a raw socket, the unprivileged kind is used."""
    fake_ping.sockets = {False}
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    assert fake_ping.calls and not any(c["privileged"] for c in fake_ping.calls)
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON


async def test_lock_without_device_id_has_no_sensor(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    entity_registry: er.EntityRegistry,
) -> None:
    hap_cache.add("Encode Plus", FRONT_ID, addresses=(FRONT_ADDRESS,))
    fake_ping.alive = {FRONT_ADDRESS}
    await setup_entry(
        hass, lock_subentry("Front Door", device_id=FRONT_ID), lock_subentry("Side Gate")
    )
    fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    assert hass.states.get(GATE_SENSOR) is None
    assert entity_registry.async_get(GATE_SENSOR) is None
    await _to(hass, freezer, 90)
    assert fake_ping.addresses() == [FRONT_ADDRESS]


async def test_the_sensor(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """Its id, name, class, device, unique id and attributes; not restored."""
    entry, _ = await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    subentry_id = next(
        sid for sid, sub in entry.subentries.items() if sub.data["key"] == "front_door"
    )
    state = hass.states.get(FRONT_SENSOR)
    assert state.name == "Front Door Lock reachable"
    assert state.attributes["device_class"] == "connectivity"
    assert state.attributes["device_id"] == FRONT_ID
    assert state.attributes["address"] is None
    assert state.attributes["failed_checks"] == 0
    registered = entity_registry.async_get(FRONT_SENSOR)
    assert registered.unique_id == f"{subentry_id}-reachable"
    assert registered.config_subentry_id == subentry_id
    lock_device = entity_registry.async_get(FRONT_LOCK).device_id
    assert registered.device_id == lock_device

    await _to(hass, freezer, 90)
    state = hass.states.get(FRONT_SENSOR)
    assert state.attributes["address"] == FRONT_ADDRESS
    assert state.attributes["instance"] == "Encode Plus"
    assert state.attributes["last_reply"] is not None

    # A reload starts again from unknown.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_SENSOR).state == STATE_UNKNOWN
    assert hass.states.get(FRONT_SENSOR).attributes["address"] is None


async def test_unreachable_lock_refuses_lock_and_unlock(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    hap_cache: HapCache,
    fake_ping: FakePing,
    fake_apple,
) -> None:
    """Home Assistant skips an unavailable entity in a lock or unlock call, so no
    command switch turns on."""
    await _two_locks(hass, hap_cache, fake_ping, fake_apple)
    await _to(hass, freezer, 90)
    fake_ping.alive = {GATE_ADDRESS}
    await _to(hass, freezer, 510)
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE
    for action in ("lock", "unlock"):
        await hass.services.async_call("lock", action, {"entity_id": FRONT_LOCK}, blocking=True)
        await hass.async_block_till_done()
    assert hass.states.get("switch.hkls_front_door_lock").state == STATE_OFF
    assert hass.states.get("switch.hkls_front_door_unlock").state == STATE_OFF
    assert hass.states.get(FRONT_LOCK).state == STATE_UNAVAILABLE
