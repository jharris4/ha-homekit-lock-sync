"""Requests, answers and the heartbeat, and what keeps an answer credited to the wrong
lock from showing a false state."""

from __future__ import annotations

import logging

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from pytest_homeassistant.common import mock_restore_cache

from custom_components.homekit_lock_sync.const import BATTERY_BANDS, AppleState
from custom_components.homekit_lock_sync.hub import (
    battery_answer,
    brightness_to_pct,
    state_answer,
)

from .conftest import LOCKED, FakeLock, advance, lock_subentry, setup_entry

FRONT_STATE = "switch.hkls_front_door_state_request"
GATE_STATE = "switch.hkls_side_gate_state_request"
FRONT_BATTERY = "switch.hkls_front_door_battery_request"
GATE_BATTERY = "switch.hkls_side_gate_battery_request"
LINK = "binary_sensor.homekit_lock_sync_link"
LAST_SYNC = "sensor.homekit_lock_sync_last_sync"
FRONT, GATE = "lock.front_door_lock", "lock.side_gate_lock"
FRONT_STATUS = "switch.hkls_front_door_status"
GATE_STATUS = "switch.hkls_side_gate_status"
ANSWER = "light.hkls_state_answer"


def _known(hass: HomeAssistant, front: bool | None = None, gate: bool | None = None) -> None:
    """The status the locks restore at the start (True is locked). A lock that starts
    with a status takes an answer that agrees with it at once; one that starts with
    none needs two answers."""
    mock_restore_cache(
        hass,
        [
            State(status, "on" if locked else "off")
            for status, locked in ((FRONT_STATUS, front), (GATE_STATUS, gate))
            if locked is not None
        ],
    )


async def _two_locks(hass: HomeAssistant) -> None:
    await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))


def _record(hass: HomeAssistant, entity_id: str) -> list[str]:
    """Every state entity_id is written with from now on."""
    seen: list[str] = []

    @callback
    def record(event: Event[EventStateChangedData]) -> None:
        if event.data["entity_id"] == entity_id and (new := event.data["new_state"]):
            seen.append(new.state)

    hass.bus.async_listen(EVENT_STATE_CHANGED, record)
    return seen


def _warnings(caplog: pytest.LogCaptureFixture, text: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and text in r.getMessage()
    ]


async def _write_answer(hass: HomeAssistant, pct: int, light: str = ANSWER) -> None:
    """Write a brightness to an answer dimmer, as HomeKit Bridge does for Apple."""
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light, "brightness_pct": pct}, blocking=True
    )
    await hass.async_block_till_done()


async def test_first_requests_after_start(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """State for every lock 90 s after start, then battery for each lock after its first
    state answer, one at a time with a 2 s gap after each answer. A first battery answer
    needs a second one, and battery requests are 15 s apart."""
    _known(hass, front=True, gate=False)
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
    assert apple.requests() == [FRONT_STATE, GATE_STATE, FRONT_BATTERY]
    await advance(hass, freezer, 45)
    assert apple.requests() == [
        FRONT_STATE,
        GATE_STATE,
        FRONT_BATTERY,
        FRONT_BATTERY,
        GATE_BATTERY,
        GATE_BATTERY,
    ]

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
    _known(hass, front=True, gate=True)
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    await advance(hass, freezer, 150)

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
    assert len(apple.requests()) == 6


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


async def test_write_with_nothing_asked_is_ignored(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A brightness written while nothing is asked changes nothing, and a warning says
    so."""
    await _two_locks(hass)
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_state_answer", "brightness_pct": 100},
        blocking=True,
    )
    assert _warnings(caplog, "Ignoring state answer 100 %: nothing asked") != []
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


def test_only_the_answer_values_are_answers() -> None:
    """Of every brightness Apple can write (1 to 100 %), only 100, 75, 50 and 25 are
    state answers and only the tens are battery answers. Home Assistant turns the
    percent into 0-255 (25 % is 64 of 255, 75 % is 191) and the hub turns it back."""
    states = {100: "locked", 75: "unknown", 50: "unlocked", 25: "jammed"}
    for pct in range(1, 101):
        back = brightness_to_pct(round(255 * pct / 100))
        state = state_answer(back)
        assert state == states.get(pct), pct
        assert state is None or isinstance(state, AppleState)
        assert battery_answer(back) == (pct if pct in BATTERY_BANDS else None), pct


@pytest.mark.parametrize(
    ("pct", "expected"), [(100, "locked"), (75, "unknown"), (50, "unlocked"), (25, "jammed")]
)
async def test_state_answer_values(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, pct: int, expected: str
) -> None:
    """100 is locked, 75 unknown, 50 unlocked and 25 jammed."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    apple.answer_value_override = pct
    await advance(hass, freezer, 93)
    assert hass.states.get("lock.front_door_lock").state == expected


@pytest.mark.parametrize("pct", [99, 90, 87, 60, 51, 49, 26, 5])
async def test_brightness_that_is_no_answer_value_is_ignored(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
    pct: int,
) -> None:
    """While a request waits, a brightness that is no answer value (the dimmer's tile
    dragged in the Home app, say) is not an answer: a warning, the request keeps
    waiting, and the answer that follows is taken."""
    _known(hass, front=False)
    await setup_entry(hass, lock_subentry("Front Door"))
    fake_apple(FakeLock("front_door", locked=False, delay=5))
    seen = _record(hass, FRONT)
    await advance(hass, freezer, 91)
    await _write_answer(hass, pct)
    assert _warnings(caplog, f"Ignoring state answer {pct} % while asking Front Door") != []
    assert hass.states.get(FRONT_STATE).state == "on"
    assert hass.states.get(LAST_SYNC).state == "unknown"
    await advance(hass, freezer, 4)
    assert hass.states.get(FRONT_STATE).state == "off"
    assert hass.states.get(LAST_SYNC).state != "unknown"
    assert hass.states.get(FRONT).state == "unlocked"
    assert set(seen) <= {"unlocked"}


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
    """An answer that is taken (here the second one that says the same) sets the status,
    jammed and unknown switches together and writes the lock once, with no settling
    and nothing in between."""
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
    await advance(hass, freezer, 93)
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
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=True))
    await advance(hass, freezer, 110)
    start = [FRONT_STATE, FRONT_BATTERY, FRONT_BATTERY]
    assert apple.requests() == start
    apple.locks["front_door"].locked = False
    await advance(hass, freezer, 15 * 60 - 110 - 1, step=30)
    assert apple.requests() == start
    assert hass.states.get("lock.front_door_lock").state == "locked"
    await advance(hass, freezer, 5)
    # A missed event is corrected at the next round, once a second answer says the same.
    assert apple.requests() == [*start, FRONT_STATE, FRONT_STATE]
    assert hass.states.get("lock.front_door_lock").state == "unlocked"


async def test_state_interval_option(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The state interval is an option."""
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"), options={"state_interval": 5})
    apple = fake_apple(FakeLock("front_door"))
    await advance(hass, freezer, 5 * 60 + 5, step=5)
    assert apple.requests() == [FRONT_STATE, FRONT_BATTERY, FRONT_BATTERY, FRONT_STATE]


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
    _known(hass, front=False, gate=True)
    await _two_locks(hass)
    apple = fake_apple(
        FakeLock("front_door", obeys=False, locked=False), FakeLock("side_gate")
    )
    await advance(hass, freezer, 150)
    assert len(apple.requests()) == 6
    await hass.services.async_call(
        "lock", "lock", {"entity_id": "lock.front_door_lock"}, blocking=True
    )
    await advance(hass, freezer, 21)
    assert apple.requests()[6:] == [FRONT_STATE]


# --- A second answer before a change ------------------------------------------------------


async def test_first_start_asks_each_lock_twice(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """A lock that starts with no status shows nothing an answer could agree with, so
    its first answer needs a second one."""
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door", locked=True), FakeLock("side_gate", locked=False))
    await advance(hass, freezer, 91)
    assert hass.states.get(FRONT).state == "unknown"
    await advance(hass, freezer, 11)
    assert apple.requests() == [
        FRONT_STATE,
        FRONT_STATE,
        GATE_STATE,
        GATE_STATE,
        FRONT_BATTERY,
    ]
    assert hass.states.get(FRONT).state == "locked"
    assert hass.states.get(GATE).state == "unlocked"


async def test_differing_answer_needs_a_second_one(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An answer that differs from what the lock shows changes nothing by itself. The
    lock is asked again after the 2 s pause, and the second answer that says the same is
    taken. The first one still counts for the link."""
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=False))
    with caplog.at_level(logging.INFO):
        await advance(hass, freezer, 91)
    assert apple.requests() == [FRONT_STATE]
    assert hass.states.get(FRONT).state == "locked"
    assert hass.states.get(FRONT_STATUS).state == "on"
    assert hass.states.get(LINK).state == "on"
    assert "Front Door: state answer unlocked differs from what the lock shows" in caplog.text
    await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE, FRONT_STATE]
    assert hass.states.get(FRONT).state == "unlocked"
    assert hass.states.get(FRONT_STATUS).state == "off"
    # The battery follows the first answer that was taken.
    await advance(hass, freezer, 2)
    assert apple.requests() == [FRONT_STATE, FRONT_STATE, FRONT_BATTERY]


async def test_answer_value_written_by_something_else_is_not_shown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """100 % is both "locked" and the top of the dimmer's slider. Written while an
    unlocked door is asked, it is credited as an answer, but the lock's own answers do
    not say the same, so the door never shows locked."""
    _known(hass, front=False)
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=False, delay=5))
    seen = _record(hass, FRONT)
    await advance(hass, freezer, 91)
    await _write_answer(hass, 100)
    assert hass.states.get(FRONT).state == "unlocked"
    await advance(hass, freezer, 30)
    assert apple.requests()[:2] == [FRONT_STATE, FRONT_STATE]
    assert hass.states.get(FRONT).state == "unlocked"
    assert "locked" not in seen


async def test_late_answer_for_one_lock_is_not_shown_on_the_next(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The front door (locked) answers 61 s late: after its timeout and the quiet wait,
    1 s into the gate's request. It is credited to the gate, which is unlocked. The
    gate's own answers do not say the same, and the gate never shows locked."""
    await _two_locks(hass)
    fake_apple(
        FakeLock("front_door", locked=True, delay=61),
        FakeLock("side_gate", locked=False, delay=3),
    )
    seen = _record(hass, GATE)
    await advance(hass, freezer, 151)  # the front door's answer, 1 s after the gate was asked
    assert hass.states.get(GATE).state == "unknown"
    await advance(hass, freezer, 20)
    assert hass.states.get(GATE).state == "unlocked"
    assert "locked" not in seen


async def test_second_rule_set_answering_late_is_not_shown_on_the_next_lock(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Two rule sets answer every request (a leftover set after a rename), the second
    one 3.5 s after the request and the first after 1 s. The front door's second
    "locked" lands 0.5 s into the gate's request, before the gate's own answer. The
    gate is unlocked and never shows locked."""
    await _two_locks(hass)
    fake_apple(
        FakeLock("front_door", locked=True, delay=1),
        FakeLock("side_gate", locked=False, delay=1),
    )
    fake_apple(
        FakeLock("front_door", locked=True, delay=3.5),
        FakeLock("side_gate", locked=False, delay=3.5),
    )
    seen = _record(hass, GATE)
    await advance(hass, freezer, 90)
    await advance(hass, freezer, 60, step=0.5, exact=True)
    assert hass.states.get(FRONT).state == "locked"
    assert hass.states.get(GATE).state == "unlocked"
    assert "locked" not in seen


@pytest.mark.parametrize("report_at", [1.5, 2.5])
async def test_answer_read_before_a_change_does_not_override_its_report(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, report_at: float
) -> None:
    """A locked door is asked, and its answer (locked) is on its way for 3 s. Meanwhile
    the door is unlocked and the report arrives: 1.5 s before the answer, so it shows
    already, or 0.5 s before, so it is still settling. Either way the answer does not
    put "locked" back: the lock is asked again and says unlocked."""
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=True, delay=3))
    await advance(hass, freezer, 90)
    assert hass.states.get(FRONT).state == "locked"
    await advance(hass, freezer, report_at, step=0.5, exact=True)
    apple.report("front_door", "unlocked")
    await hass.async_block_till_done()
    seen = _record(hass, FRONT)
    await advance(hass, freezer, 20, step=0.5, exact=True)
    assert apple.requests()[:2] == [FRONT_STATE, FRONT_STATE]
    assert hass.states.get(FRONT).state == "unlocked"
    assert hass.states.get(FRONT_STATUS).state == "off"
    assert "locked" not in seen


async def test_report_in_between_starts_over(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """A report between a differing answer and its second one settles what the lock
    shows, and the kept answer is dropped: a later answer that says the same again
    needs a second one of its own."""
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"))
    front = FakeLock("front_door", locked=False)
    apple = fake_apple(front)
    await advance(hass, freezer, 90)  # "unlocked", kept
    assert hass.states.get(FRONT).state == "locked"
    apple.report("front_door", LOCKED)
    await advance(hass, freezer, 10)  # the report settles; the second answer says locked
    assert hass.states.get(FRONT).state == "locked"
    assert apple.requests().count(FRONT_STATE) == 2

    front.locked = False  # with no report
    await advance(hass, freezer, 15 * 60 - 100 + 1, step=30)
    assert apple.requests().count(FRONT_STATE) == 3
    assert hass.states.get(FRONT).state == "locked"
    await advance(hass, freezer, 3)
    assert apple.requests().count(FRONT_STATE) == 4
    assert hass.states.get(FRONT).state == "unlocked"


async def test_second_answer_missed_asks_again_then_unavailable(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The second answer does not come. What the lock shows is in doubt, so it is asked
    again after the 30 s quiet wait, not at the next round, and a second miss makes it
    unavailable: 90 s after the second request. When it answers again and says what the
    kept answer said, that is taken at once."""
    _known(hass, front=True, gate=True)
    await _two_locks(hass)
    front = FakeLock("front_door", locked=False)
    apple = fake_apple(front, FakeLock("side_gate", locked=True))
    await advance(hass, freezer, 90)  # "unlocked", kept
    front.reachable = False
    seen = _record(hass, FRONT)
    await advance(hass, freezer, 2)  # asked again at 92
    assert apple.requests() == [FRONT_STATE, FRONT_STATE]
    await advance(hass, freezer, 31)  # missed at 122
    assert hass.states.get(FRONT).state == "locked"
    assert apple.requests() == [FRONT_STATE, FRONT_STATE]
    await advance(hass, freezer, 29)  # quiet until 152, then the same lock first
    assert apple.requests() == [FRONT_STATE, FRONT_STATE, FRONT_STATE]
    await advance(hass, freezer, 29)
    assert hass.states.get(FRONT).state == "locked"
    with caplog.at_level(logging.WARNING):
        await advance(hass, freezer, 1)  # missed at 182
    assert hass.states.get(FRONT).state == "unavailable"
    assert "Front Door: 2 state requests in a row not answered" in caplog.text
    # No third request in a row: the other lock is next, and the link stays up.
    await advance(hass, freezer, 60)
    assert apple.requests()[3:5] == [GATE_STATE, GATE_BATTERY]
    assert hass.states.get(LINK).state == "on"

    front.reachable = True
    asked = len(apple.requests())
    await advance(hass, freezer, 15 * 60 - 242 + 1, step=30)
    assert apple.requests()[asked:] == [FRONT_STATE]
    assert hass.states.get(FRONT).state == "unlocked"
    assert seen == ["unavailable", "unlocked"]


async def test_differing_answer_does_not_end_a_run_of_misses(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """A lock that went unavailable and answers again with a state it did not show stays
    unavailable until the second answer: it does not come back showing the old state."""
    _known(hass, front=True, gate=True)
    await _two_locks(hass)
    front = FakeLock("front_door", locked=False, reachable=False)
    fake_apple(front, FakeLock("side_gate", locked=True))
    await advance(hass, freezer, 180)
    await advance(hass, freezer, 15 * 60, step=10)
    assert hass.states.get(FRONT).state == "unavailable"
    seen = _record(hass, FRONT)
    front.reachable = True
    await advance(hass, freezer, 15 * 60 - 180 + 1, step=10)  # the third round, at 1800
    assert hass.states.get(FRONT).state == "unavailable"
    await advance(hass, freezer, 3)
    assert hass.states.get(FRONT).state == "unlocked"
    assert "locked" not in seen


async def test_answers_that_keep_differing_wait_for_the_next_round(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Answers that differ from what the lock shows and from each other, time after
    time: the lock is asked again at once three times in a row, then left until the
    next round with a warning. It shows its old state throughout."""
    _known(hass, front=True)
    await setup_entry(hass, lock_subentry("Front Door"))
    front = FakeLock("front_door", locked=False)
    apple = fake_apple(front)
    seen = _record(hass, FRONT)
    await advance(hass, freezer, 89)
    for _ in range(4):  # unlocked, jammed, unlocked, jammed
        await advance(hass, freezer, 1)
        front.jammed = not front.jammed
        await advance(hass, freezer, 1)
    assert apple.requests() == [FRONT_STATE] * 4
    assert _warnings(caplog, "Front Door: state answers still differ after asking 4 times") != []
    await advance(hass, freezer, 60)
    assert apple.requests() == [FRONT_STATE] * 4
    assert seen == []
    assert hass.states.get(FRONT).state == "locked"

    # The next round starts with three more.
    front.jammed = False
    await advance(hass, freezer, 15 * 60 - 157 - 1, step=30)
    await advance(hass, freezer, 6)
    assert apple.requests()[4:] == [FRONT_STATE, FRONT_STATE, FRONT_BATTERY]
    assert hass.states.get(FRONT).state == "unlocked"


# --- A request switch turned on from outside ----------------------------------------------


async def test_request_switch_turned_on_from_outside_while_idle(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A request switch turned on by anything but the poller is turned off again with a
    warning. The Apple side may answer all the same; with nothing asked that answer is
    dropped, with a warning of its own."""
    _known(hass, front=True, gate=False)
    await _two_locks(hass)
    apple = fake_apple(FakeLock("front_door", locked=True), FakeLock("side_gate", locked=False))
    await advance(hass, freezer, 150)
    asked = len(apple.requests())
    for request, kind in ((FRONT_STATE, "state"), (FRONT_BATTERY, "battery")):
        await hass.services.async_call(
            "switch", "turn_on", {"entity_id": request}, blocking=True
        )
        await hass.async_block_till_done()
        assert hass.states.get(request).state == "off"
        assert (
            _warnings(caplog, f"Front Door: {kind} request switch turned on from outside") != []
        )
        assert _warnings(caplog, f"Ignoring {kind} answer 100 %: nothing asked") != []
    # The fake Apple side saw both switches on; the poller asked nothing.
    assert apple.requests()[asked:] == [FRONT_STATE, FRONT_BATTERY]
    await advance(hass, freezer, 60)
    assert len(apple.requests()) == asked + 2
    assert hass.states.get(GATE).state == "unlocked"


async def test_request_switch_turned_on_from_outside_while_another_lock_is_asked(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """While the gate (unlocked) is asked, the front door's state request is turned on
    from outside and the Apple side answers for the front door (locked). The switch is
    turned off again; the answer is credited to the gate, whose own answers do not say
    the same, so the gate never shows locked."""
    _known(hass, front=True, gate=False)
    await _two_locks(hass)
    fake_apple(FakeLock("front_door", locked=True), FakeLock("side_gate", locked=False, delay=5))
    seen = _record(hass, GATE)
    await advance(hass, freezer, 93)  # front answered at 90, gate asked at 92
    assert hass.states.get(GATE_STATE).state == "on"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": FRONT_STATE}, blocking=True
    )
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_STATE).state == "off"
    assert _warnings(caplog, "Front Door: state request switch turned on from outside") != []
    assert hass.states.get(GATE).state == "unlocked"
    await advance(hass, freezer, 30)
    assert hass.states.get(GATE).state == "unlocked"
    assert "locked" not in seen
