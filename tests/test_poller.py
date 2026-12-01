"""Requests, answers and the heartbeat."""

from __future__ import annotations

import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant, State
from pytest_homeassistant.common import mock_restore_cache

from .conftest import FakeLock, advance, lock_subentry, setup_entry

FRONT_STATE = "switch.hkls_front_door_state_request"
GATE_STATE = "switch.hkls_side_gate_state_request"
FRONT_BATTERY = "switch.hkls_front_door_battery_request"
GATE_BATTERY = "switch.hkls_side_gate_battery_request"
LINK = "binary_sensor.homekit_lock_sync_link"
LAST_SYNC = "sensor.homekit_lock_sync_last_sync"


async def _two_locks(hass: HomeAssistant) -> None:
    await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))


async def test_first_requests_after_start(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """State for every lock 90 s after start, then battery for each lock after its first
    state answer, one at a time with a 2 s gap after each answer."""
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door", locked=True), FakeLock("side_gate", locked=False))

    await advance(hass, freezer, 89)
    assert apple.requests() == []
    await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE]
    await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE]
    await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE, GATE_STATE]
    await advance(hass, freezer, 10)
    assert apple.requests() == [FRONT_STATE, GATE_STATE, FRONT_BATTERY, GATE_BATTERY]

    assert hass.states.get("lock.front_door_lock").state == "locked"
    assert hass.states.get("lock.side_gate_lock").state == "unlocked"
    assert hass.states.get(LINK).state == "on"
    assert hass.states.get(LAST_SYNC).state != "unknown"
    for request in (FRONT_STATE, GATE_STATE, FRONT_BATTERY, GATE_BATTERY):
        assert hass.states.get(request).state == "off"


async def test_one_request_at_a_time_and_reset_first(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Never two request switches on at once, and before each request the answer dimmer
    goes to 1 % and then off."""
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    await advance(hass, freezer, 100)

    on: set[str] = set()
    last_light: dict[str, list] = {"state": [], "battery": []}
    for entity_id, state, brightness in apple.log:
        if entity_id.startswith("light.hkls_"):
            kind = entity_id.removeprefix("light.hkls_").removesuffix("_answer")
            last_light[kind].append((state, brightness))
        if entity_id.endswith("_request"):
            if state == "on":
                assert not on, f"{entity_id} on while {on} on"
                on.add(entity_id)
                kind = "state" if entity_id.endswith("_state_request") else "battery"
                # 3 of 255 is what HomeKit Bridge shows as 1 %.
                assert last_light[kind][-2:] == [("on", 3), ("off", None)]
            else:
                on.discard(entity_id)
    assert len(apple.requests()) == 4


async def test_timeout_then_quiet_wait(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """An unanswered request is switched off after 30 s, and the next request waits a
    further 30 s, so a late answer is not credited to the next lock."""
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door", reachable=False), FakeLock("side_gate"))

    await advance(hass, freezer, 90)
    assert apple.requests() == [FRONT_STATE]
    await advance(hass, freezer, 29)
    assert hass.states.get(FRONT_STATE).state == "on"
    await advance(hass, freezer, 1)
    assert hass.states.get(FRONT_STATE).state == "off"
    await advance(hass, freezer, 29)
    assert apple.requests() == [FRONT_STATE]
    await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE, GATE_STATE]
    # The other lock answers, so the link is up and the missed lock still available.
    await advance(hass, freezer, 1)
    assert hass.states.get(LINK).state == "on"
    assert hass.states.get("lock.front_door_lock").state != "unavailable"


async def test_late_answer_is_not_credited(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """An answer that comes after the timeout is ignored, not given to the next lock."""
    await _two_locks(hass)
    apple = fake_apple(
        FakeLock("front_door", locked=False, delay=40), FakeLock("side_gate", locked=True)
    )
    await advance(hass, freezer, 90)
    await advance(hass, freezer, 45)
    # The front door's late "not locked" landed during the quiet wait.
    assert hass.states.get("light.hkls_state_answer").attributes["brightness"] == 128
    assert apple.requests() == [FRONT_STATE]
    assert hass.states.get("lock.front_door_lock").state == "unknown"
    assert hass.states.get("lock.side_gate_lock").state == "unknown"
    assert hass.states.get(LINK).state == "unknown"
    await advance(hass, freezer, 15)
    assert apple.requests() == [FRONT_STATE, GATE_STATE]


async def test_write_with_nothing_asked_is_ignored(hass: HomeAssistant) -> None:
    """A brightness written while nothing is asked changes nothing."""
    await _two_locks(hass)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_state_answer", "brightness_pct": 100},
        blocking=True,
    )
    assert hass.states.get("lock.front_door_lock").state == "unknown"
    assert hass.states.get(LAST_SYNC).state == "unknown"
    assert hass.states.get(LINK).state == "unknown"


async def test_answer_dimmer_ignores_off_from_outside(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Turning the dimmer off or to 0 from Apple does nothing, and an answer to the wrong
    dimmer is not taken."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    apple.answering = False
    await advance(hass, freezer, 90)
    assert hass.states.get(FRONT_STATE).state == "on"
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": "light.hkls_state_answer"}, blocking=True
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_state_answer", "brightness": 0},
        blocking=True,
    )
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_battery_answer", "brightness_pct": 100},
        blocking=True,
    )
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_STATE).state == "on"
    assert hass.states.get("lock.front_door_lock").state == "unknown"


@pytest.mark.parametrize(
    ("pct", "expected"),
    [
        (100, "locked"),
        (88, "locked"),
        (87, "unknown"),
        (75, "unknown"),
        (63, "unknown"),
        (62, "unlocked"),
        (50, "unlocked"),
        (38, "unlocked"),
        (37, "jammed"),
        (25, "jammed"),
        (5, "jammed"),
    ],
)
async def test_state_answer_snaps(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, pct: int, expected: str
) -> None:
    """A state answer snaps to the nearest of 100 (locked), 75 (unknown), 50 (unlocked)
    and 25 (jammed). 25 % reaches the dimmer as 64 of 255 and 75 % as 191."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    apple.answer_value_override = pct
    await advance(hass, freezer, 91)
    assert hass.states.get("lock.front_door_lock").state == expected


@pytest.mark.parametrize(
    ("state", "switches"),
    [
        ("locked", ("on", "off", "off")),
        ("unknown", ("off", "off", "on")),
        ("unlocked", ("off", "off", "off")),
        ("jammed", ("off", "on", "off")),
    ],
)
async def test_state_answer_sets_three_switches_at_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    state: str,
    switches: tuple[str, str, str],
) -> None:
    """An answer sets the status, jammed and unknown switches together and writes the
    lock once, with no settling and nothing in between."""
    mock_restore_cache(
        hass,
        [
            State("switch.hkls_front_door_status", "on" if state != "locked" else "off"),
            State("switch.hkls_front_door_jammed", "on" if state == "unknown" else "off"),
            State("switch.hkls_front_door_unknown", "on" if state == "jammed" else "off"),
        ],
    )
    await setup_entry(hass, lock_subentry("Front Door"))
    before = hass.states.get("lock.front_door_lock").state
    assert before != state
    lock = FakeLock("front_door", locked=state == "locked")
    lock.jammed, lock.unknown = state == "jammed", state == "unknown"
    apple = fake_apple(lock)
    await advance(hass, freezer, 90)
    assert [s for eid, s, _ in apple.log if eid == "lock.front_door_lock"] == [state]
    assert (
        hass.states.get("switch.hkls_front_door_status").state,
        hass.states.get("switch.hkls_front_door_jammed").state,
        hass.states.get("switch.hkls_front_door_unknown").state,
    ) == switches


async def test_state_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """After the start, state is asked again every state interval (15 min by default)."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=True))
    await advance(hass, freezer, 100)
    assert apple.requests() == [FRONT_STATE, FRONT_BATTERY]
    apple.locks["front_door"].locked = False
    await advance(hass, freezer, 15 * 60 - 100 - 1, step=30)
    assert apple.requests() == [FRONT_STATE, FRONT_BATTERY]
    assert hass.states.get("lock.front_door_lock").state == "locked"
    await advance(hass, freezer, 5)
    assert apple.requests() == [FRONT_STATE, FRONT_BATTERY, FRONT_STATE]
    # A missed event is corrected by the next request.
    assert hass.states.get("lock.front_door_lock").state == "unlocked"


async def test_state_interval_option(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The state interval is an option."""
    await setup_entry(hass, lock_subentry("Front Door"), options={"state_interval": 5})
    apple = fake_apple(FakeLock("front_door"))
    await advance(hass, freezer, 5 * 60 + 5, step=5)
    assert apple.requests() == [FRONT_STATE, FRONT_BATTERY, FRONT_STATE]


async def test_missed_once_twice_link_down_and_back(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One miss leaves a lock available; two in a row make it unavailable while the other
    lock answers. When every lock has missed twice the link is down and all locks are
    unavailable; one answer brings the link back."""
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door", reachable=False), FakeLock("side_gate"))
    front, gate = "lock.front_door_lock", "lock.side_gate_lock"

    await advance(hass, freezer, 180)  # start round: front missed once
    assert hass.states.get(front).state == "unknown"
    assert hass.states.get(LINK).state == "on"

    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 15 * 60, step=10)  # second round: front missed twice
    assert hass.states.get(front).state == "unavailable"
    assert hass.states.get(gate).state == "locked"
    assert hass.states.get(LINK).state == "on"
    assert "Front Door: 2 state requests in a row not answered" in caplog.text

    # The Apple side stops answering altogether.
    apple.answering = False
    await advance(hass, freezer, 15 * 60, step=10)
    assert hass.states.get(gate).state == "locked"  # missed once
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 15 * 60, step=10)
    assert hass.states.get(LINK).state == "off"
    assert hass.states.get(gate).state == "unavailable"
    assert hass.states.get(front).state == "unavailable"
    assert "link down" in caplog.text

    # Back: the gate answers, the front door still does not.
    apple.answering = True
    await advance(hass, freezer, 15 * 60, step=10)
    assert hass.states.get(LINK).state == "on"
    assert hass.states.get(gate).state == "locked"
    assert hass.states.get(front).state == "unavailable"

    apple.locks["front_door"].reachable = True
    await advance(hass, freezer, 15 * 60, step=10)
    assert hass.states.get(front).state == "locked"


async def test_command_timeout_requests_state_for_that_lock(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """After a command times out, that lock alone is asked for its state."""
    await _two_locks(hass)
    apple = fake_apple(
        FakeLock("front_door", obeys=False, locked=False), FakeLock("side_gate")
    )
    await advance(hass, freezer, 100)
    assert len(apple.requests()) == 4
    await hass.services.async_call(
        "lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True
    )
    await advance(hass, freezer, 21)
    assert apple.requests()[4:] == [FRONT_STATE]
