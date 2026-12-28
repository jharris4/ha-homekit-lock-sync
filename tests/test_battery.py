"""Battery bands: the answer values, ranges, the interval and staleness, and what keeps
an answer credited to the wrong lock from showing."""

from __future__ import annotations

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant

from custom_components.homekit_lock_sync.const import RequestKind

from .conftest import FakeApple, FakeLock, advance, lock_subentry, setup_entry

BATTERY = "sensor.front_door_lock_battery"
BATTERY_REQ = "switch.hkls_front_door_battery_request"
STATE_REQ = "switch.hkls_front_door_state_request"
GATE_REQ = "switch.hkls_side_gate_battery_request"
SHED_REQ = "switch.hkls_shed_battery_request"
INTERVAL = 6 * 3600


@pytest.mark.parametrize(
    ("level", "state", "band_range"),
    [
        (100, "100", "91–100"),
        (91, "100", "91–100"),
        (90, "90", "81–90"),
        (57, "60", "51–60"),
        (11, "20", "11–20"),
        (10, "10", "0–10"),
        (0, "10", "0–10"),
    ],
)
async def test_bands(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    level: int,
    state: str,
    band_range: str,
) -> None:
    """The sensor shows the top of the band, with the range as an attribute."""
    await setup_entry(hass, lock_subentry("Front Door"))
    fake_apple(FakeLock("front_door", battery=level))
    await advance(hass, freezer, 110)
    battery = hass.states.get(BATTERY)
    assert battery.state == state
    assert battery.attributes["range"] == band_range
    assert battery.attributes["device_class"] == "battery"
    assert battery.attributes["unit_of_measurement"] == "%"
    assert battery.attributes["answered_at"] is not None


@pytest.mark.parametrize("pct", [59, 61, 96, 4])
async def test_brightness_that_is_no_band_is_ignored(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, pct: int
) -> None:
    """A brightness that is not one of the ten band values is not a battery answer: the
    request keeps waiting, and the band that follows is taken."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", battery=57))
    await advance(hass, freezer, 93)  # state answered twice, at 100
    apple.locks["front_door"].delay = 5
    await advance(hass, freezer, 2)  # battery asked
    assert hass.states.get(BATTERY_REQ).state == "on"
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_battery_answer", "brightness_pct": pct},
        blocking=True,
    )
    assert hass.states.get(BATTERY_REQ).state == "on"
    assert hass.states.get(BATTERY).state == "unknown"
    await advance(hass, freezer, 5)
    assert hass.states.get(BATTERY_REQ).state == "off"
    await advance(hass, freezer, 21)  # the second answer, 15 s and 5 s later
    assert hass.states.get(BATTERY).state == "60"


async def test_battery_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Battery is asked again every battery interval (6 h by default)."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", battery=80))
    await advance(hass, freezer, 110)
    assert hass.states.get(BATTERY).state == "80"
    apple.locks["front_door"].battery = 74
    await advance(hass, freezer, INTERVAL - 110 - 60, step=60)
    assert hass.states.get(BATTERY).state == "80"
    await advance(hass, freezer, 120, step=5)
    assert hass.states.get(BATTERY).state == "80"  # 71-80 is still 80
    apple.locks["front_door"].battery = 69
    await advance(hass, freezer, INTERVAL, step=60)
    assert hass.states.get(BATTERY).state == "70"
    # Twice for the first reading, once for the same one, twice for the change.
    assert apple.requests().count(BATTERY_REQ) == 5


async def test_stale_after_three_intervals(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """With no battery answer for three battery intervals the sensor goes unavailable,
    and one answer brings it back."""
    await setup_entry(hass, lock_subentry("Front Door"), options={"battery_interval": 1})
    apple = fake_apple(FakeLock("front_door", battery=40))
    await advance(hass, freezer, 110)
    assert hass.states.get(BATTERY).state == "40"

    apple.locks["front_door"].reachable = False
    await advance(hass, freezer, 3 * 3600 - 110 - 120, step=60)
    assert hass.states.get(BATTERY).state == "40"
    await advance(hass, freezer, 3600, step=60)
    assert hass.states.get(BATTERY).state == "unavailable"

    apple.locks["front_door"].reachable = True
    await advance(hass, freezer, 3600, step=60)
    assert hass.states.get(BATTERY).state == "40"


# --- An answer credited to the wrong lock ---------------------------------------------


async def _write_battery(hass: HomeAssistant, band: int) -> None:
    """Write a band to the battery answer dimmer, as HomeKit Bridge does for Apple."""
    await hass.services.async_call(
        "light",
        "turn_on",
        {"entity_id": "light.hkls_battery_answer", "brightness_pct": band},
        blocking=True,
    )
    await hass.async_block_till_done()


async def _three_locks_before_a_round(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> FakeApple:
    """Three locks that show 50, 100 and 40, one second before a battery round. The
    state interval keeps state rounds away from it."""
    await setup_entry(
        hass,
        lock_subentry("Side Gate"),
        lock_subentry("Front Door"),
        lock_subentry("Shed"),
        options={"state_interval": 7},
    )
    apple = fake_apple(
        FakeLock("side_gate", battery=42),
        FakeLock("front_door", battery=100),
        FakeLock("shed", battery=40),
    )
    await advance(hass, freezer, 240)
    assert _shown(hass) == ["50", "100", "40"]
    await advance(hass, freezer, INTERVAL - 240 - 1, step=30)
    apple.log.clear()
    return apple


def _shown(hass: HomeAssistant) -> list[str]:
    return [
        hass.states.get(f"sensor.{key}_lock_battery").state
        for key in ("side_gate", "front_door", "shed")
    ]


async def test_second_answer_from_one_lock_does_not_swap_the_next_two(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The gate's level is near the edge of a band and two of its rules answer: 50 after
    3.5 s and 40 after 6.5 s. The other locks answer after 6.5 s. With the next request
    2 s after an answer, the second one was credited to the front door, the front door's
    own to the shed, and the two showed each other's battery until the next round."""
    apple = await _three_locks_before_a_round(hass, freezer, fake_apple)
    apple.locks["side_gate"].delay = 3.5
    apple.locks["front_door"].delay = apple.locks["shed"].delay = 6.5
    await advance(hass, freezer, 1, step=0.5, exact=True)
    assert apple.requests() == [GATE_REQ]
    seen = []
    for _ in range(13):
        await advance(hass, freezer, 0.5, exact=True)
        seen.append(_shown(hass))
    await _write_battery(hass, 40)
    for _ in range(120):
        await advance(hass, freezer, 0.5, exact=True)
        seen.append(_shown(hass))
    assert all(shown == ["50", "100", "40"] for shown in seen)
    # The second answer found nothing asked, so no lock had to be asked again.
    assert apple.requests() == [GATE_REQ, BATTERY_REQ, SHED_REQ]


async def test_answer_for_another_lock_is_not_shown(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """A 40 that is not the front door's arrives while the front door is asked. It is
    not shown; the front door is asked again and says 100, and the shed is unaffected."""
    apple = await _three_locks_before_a_round(hass, freezer, fake_apple)
    apple.locks["front_door"].delay = 6.5
    await advance(hass, freezer, 17, step=0.5, exact=True)
    assert hass.states.get(BATTERY_REQ).state == "on"
    await _write_battery(hass, 40)
    assert hass.states.get(BATTERY_REQ).state == "off"
    assert _shown(hass) == ["50", "100", "40"]
    for _ in range(120):
        await advance(hass, freezer, 0.5, exact=True)
        assert _shown(hass) == ["50", "100", "40"]
    assert apple.requests() == [GATE_REQ, BATTERY_REQ, BATTERY_REQ, SHED_REQ]


async def _front_door_before_a_round(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> FakeApple:
    """The front door shows 80, one second before a battery round."""
    await setup_entry(hass, lock_subentry("Front Door"), options={"state_interval": 7})
    apple = fake_apple(FakeLock("front_door", battery=80))
    await advance(hass, freezer, 110)
    assert hass.states.get(BATTERY).state == "80"
    await advance(hass, freezer, INTERVAL - 110 - 1, step=30)
    apple.log.clear()
    return apple


async def test_change_needs_a_second_answer(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """A new level shows once a second answer, asked for 15 s later, says the same."""
    apple = await _front_door_before_a_round(hass, freezer, fake_apple)
    apple.locks["front_door"].battery = 65
    await advance(hass, freezer, 1, exact=True)
    assert apple.requests() == [BATTERY_REQ]
    await advance(hass, freezer, 14, exact=True)
    assert apple.requests() == [BATTERY_REQ]
    assert hass.states.get(BATTERY).state == "80"
    await advance(hass, freezer, 1, exact=True)
    assert apple.requests() == [BATTERY_REQ, BATTERY_REQ]
    assert hass.states.get(BATTERY).state == "70"
    await advance(hass, freezer, 60)
    assert apple.requests() == [BATTERY_REQ, BATTERY_REQ]


async def test_answers_that_keep_differing_leave_the_sensor(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Answers that never say the same twice running are given up after four requests,
    and the sensor keeps what it showed."""
    apple = await _front_door_before_a_round(hass, freezer, fake_apple)
    front = apple.locks["front_door"]
    front.battery = 40
    for _ in range(120):
        asked = len(apple.requests())
        await advance(hass, freezer, 1, exact=True)
        if len(apple.requests()) > asked:
            front.battery = 90 - front.battery  # 40, 50, 40, 50
        assert hass.states.get(BATTERY).state == "80"
    assert apple.requests() == [BATTERY_REQ] * 4


async def test_missed_second_answer_starts_over_at_the_next_round(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The next round is hours away, so an answer whose second one never came is not
    kept for it: a change then takes two answers again."""
    apple = await _front_door_before_a_round(hass, freezer, fake_apple)
    front = apple.locks["front_door"]
    front.battery = 65
    await advance(hass, freezer, 2, exact=True)
    front.reachable = False
    await advance(hass, freezer, 100)
    assert apple.requests() == [BATTERY_REQ, BATTERY_REQ]
    assert hass.states.get(BATTERY).state == "80"
    front.reachable = True
    await advance(hass, freezer, INTERVAL - 101 - 1, step=30)
    apple.log.clear()
    await advance(hass, freezer, 2, exact=True)
    assert apple.requests() == [BATTERY_REQ]
    assert hass.states.get(BATTERY).state == "80"
    await advance(hass, freezer, 15, exact=True)
    assert apple.requests() == [BATTERY_REQ, BATTERY_REQ]
    assert hass.states.get(BATTERY).state == "70"


async def test_state_requests_do_not_wait_for_the_battery_hold(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """While battery requests are held back, state requests go ahead of the ones that
    wait, both right after the answer's 2 s pause and later in the hold."""
    apple = await _three_locks_before_a_round(hass, freezer, fake_apple)
    hub = hass.config_entries.async_entries("homekit_lock_sync")[0].runtime_data
    front = next(lock for lock in hub.locks.values() if lock.key == "front_door")
    await advance(hass, freezer, 1, exact=True)
    assert apple.requests() == [GATE_REQ]
    hub.async_request(front, RequestKind.STATE)
    await advance(hass, freezer, 2, exact=True)
    assert apple.requests() == [GATE_REQ, STATE_REQ]
    await advance(hass, freezer, 5, exact=True)
    hub.async_request(front, RequestKind.STATE)
    await hass.async_block_till_done()
    assert apple.requests() == [GATE_REQ, STATE_REQ, STATE_REQ]
    await advance(hass, freezer, 7, exact=True)
    assert apple.requests() == [GATE_REQ, STATE_REQ, STATE_REQ]
    await advance(hass, freezer, 1, exact=True)
    assert apple.requests() == [GATE_REQ, STATE_REQ, STATE_REQ, BATTERY_REQ]


async def test_unload_during_the_battery_hold(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Unloading ends the hold and asks nothing more."""
    apple = await _three_locks_before_a_round(hass, freezer, fake_apple)
    await advance(hass, freezer, 1, exact=True)
    entry = hass.config_entries.async_entries("homekit_lock_sync")[0]
    hub = entry.runtime_data
    assert hub._battery_hold_timer is not None
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hub._battery_hold_timer is None
    await advance(hass, freezer, 60)
    assert apple.requests() == [GATE_REQ]
