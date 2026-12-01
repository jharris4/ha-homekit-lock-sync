"""Battery bands: snapping, ranges, the interval and staleness."""

from __future__ import annotations

import pytest
from freezegun.api import FrozenDateTimeFactory

from homeassistant.core import HomeAssistant

from .conftest import FakeLock, advance, lock_subentry, setup_entry

BATTERY = "sensor.front_door_lock_battery"
BATTERY_REQ = "switch.hkls_front_door_battery_request"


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
    await advance(hass, freezer, 95)
    battery = hass.states.get(BATTERY)
    assert battery.state == state
    assert battery.attributes["range"] == band_range
    assert battery.attributes["device_class"] == "battery"
    assert battery.attributes["unit_of_measurement"] == "%"
    assert battery.attributes["answered_at"] is not None


@pytest.mark.parametrize(("pct", "state"), [(59, "60"), (61, "60"), (96, "100"), (4, "10")])
async def test_answer_snaps_to_nearest_ten(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, pct: int, state: str
) -> None:
    """Whatever brightness arrives snaps to the nearest band value."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door"))
    await advance(hass, freezer, 91)  # state answered at 100
    apple.answer_value_override = pct
    await advance(hass, freezer, 4)
    assert hass.states.get(BATTERY).state == state


async def test_battery_interval(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Battery is asked again every battery interval (6 h by default)."""
    await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", battery=80))
    await advance(hass, freezer, 95)
    assert hass.states.get(BATTERY).state == "80"
    apple.locks["front_door"].battery = 74
    await advance(hass, freezer, 6 * 3600 - 95 - 60, step=60)
    assert hass.states.get(BATTERY).state == "80"
    await advance(hass, freezer, 120, step=5)
    assert hass.states.get(BATTERY).state == "80"  # 71-80 is still 80
    apple.locks["front_door"].battery = 69
    await advance(hass, freezer, 6 * 3600, step=60)
    assert hass.states.get(BATTERY).state == "70"
    assert apple.requests().count(BATTERY_REQ) == 3


async def test_stale_after_three_intervals(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """With no battery answer for three battery intervals the sensor goes unavailable,
    and one answer brings it back."""
    await setup_entry(hass, lock_subentry("Front Door"), options={"battery_interval": 1})
    apple = fake_apple(FakeLock("front_door", battery=40))
    await advance(hass, freezer, 95)
    assert hass.states.get(BATTERY).state == "40"

    apple.locks["front_door"].reachable = False
    await advance(hass, freezer, 3 * 3600 - 95 - 120, step=60)
    assert hass.states.get(BATTERY).state == "40"
    await advance(hass, freezer, 3600, step=60)
    assert hass.states.get(BATTERY).state == "unavailable"

    apple.locks["front_door"].reachable = True
    await advance(hass, freezer, 3600, step=60)
    assert hass.states.get(BATTERY).state == "40"
