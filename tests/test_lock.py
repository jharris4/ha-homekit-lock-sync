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


def _states(apple: FakeApple, entity_id: str) -> list[str]:
    return [state for eid, state, _ in apple.log if eid == entity_id]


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
    """Lock reports locking and turns the command on; once the status has come on and the
    switches have been quiet for a second, locking clears and the command goes off."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False))

    await _lock(hass, "lock")
    assert hass.states.get(STATUS).state == "on"
    assert hass.states.get(LOCK).state == "locking"
    assert hass.states.get(LOCK_CMD).state == "on"
    await advance(hass, freezer, 0.75, step=0.25, exact=True)
    assert hass.states.get(LOCK).state == "locking"
    await advance(hass, freezer, 0.25, exact=True)

    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert _states(apple, LOCK) == ["locking", "locked"]
    assert _states(apple, LOCK_CMD) == ["on", "off"]
    apple.stop()


async def test_unlock_confirmed(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Unlock mirrors lock."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    await _lock(hass, "unlock")
    await advance(hass, freezer, 1)

    assert hass.states.get(LOCK).state == "unlocked"
    assert _states(apple, LOCK) == ["unlocking", "unlocked"]
    assert _states(apple, UNLOCK_CMD) == ["on", "off"]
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


async def test_command_already_in_state_is_quiet(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, caplog: pytest.LogCaptureFixture
) -> None:
    """Locking a locked door changes no status; the timeout ends it without a warning."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, True)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=True))

    await _lock(hass, "lock")
    assert hass.states.get(LOCK).state == "locking"
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 20)
    assert "not confirmed" not in caplog.text
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert "on" not in _states(apple, STATE_REQ)
    apple.stop()


async def test_unlock_while_locking(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """A new command replaces the pending one: its switch goes off, the other on."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _lock(hass, "lock")
    await _lock(hass, "unlock")
    assert hass.states.get(LOCK).state == "unlocking"
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(UNLOCK_CMD).state == "on"
    apple.stop()


async def test_lock_command_turned_on_elsewhere(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A command switch turned on by something else is followed and reset too."""
    await setup_entry(hass, lock_subentry("Front Door"))
    await _switch(hass, STATUS, False)
    await advance(hass, freezer, 1)
    apple = FakeApple(hass, FakeLock("front_door", locked=False, obeys=False))

    await _switch(hass, LOCK_CMD, True)
    assert hass.states.get(LOCK).state == "locking"
    await advance(hass, freezer, 20)
    assert hass.states.get(LOCK_CMD).state == "off"
    assert hass.states.get(LOCK).state == "unlocked"
    apple.stop()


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

    # The Apple side says unlocked; the answer writes the helper.
    apple.locks["front_door"].locked = False
    await advance(hass, freezer, 90)
    assert hass.states.get(ADOPTED["status_entity"]).state == "off"
    assert hass.states.get(LOCK).state == "unlocked"

    # The template lock's way still works: turning the helper on directly.
    await _switch(hass, ADOPTED["lock_entity"], True)
    assert hass.states.get(LOCK).state == "locked"
    assert hass.states.get(ADOPTED["lock_entity"]).state == "off"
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
    await advance(hass, freezer, 91)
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
    await advance(hass, freezer, 95)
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
        await advance(hass, freezer, 1)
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
    await advance(hass, freezer, 1)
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
