"""Battery bands: the answer values, ranges, the interval and staleness."""

from __future__ import annotations

from freezegun.api import FrozenDateTimeFactory
import pytest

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
    assert hass.states.get(BATTERY).state == "60"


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
