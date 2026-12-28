"""The lock: status to state, jammed and unknown, settling, commands, the adopted-helper
path and restore."""

from __future__ import annotations

from datetime import timedelta
from itertools import permutations
import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import (
    async_mock_restore_state_shutdown_restart,
    mock_restore_cache,
)

from .conftest import (
    JAMMED,
    LOCKED,
    UNKNOWN,
    UNLOCKED,
    FakeApple,
    FakeLock,
    advance,
    lock_subentry,
    setup_entry,
)

LOCK = "lock.front_door_lock"
STATUS = "switch.hkls_front_door_status"
LOCK_CMD = "switch.hkls_front_door_lock"
UNLOCK_CMD = "switch.hkls_front_door_unlock"
KEY = "light.hkls_front_door_command_key"
# The key's brightness for lock (37 %) and unlock (73 %), and after it is cleared (1 %).
KEY_LOCK, KEY_UNLOCK, KEY_RESET = 94, 186, 3
STATE_REQ = "switch.hkls_front_door_state_request"
JAMMED_SW = "switch.hkls_front_door_jammed"
UNKNOWN_SW = "switch.hkls_front_door_unknown"


async def _switch(hass: HomeAssistant, entity_id: str, on: bool) -> None:
    domain = entity_id.split(".")[0]
    await hass.services.async_call(
        domain, "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def _lock(hass: HomeAssistant, service: str) -> None:
    await hass.services.async_call("lock", service, {"entity_id": LOCK}, blocking=True)
    await hass.async_block_till_done()


def _key_writes(apple: FakeApple, entity_id: str = KEY) -> list[tuple[str, int | None]]:
    """Every state the key was written with, as (state, brightness)."""
    return [(state, brightness) for eid, state, brightness in apple.log if eid == entity_id]


def _states(apple: FakeApple, entity_id: str) -> list[str]:
    return [state for eid, state, _ in apple.log if eid == entity_id]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The integration's warnings and errors."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name.startswith("custom_components.") and r.levelno >= logging.WARNING
    ]


def _state_requests(apple: FakeApple) -> int:
    return apple.requests().count(STATE_REQ)


def _record(hass: HomeAssistant, entity_id: str = LOCK) -> list[str]:
    """Every state entity_id is written with from now on."""
    seen: list[str] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id and (new := event.data["new_state"]):
            seen.append(new.state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    return seen


async def test_status_drives_state(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Status on is locked, off is unlocked, each once the switches have been quiet for a
    second."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    assert hass.states.get(LOCK).state == "unknown"
    await advance(hass, freezer, 1)
    assert hass.states.get(LOCK).state == "locked"
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    assert hass.states.get(LOCK).state == "unlocked"


async def test_lock_confirmed(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Lock reports locking and sets the key; 0.75 s later the command turns on. Once the
    status has come on and the switches have been quiet for a second, locking clears,
    the command goes off and the key is cleared."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False))

    await _lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(KEY).attributes["brightness"] == KEY_LOCK
    await advance(hass, freezer, 0.5, step=0.25, exact=True)
    assert hass.states.get(LOCK_CMD).state == "off"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK_CMD).state == "on"
    assert hass.states.get(STATUS).state == "on"
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locking"
    await advance(hass, freezer, 0.25, exact=True)

    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(KEY).state == "off"
    assert _states(apple, LOCK) == ["locking", "locked"]
    assert _states(apple, LOCK_CMD) == ["on", "off"]
    # The key: set, then through 1 % to off.
    assert _key_writes(apple) == [("on", KEY_LOCK), ("on", KEY_RESET), ("off", None)]
    # It was set before the switch turned on, and cleared when the command ended.
    order = [(eid, state) for eid, state, _ in apple.log if eid in (KEY, LOCK_CMD)]
    assert order == [(KEY, "on"), (LOCK_CMD, "on"), (KEY, "on"), (KEY, "off"), (LOCK_CMD, "off")]
    apple.stop()


async def test_unlock_confirmed(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Unlock mirrors lock."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    await _lock(hass, "unlock")
    assert hass.states.get(KEY).attributes["brightness"] == KEY_UNLOCK
    await advance(hass, freezer, 2)

    assert hass.states.get(LOCK).state == "unlocked"
    assert _states(apple, LOCK) == ["unlocking", "unlocked"]
    assert _states(apple, UNLOCK_CMD) == ["on", "off"]
    assert _key_writes(apple) == [("on", KEY_UNLOCK), ("on", KEY_RESET), ("off", None)]
    apple.stop()


async def test_lock_timeout_asks_for_state(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """On timeout: command off, locking cleared, a warning, and a state request for that
    lock. No retry: a door that locks or unlocks late would be a surprise."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locking"
    await advance(hass, freezer, 19)
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(LOCK_CMD).state == "on"

    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 1)
    assert "Front Door: lock not confirmed within 20 s" in caplog.text
    assert hass.states.get(LOCK).state == "unlocked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert _states(apple, LOCK_CMD) == ["on", "off"]  # no retry
    assert "on" in _states(apple, STATE_REQ)
    apple.stop()


async def test_command_already_in_state_is_confirmed(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Locking a door shown locked still sends the key and the switch, and asks for the
    lock's state. The answer agrees at once, and the command ends 6 s after it began,
    without a warning. The answer coming before the switch turns on does not stop it."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    with caplog.at_level(logging.WARNING):
        await _lock(hass, "lock")
        assert hass.states.get(LOCK).state == "locking"
        assert _state_requests(apple) == 1
        await advance(hass, freezer, 5.75, step=0.25, exact=True)
        assert hass.states.get(LOCK).state == "locking"
        assert hass.states.get(LOCK_CMD).state == "on"
        await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(KEY).state == "off"
    assert _states(apple, LOCK_CMD) == ["on", "off"]
    assert _key_writes(apple) == [("on", KEY_LOCK), ("on", KEY_RESET), ("off", None)]
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 25)
    assert _warnings(caplog) == []
    assert _state_requests(apple) == 1
    apple.stop()


async def test_command_already_in_state_answered_late(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """An answer that agrees after the 6 s ends the command when it comes."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, delay=9))

    await _lock(hass, "unlock")
    await advance(hass, freezer, 8.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "unlocking"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "unlocked"
    assert hass.states.get(UNLOCK_CMD).state == "off"
    apple.stop()


async def test_command_already_in_state_not_answered(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """With no answer, the command ends at its timeout as before, without a warning or
    another request."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))
    apple.answering = False

    await _lock(hass, "lock")
    await advance(hass, freezer, 19.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locking"
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert _warnings(caplog) == []
    assert _state_requests(apple) == 1
    apple.stop()


async def test_command_on_a_stale_state_moves_the_door(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Shown locked, but the door is unlocked: the command locks it. The first answer
    (unlocked, read before the door moved) differs and is asked again; the second says
    locked, and the command ends at 6 s."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False))

    with caplog.at_level(logging.WARNING):
        await _lock(hass, "lock")
        await advance(hass, freezer, 6, step=0.25, exact=True)
    assert apple.locks["front_door"].locked is True
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert _state_requests(apple) == 2
    assert _warnings(caplog) == []
    apple.stop()


async def test_command_on_a_stale_state_that_fails(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Shown locked, but the door is unlocked and does not move: two answers say
    unlocked, the command waits for its timeout, warns and asks again, as any command
    that is not confirmed. Before, it ended quietly, still showing locked."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    await advance(hass, freezer, 19.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(STATUS).state == "off"
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 0.25, exact=True)
    assert "Front Door: lock not confirmed within 20 s; asking for its state" in caplog.text
    assert hass.states.get(LOCK).state == "unlocked"
    apple.stop()


async def test_command_on_a_stale_state_that_jams(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Shown locked, but the door is unlocked and jams: the jam ends the command at
    once, as before."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, jams=True))

    with caplog.at_level(logging.WARNING):
        await _lock(hass, "lock")
        await advance(hass, freezer, 2)
    assert hass.states.get(LOCK).state == "jammed"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert "Front Door: jammed while locking; command ended" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 25)
    assert _warnings(caplog) == []
    assert hass.states.get(LOCK).state == "jammed"
    apple.stop()


async def test_command_replacing_another_waits_as_before(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A command that replaces a pending one is not ended early, even when the lock
    shows its target state: the first may have moved the door already. It asks for
    nothing and ends at its timeout."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    await advance(hass, freezer, 1)
    await _lock(hass, "unlock")
    await advance(hass, freezer, 19.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "unlocking"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "unlocked"
    assert _state_requests(apple) == 0
    apple.stop()


async def test_unlock_while_locking(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A new command replaces the pending one: its switch goes off, the key changes to
    the new command and the other switch turns on 0.75 s after that."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(LOCK_CMD).state == "on"
    await _lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unlocking"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(UNLOCK_CMD).state == "off"
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(UNLOCK_CMD).state == "on"
    assert _key_writes(apple) == [("on", KEY_LOCK), ("on", KEY_UNLOCK)]
    apple.stop()


async def test_unlock_before_the_lock_switch_turned_on(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A command replaced while its key is still on the way never turns its switch on."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    await _lock(hass, "lock")
    await advance(hass, freezer, 0.5, step=0.25, exact=True)
    await _lock(hass, "unlock")
    await advance(hass, freezer, 0.5, step=0.25, exact=True)
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(UNLOCK_CMD).state == "off"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(UNLOCK_CMD).state == "on"
    await advance(hass, freezer, 1)
    assert hass.states.get(LOCK).state == "unlocked"
    assert _states(apple, LOCK_CMD) == []
    assert _key_writes(apple) == [
        ("on", KEY_LOCK),
        ("on", KEY_UNLOCK),
        ("on", KEY_RESET),
        ("off", None),
    ]
    apple.stop()


async def test_timeout_clears_the_key(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """The key is held until the command ends, here by its timeout."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    await advance(hass, freezer, 19)
    assert hass.states.get(KEY).attributes["brightness"] == KEY_LOCK
    await advance(hass, freezer, 1)
    assert hass.states.get(KEY).state == "off"
    assert _key_writes(apple) == [("on", KEY_LOCK), ("on", KEY_RESET), ("off", None)]
    apple.stop()


async def test_command_with_the_rules_of_0_1_0(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """After the update and before the Mac script has run, the Apple rules have no key
    condition. A command works as before."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))
    apple.keyed = False

    await _lock(hass, "unlock")
    await advance(hass, freezer, 2)
    assert hass.states.get(LOCK).state == "unlocked"
    assert apple.locks["front_door"].locked is False
    apple.stop()


async def test_own_command_switch_turned_on_elsewhere_moves_nothing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """One of the lock's own command switches turned on by anything but the lock moves
    no door: the key is at rest, so the Apple rule's condition fails. The switch is
    turned off again, no command starts, and a warning says so."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    with caplog.at_level(logging.WARNING):
        await _switch(hass, UNLOCK_CMD, True)
    assert "Front Door: unlock switch turned on from outside" in caplog.text
    assert hass.states.get(UNLOCK_CMD).state == "off"
    assert _states(apple, UNLOCK_CMD) == ["on", "off"]
    assert hass.states.get(LOCK).state == "locked"
    await advance(hass, freezer, 25)
    assert apple.locks["front_door"].locked is True
    assert _states(apple, LOCK) == []
    assert _key_writes(apple) == []
    apple.stop()


async def test_other_locks_switch_while_a_command_is_pending(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """While one lock's key is set, another lock's command switch turned on from outside
    still moves nothing: each rule checks its own lock's key."""
    await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))
    for status in (STATUS, "switch.hkls_side_gate_status"):
        await _switch(hass, status, True)
    await advance(hass, freezer, 1)
    front = FakeLock("front_door", locked=True, obeys=False)
    apple = FakeApple(hass, front, FakeLock("side_gate", locked=True))

    await _lock(hass, "unlock")
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(UNLOCK_CMD).state == "on"
    assert hass.states.get(KEY).attributes["brightness"] == KEY_UNLOCK
    await _switch(hass, "switch.hkls_side_gate_unlock", True)
    await advance(hass, freezer, 2)
    assert apple.locks["side_gate"].locked is True
    assert hass.states.get("lock.side_gate_lock").state == "locked"
    assert hass.states.get("switch.hkls_side_gate_unlock").state == "off"
    assert hass.states.get("light.hkls_side_gate_command_key").state == "off"
    apple.stop()


async def test_same_switch_from_outside_while_its_key_is_on_the_way(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """The command's own switch turned on from outside before the lock turns it on is
    turned off like any other; the lock still turns it on when the lead time is over."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))
    apple.keyed = False  # the fake cannot tell this turn-on from the lock's own
    apple.locks["front_door"].obeys = False

    await _lock(hass, "unlock")
    with caplog.at_level(logging.WARNING):
        await _switch(hass, UNLOCK_CMD, True)
    assert "unlock switch turned on from outside" in caplog.text
    assert hass.states.get(UNLOCK_CMD).state == "off"
    assert hass.states.get(LOCK).state == "unlocking"
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(UNLOCK_CMD).state == "on"
    apple.stop()


async def test_key_written_from_outside_is_put_back(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Whatever is written to the key from outside, it goes back at once to what it
    should be, through 1 % so HomeKit Bridge sees a change: off at rest, the held value
    during a command."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True, obeys=False))

    async def write(service: str, **data: int) -> None:
        await hass.services.async_call(
            "light", service, {"entity_id": KEY, **data}, blocking=True
        )
        await hass.async_block_till_done()

    # At rest: the unlock value, a plain turn-on (a tap on the tile) and a turn-off.
    for service, data in (("turn_on", {"brightness_pct": 73}), ("turn_on", {}), ("turn_off", {})):
        apple.log.clear()
        await write(service, **data)
        assert _key_writes(apple) == [("on", KEY_RESET), ("off", None)], (service, data)
    # The value alone, with the switch, still moves nothing: the key was already back.
    await write("turn_on", brightness_pct=73)
    apple.locks["front_door"].obeys = True
    await _switch(hass, UNLOCK_CMD, True)
    await advance(hass, freezer, 2)
    assert apple.locks["front_door"].locked is True

    # During a command: back to the held value.
    apple.locks["front_door"].obeys = False
    await _lock(hass, "lock")
    for service, data in (("turn_on", {"brightness_pct": 73}), ("turn_off", {})):
        apple.log.clear()
        await write(service, **data)
        assert _key_writes(apple) == [("on", KEY_RESET), ("on", KEY_LOCK)], (service, data)
    apple.stop()


async def test_key_is_cleared_at_unload_and_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A command pending when the entry unloads leaves no key set, and its switch never
    turns on. After a reload the key is written at rest again, which also corrects
    HomeKit Bridge's copy."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    await _lock(hass, "unlock")
    assert hass.states.get(KEY).attributes["brightness"] == KEY_UNLOCK
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _key_writes(apple)[:3] == [("on", KEY_UNLOCK), ("on", KEY_RESET), ("off", None)]
    await advance(hass, freezer, 2)
    assert _states(apple, UNLOCK_CMD) in ([], ["unavailable"])
    assert apple.locks["front_door"].locked is True

    apple.log.clear()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(KEY).state == "off"
    assert _key_writes(apple)[-2:] == [("on", KEY_RESET), ("off", None)]
    apple.stop()


def test_key_values_reach_apple_as_written() -> None:
    """The key's brightness, converted as HomeKit Bridge does, is the percent the Apple
    rule compares with; and no key value is one the key has at rest (1 % after a clear,
    100 % after a restart)."""
    from custom_components.homekit_lock_sync.command_key import pct_to_brightness
    from custom_components.homekit_lock_sync.const import KEY_VALUES, RESET_BRIGHTNESS

    for pct in KEY_VALUES.values():
        assert round(pct_to_brightness(pct) / 255 * 100) == pct
    assert len(set(KEY_VALUES.values())) == len(KEY_VALUES)
    assert not {round(RESET_BRIGHTNESS / 255 * 100), 100} & set(KEY_VALUES.values())


HELPERS = {
    "input_boolean": {
        "lock_front_door_status": {"name": "Front Door Lock status"},
        "lock_front_door_action_lock": {"name": "Front Door Lock action lock"},
        "lock_front_door_action_unlock": {"name": "Front Door Lock action unlock"},
    }
}
ADOPTED = {
    "status_entity": "input_boolean.lock_front_door_status",
    "lock_entity": "input_boolean.lock_front_door_action_lock",
    "unlock_entity": "input_boolean.lock_front_door_action_unlock",
}


async def test_adopted_helpers(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """With existing helpers the lock reads and drives them instead: the Home app
    automations keep working, and a state answer writes the status helper."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    await setup_entry(hass, lock_subentry("Front Door", **ADOPTED))
    apple = FakeApple(hass, FakeLock("front_door", locked=False))
    apple.use_helpers(
        "front_door",
        ADOPTED["status_entity"],
        ADOPTED["lock_entity"],
        ADOPTED["unlock_entity"],
    )
    assert hass.states.get(LOCK).state == "unlocked"

    await _lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(ADOPTED["status_entity"]).state == "on"
    assert hass.states.get(ADOPTED["lock_entity"]).state == "off"
    assert _states(apple, ADOPTED["lock_entity"]) == ["on", "off"]

    # The Apple side says unlocked; the second answer that says so writes the helper.
    apple.locks["front_door"].locked = False
    await advance(hass, freezer, 90)
    assert hass.states.get(ADOPTED["status_entity"]).state == "on"
    await advance(hass, freezer, 3)
    assert hass.states.get(ADOPTED["status_entity"]).state == "off"
    assert hass.states.get(LOCK).state == "unlocked"

    # The template lock's way still works: turning the helper on directly.
    await _switch(hass, ADOPTED["lock_entity"], True)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(ADOPTED["lock_entity"]).state == "off"
    apple.stop()


async def test_adopted_status_already_in_state(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """With an adopted status helper, an answer that agrees changes no helper, and still
    ends a command whose target state was shown."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    await setup_entry(hass, lock_subentry("Front Door", **ADOPTED))
    await _switch(hass, ADOPTED["status_entity"], True)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))
    apple.use_helpers(
        "front_door", ADOPTED["status_entity"], ADOPTED["lock_entity"], ADOPTED["unlock_entity"]
    )

    await _lock(hass, "lock")
    assert hass.states.get(ADOPTED["lock_entity"]).state == "on"
    await advance(hass, freezer, 5.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locking"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(ADOPTED["lock_entity"]).state == "off"
    apple.stop()


async def test_one_adopted_command_beside_an_own_one(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """With only the lock command adopted, unlock goes through the key and lock does
    not: the helper turns on at once, is still followed when turned on from outside,
    and following it drops a key held for a pending unlock."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    await setup_entry(hass, lock_subentry("Front Door", lock_entity=ADOPTED["lock_entity"]))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True, obeys=False))
    result = await hass.services.async_call(
        "homekit_lock_sync", "apple_rules", {}, blocking=True, return_response=True
    )
    rules = {rule["name"]: rule for rule in result["rules"]}
    assert "zz HKLS Front Door lock command" not in rules
    assert len(rules["zz HKLS Front Door unlock command"]["conditions"]) == 2

    await _lock(hass, "lock")
    assert hass.states.get(ADOPTED["lock_entity"]).state == "on"
    assert hass.states.get(KEY).state == "off"
    await advance(hass, freezer, 20)

    await _lock(hass, "unlock")
    assert hass.states.get(KEY).attributes["brightness"] == KEY_UNLOCK
    await _switch(hass, ADOPTED["lock_entity"], True)
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(KEY).state == "off"
    await advance(hass, freezer, 1)
    assert hass.states.get(UNLOCK_CMD).state == "off"
    apple.stop()


async def test_adopted_status_has_no_jammed_or_unknown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """With an adopted status helper nothing changes: no jammed or unknown switches, a
    status change shows at once (one switch needs no settling), and the state answers
    are read as locked or not locked."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    await setup_entry(hass, lock_subentry("Front Door", **ADOPTED))
    assert hass.states.get(JAMMED_SW) is None
    assert hass.states.get(UNKNOWN_SW) is None

    await _switch(hass, ADOPTED["status_entity"], True)
    assert hass.states.get(LOCK).state == "locked"

    apple = fake_apple(FakeLock("front_door", locked=True))
    apple.use_helpers(
        "front_door", ADOPTED["status_entity"], ADOPTED["lock_entity"], ADOPTED["unlock_entity"]
    )
    # Its rules never answer 25 or 75; if one came, it would read as not locked.
    apple.answer_value_override = 25
    await advance(hass, freezer, 93)
    assert hass.states.get(ADOPTED["status_entity"]).state == "off"
    assert hass.states.get(LOCK).state == "unlocked"

    # A jam reaches it only as the Home app automation's "status off".
    apple.answer_value_override = None
    apple.report("front_door", JAMMED)
    await hass.async_block_till_done()
    assert hass.states.get(LOCK).state == "unlocked"


async def test_adopted_command_left_on_is_turned_off(hass: HomeAssistant) -> None:
    """An adopted command helper that comes back on after a restart is turned off."""
    config = {
        "input_boolean": {
            **HELPERS["input_boolean"],
            "lock_front_door_action_lock": {
                "name": "Front Door Lock action lock",
                "initial": True,
            },
        }
    }
    await async_setup_component(hass, "input_boolean", config)
    assert hass.states.get(ADOPTED["lock_entity"]).state == "on"
    await setup_entry(hass, lock_subentry("Front Door", **ADOPTED))
    assert hass.states.get(ADOPTED["lock_entity"]).state == "off"


async def test_restore_from_cache(hass: HomeAssistant) -> None:
    """Status is restored; a command or request switch never comes back on."""
    mock_restore_cache(
        hass,
        [
            State(STATUS, "on"),
            State(LOCK_CMD, "on"),
            State(STATE_REQ, "on"),
        ],
    )
    await setup_entry(hass, lock_subentry("Front Door"))
    assert hass.states.get(STATUS).state == "on"
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(STATE_REQ).state == "off"


async def test_restored_state_without_unknown(hass: HomeAssistant) -> None:
    """At a start or a reload the lock goes straight to its restored state, never through
    unknown, which an automation on "to: unlocked" would take for the door unlocking."""
    seen: list[str] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == LOCK and (new := event.data["new_state"]):
            seen.append(new.state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    mock_restore_cache(hass, [State(STATUS, "off")])
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    assert seen == ["unlocked"]

    seen.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert "unknown" not in seen
    assert seen[-1] == "unlocked"


async def test_restore_across_restart(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Status, battery, its answer time and the last sync survive a restart, and the
    lock shows the restored state before the first sync."""
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    apple = FakeApple(hass, FakeLock("front_door", locked=True, battery=57))
    await advance(hass, freezer, 110)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get("sensor.front_door_lock_battery").state == "60"
    last_sync = hass.states.get("sensor.homekit_lock_sync_last_sync").state
    apple.stop()

    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await advance(hass, freezer, 60)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(LOCK).state == "locked"
    battery = hass.states.get("sensor.front_door_lock_battery")
    assert battery.state == "60"
    assert battery.attributes["range"] == "51–60"
    assert dt_util.parse_datetime(battery.attributes["answered_at"]) < dt_util.utcnow() - timedelta(
        seconds=59
    )
    assert hass.states.get("sensor.homekit_lock_sync_last_sync").state == last_sync
    assert hass.states.get("binary_sensor.homekit_lock_sync_link").state == "unknown"


# --- Jammed and unknown ---------------------------------------------------------------


async def test_jammed_and_unknown_switches(hass: HomeAssistant) -> None:
    """A lock with its own status also gets a jammed and an unknown switch, which start
    off (not unknown) when nothing is restored."""
    await setup_entry(hass, lock_subentry("Front Door"))
    assert hass.states.get(JAMMED_SW).name == "Front Door Lock jammed"
    assert hass.states.get(UNKNOWN_SW).name == "Front Door Lock unknown"
    assert hass.states.get(JAMMED_SW).state == "off"
    assert hass.states.get(UNKNOWN_SW).state == "off"


async def test_state_order(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Jammed comes first, then locking or unlocking, then unknown, then the status."""
    await setup_entry(hass, lock_subentry("Front Door"))

    async def write(entity_id: str, on: bool) -> str:
        await _switch(hass, entity_id, on)
        await advance(hass, freezer, 1)
        return hass.states.get(LOCK).state

    assert await write(STATUS, True) == "locked"
    assert await write(UNKNOWN_SW, True) == "unknown"
    assert await write(JAMMED_SW, True) == "jammed"
    # A command given while jammed: still jammed. Nothing answers in this test.
    await _lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "jammed"
    assert await write(JAMMED_SW, False) == "unlocking"
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 20)
    assert "unlock not confirmed" in caplog.text
    assert hass.states.get(LOCK).state == "unknown"
    assert await write(UNKNOWN_SW, False) == "locked"


@pytest.mark.parametrize(
    ("cache", "expected"),
    [
        ({STATUS: "off", JAMMED_SW: "on"}, "jammed"),
        ({STATUS: "on", UNKNOWN_SW: "on"}, "unknown"),
        ({STATUS: "on", JAMMED_SW: "off", UNKNOWN_SW: "off"}, "locked"),
    ],
)
async def test_jammed_and_unknown_restored_early(
    hass: HomeAssistant, cache: dict[str, str], expected: str
) -> None:
    """The jammed and unknown switches are restored before any entity is added, like the
    status, so the lock goes straight to its restored state."""
    seen = _record(hass)
    mock_restore_cache(hass, [State(entity_id, state) for entity_id, state in cache.items()])
    await setup_entry(hass, lock_subentry("Front Door"))
    assert seen == [expected]
    for entity_id, state in cache.items():
        assert hass.states.get(entity_id).state == state


@pytest.mark.parametrize(("old", "new"), list(permutations((LOCKED, UNLOCKED, JAMMED, UNKNOWN), 2)))
async def test_settling_in_every_order(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, old: str, new: str
) -> None:
    """A report's three writes arrive one at a time in any order; the lock goes from the
    old state straight to the new one and never shows a state in between."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    seen = _record(hass)
    for order in permutations((0, 1, 2)):
        apple.order, apple.gap = (0, 1, 2), 0
        apple.report("front_door", old)
        await advance(hass, freezer, 1.5, step=0.25, exact=True)
        assert hass.states.get(LOCK).state == old
        seen.clear()
        apple.order, apple.gap = order, 0.25
        apple.report("front_door", new)
        await advance(hass, freezer, 2, step=0.25, exact=True)
        assert seen == [new], order


async def test_settling_waits_for_the_last_write(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Each change restarts the quiet second; a write that changes nothing does not."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    apple.report("front_door", LOCKED)
    await advance(hass, freezer, 1)
    # Locked to jammed: status off at 0 s, jammed on at 0.5 s, unknown off (no change)
    # at 1 s; shown at 1.5 s, a second after the last change.
    apple.order, apple.gap = (0, 1, 2), 0.5
    apple.report("front_door", JAMMED)
    await advance(hass, freezer, 1.25, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locked"
    await advance(hass, freezer, 0.25, exact=True)
    assert hass.states.get(LOCK).state == "jammed"


async def test_jam_ends_command_at_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """A jam during a command ends it at once with a warning: the command switch goes off
    and no state request follows, since the jam is the answer. Unlocking normally then
    clears it."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, jams=True))

    with caplog.at_level(logging.WARNING):
        await _lock(hass, "lock")
        assert hass.states.get(LOCK).state == "locking"
        await advance(hass, freezer, 2)
    assert hass.states.get(LOCK).state == "jammed"
    assert hass.states.get(JAMMED_SW).state == "on"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert "Front Door: jammed while locking; command ended" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 25)
    assert "not confirmed" not in caplog.text
    assert "on" not in _states(apple, STATE_REQ)
    assert _states(apple, LOCK) == ["locking", "jammed"]

    await _lock(hass, "unlock")
    await advance(hass, freezer, 2)
    assert hass.states.get(LOCK).state == "unlocked"
    assert hass.states.get(JAMMED_SW).state == "off"
    assert hass.states.get(UNLOCK_CMD).state == "off"
    apple.stop()


async def test_unknown_does_not_end_command(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """An unknown report during a command leaves it to the timeout, as today; the state
    request after the timeout then shows unknown."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    with caplog.at_level(logging.INFO):
        apple.report("front_door", UNKNOWN)
        await advance(hass, freezer, 1)
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(LOCK_CMD).state == "on"
    assert "Front Door: unknown" in caplog.text

    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 19)
    assert "Front Door: lock not confirmed within 20 s" in caplog.text
    assert "on" in _states(apple, STATE_REQ)
    assert hass.states.get(LOCK).state == "unknown"
    assert hass.states.get(UNKNOWN_SW).state == "on"
    apple.stop()


async def test_jam_and_unknown_are_logged(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Turning jammed logs a warning, turning unknown an info line."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = FakeApple(hass, FakeLock("front_door"))
    with caplog.at_level(logging.INFO):
        apple.report("front_door", JAMMED)
        await advance(hass, freezer, 1)
        apple.report("front_door", UNKNOWN)
        await advance(hass, freezer, 1)
    jammed = [r for r in caplog.records if r.getMessage() == "Front Door: jammed"]
    unknown = [r for r in caplog.records if r.getMessage() == "Front Door: unknown"]
    assert [r.levelno for r in jammed] == [logging.WARNING]
    assert [r.levelno for r in unknown] == [logging.INFO]
    apple.stop()
