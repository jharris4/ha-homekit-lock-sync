"""Missed reports: a lock whose changes keep reaching Home Assistant only as corrections
by a state answer, never as reports from Apple, gets one warning, a repair and its
reports-late sensor on, until a change arrives as a report again. The run is kept across
restarts and reloads."""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
import yaml

from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    async_capture_events,
    async_mock_restore_state_shutdown_restart,
    mock_restore_cache,
)

from custom_components.homekit_lock_sync.const import DOMAIN
from custom_components.homekit_lock_sync.hub import REPORTS_STORAGE_KEY, Hub
from custom_components.homekit_lock_sync.points import AdoptedPoint
from custom_components.homekit_lock_sync.synced_lock import SyncedLock

from .conftest import (
    LOCKED,
    UNLOCKED,
    FakeLock,
    FakePing,
    HapCache,
    advance,
    lock_subentry,
    setup_entry,
)

FRONT = "lock.front_door_lock"
FRONT_STATUS = "switch.hkls_front_door_status"
GATE_STATUS = "switch.hkls_side_gate_status"
FRONT_SENSOR = "binary_sensor.front_door_lock_reports_late"
GATE_SENSOR = "binary_sensor.side_gate_lock_reports_late"
WARNING = (
    "Front Door: its last 3 changes reached Home Assistant only through state requests,"
    " not as reports from Apple Home; a home hub may have stopped getting the lock's"
    " notifications"
)
BACK = "Front Door: a change arrived as a report again"
STILL_LATE = "Front Door: its changes were arriving only through state requests"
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


@pytest.fixture(autouse=True)
def info_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.homekit_lock_sync")


def _logged(caplog: pytest.LogCaptureFixture, level: int, text: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == level and text in r.getMessage()
    ]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return _logged(caplog, logging.WARNING, "only through state requests")


def _hub(entry) -> Hub:
    return entry.runtime_data


def _lock(entry, key: str = "front_door") -> SyncedLock:
    return next(lock for lock in _hub(entry).locks.values() if lock.key == key)


def _subentry_id(entry, key: str = "front_door") -> str:
    return next(sid for sid, sub in entry.subentries.items() if sub.data["key"] == key)


def _issue(hass: HomeAssistant, entry, key: str = "front_door") -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(
        DOMAIN, f"reports_missed_{_subentry_id(entry, key)}"
    )


def _stored(hass_storage: dict[str, Any]) -> dict[str, Any]:
    return hass_storage[REPORTS_STORAGE_KEY]["data"]["locks"]


def _known(hass: HomeAssistant, **locked: bool) -> None:
    """The status each lock restores at the start (key=True is locked), so the first
    answer agrees with it."""
    mock_restore_cache(
        hass,
        [State(f"switch.hkls_{key}_status", "on" if on else "off") for key, on in locked.items()],
    )


async def _start(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, locked: bool = True
):
    """One lock that restores its status, and the first round, whose answer agrees."""
    _known(hass, front_door=locked)
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=locked))
    await advance(hass, freezer, 100)
    assert _lock(entry).answered_since_start
    return entry, apple


async def _start_adopted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    status: str = ADOPTED["status_entity"],
):
    """One unlocked lock with adopted helpers, and the first round. status: another
    entity id for its status helper."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    entry = await setup_entry(
        hass, lock_subentry("Front Door", **{**ADOPTED, "status_entity": status})
    )
    apple = fake_apple(FakeLock("front_door", locked=False))
    apple.use_helpers("front_door", status, ADOPTED["lock_entity"], ADOPTED["unlock_entity"])
    await advance(hass, freezer, 100)
    assert _lock(entry).answered_since_start
    return entry, apple


async def _round(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Up to and through the next state round (every 15 minutes from setup)."""
    await advance(hass, freezer, 15 * 60, step=10)


async def _missed_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, apple, key: str = "front_door"
) -> None:
    """The lock changes and its report never comes; the next state round corrects it."""
    lock = apple.locks[key]
    lock.locked = not lock.locked
    await _round(hass, freezer)
    assert hass.states.get(f"lock.{key}_lock").state == (
        "locked" if lock.locked else "unlocked"
    )


async def _reported_change(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, apple, key: str = "front_door"
) -> None:
    """The lock changes and Apple reports it."""
    apple.report(key, UNLOCKED if apple.locks[key].locked else LOCKED)
    await advance(hass, freezer, 2)


async def _restart(hass: HomeAssistant, entry) -> None:
    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


# --- Counting -------------------------------------------------------------------------------


async def test_three_corrections_in_a_row_warn_once(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The third correction in a row logs one warning, raises the repair and turns the
    sensor on; a fourth adds nothing to the log. A round whose answer agrees neither
    counts nor resets."""
    entry, apple = await _start(hass, freezer, fake_apple)
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF

    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 1
    await _round(hass, freezer)  # agrees
    assert _lock(entry).missed_reports == 1
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 2
    assert _warnings(caplog) == []
    assert _issue(hass, entry) is None
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF

    await _missed_change(hass, freezer, apple)
    assert _warnings(caplog) == [WARNING]
    issue = _issue(hass, entry)
    assert issue is not None
    assert issue.translation_key == "reports_missed"
    assert issue.translation_placeholders == {"name": "Front Door", "count": "3"}
    assert issue.severity is ir.IssueSeverity.WARNING
    assert not issue.is_fixable and not issue.is_persistent
    assert issue.learn_more_url.endswith("#troubleshooting")
    state = hass.states.get(FRONT_SENSOR)
    assert state.state == STATE_ON
    assert state.attributes["missed_reports"] == 3
    assert state.attributes["last_report"] is None
    # The lock itself stays as it is.
    assert hass.states.get(FRONT).state == "unlocked"

    await _missed_change(hass, freezer, apple)
    assert _warnings(caplog) == [WARNING]
    assert hass.states.get(FRONT_SENSOR).attributes["missed_reports"] == 4
    assert _issue(hass, entry) is not None


async def test_a_report_between_corrections_starts_over(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report sets the run back to 0 and is the last report; the warning then takes
    three more corrections. After the warning, a report deletes the repair, turns the
    sensor off and logs one info line."""
    entry, apple = await _start(hass, freezer, fake_apple)
    await _missed_change(hass, freezer, apple)
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 2
    await _reported_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 0
    reported = hass.states.get(FRONT_SENSOR).attributes["last_report"]
    assert reported is not None
    assert _logged(caplog, logging.INFO, BACK) == []

    await _missed_change(hass, freezer, apple)
    await _missed_change(hass, freezer, apple)
    assert _warnings(caplog) == []
    await _missed_change(hass, freezer, apple)
    assert _warnings(caplog) == [WARNING]
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert hass.states.get(FRONT_SENSOR).attributes["last_report"] == reported

    await _reported_change(hass, freezer, apple)
    assert _issue(hass, entry) is None
    state = hass.states.get(FRONT_SENSOR)
    assert state.state == STATE_OFF
    assert state.attributes["missed_reports"] == 0
    assert state.attributes["last_report"] > reported
    assert _logged(caplog, logging.INFO, BACK) == [BACK]


async def test_a_report_that_changes_nothing_is_not_a_report(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """Switches that settle back to what the lock already shows neither reset the run
    nor count as the last report."""
    entry, apple = await _start(hass, freezer, fake_apple)
    await _missed_change(hass, freezer, apple)
    assert hass.states.get(FRONT_STATUS).state == STATE_OFF
    for on in (True, False):
        await hass.services.async_call(
            "switch", "turn_on" if on else "turn_off", {"entity_id": FRONT_STATUS}, blocking=True
        )
        await advance(hass, freezer, 0.25, exact=True)
    await advance(hass, freezer, 2)
    assert hass.states.get(FRONT).state == "unlocked"
    assert _lock(entry).missed_reports == 1
    assert _lock(entry).last_report_at is None


# --- Corrections not counted ----------------------------------------------------------------


async def test_first_correction_after_start_is_not_counted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The lock changed while Home Assistant was not running: the first answer it takes
    corrects it, and that is not counted. The next correction is."""
    _known(hass, front_door=True)
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    apple = fake_apple(FakeLock("front_door", locked=False))
    await advance(hass, freezer, 100)
    assert hass.states.get(FRONT).state == "unlocked"
    assert _lock(entry).missed_reports == 0
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 1


async def test_first_correction_after_the_link_was_down_is_not_counted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """With the link down, nothing is answered. The lock changes meanwhile; the first
    answer once the link is back corrects it, and that is not counted."""
    entry, apple = await _start(hass, freezer, fake_apple)
    await _missed_change(hass, freezer, apple)
    apple.answering = False
    await _round(hass, freezer)
    await _round(hass, freezer)
    assert _hub(entry).link is False
    apple.locks["front_door"].locked = True
    apple.answering = True
    await _round(hass, freezer)
    assert hass.states.get(FRONT).state == "locked"
    assert _lock(entry).missed_reports == 1
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 2


async def test_link_down_alone_marks_reports_as_maybe_lost(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The link going down marks every lock, whatever its misses."""
    entry, _ = await _start(hass, freezer, fake_apple)
    lock = _lock(entry)
    assert lock._reports_may_be_lost is False
    _hub(entry)._set_link(False)
    assert lock._reports_may_be_lost is True


async def test_first_correction_after_missed_requests_is_not_counted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """One lock misses two requests in a row and goes unavailable while the other
    answers; its first correction once it answers again is not counted."""
    _known(hass, front_door=True, side_gate=True)
    entry = await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))
    apple = fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    await advance(hass, freezer, 100)
    apple.locks["front_door"].reachable = False
    await _round(hass, freezer)
    await _round(hass, freezer)
    assert hass.states.get(FRONT).state == "unavailable"
    assert _hub(entry).link is True
    apple.locks["front_door"].reachable = True
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 0
    await _missed_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 1


async def test_first_correction_after_unreachable_is_not_counted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    hap_cache: HapCache,
    fake_ping: FakePing,
) -> None:
    """A lock off the Thread network sends no reports. Answers that agree while it is
    unreachable leave the mark; its first correction once it answers pings again is not
    counted."""
    address = "fd00::a"
    hap_cache.add("Encode Plus", "AA:00:00:00:00:01", addresses=(address,))
    fake_ping.alive = {address}
    _known(hass, front_door=True)
    entry = await setup_entry(hass, lock_subentry("Front Door", device_id="AA:00:00:00:00:01"))
    apple = fake_apple(FakeLock("front_door"))

    async def to(seconds: int) -> None:
        for _ in range(seconds // 10):
            await advance(hass, freezer, 10)
            await hass.async_block_till_done(wait_background_tasks=True)

    await to(100)
    assert _lock(entry)._reports_may_be_lost is False
    fake_ping.alive.clear()
    await to(600)  # checks at 300 and 600 fail
    assert _lock(entry).unreachable
    assert _lock(entry)._reports_may_be_lost is True
    await to(300)  # the state round at 900 answers what the lock showed
    assert _lock(entry)._reports_may_be_lost is True
    fake_ping.alive.add(address)
    await to(300)  # the check at 1200 is answered
    assert not _lock(entry).unreachable
    apple.locks["front_door"].locked = False
    await to(700)  # the state round at 1800 corrects it
    assert hass.states.get(FRONT).state == "unlocked"
    assert _lock(entry).missed_reports == 0
    apple.locks["front_door"].locked = True
    await to(900)
    assert hass.states.get(FRONT).state == "locked"
    assert _lock(entry).missed_reports == 1


# --- Adopted status helper and commands -----------------------------------------------------


async def test_adopted_status_helper(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The integration writing the helper for a correction is not a report; Apple
    writing it is."""
    await async_setup_component(hass, "input_boolean", HELPERS)
    entry = await setup_entry(hass, lock_subentry("Front Door", **ADOPTED))
    apple = fake_apple(FakeLock("front_door", locked=False))
    apple.use_helpers(
        "front_door", ADOPTED["status_entity"], ADOPTED["lock_entity"], ADOPTED["unlock_entity"]
    )
    await advance(hass, freezer, 100)
    assert hass.states.get(FRONT).state == "unlocked"
    lock = _lock(entry)
    assert lock.missed_reports == 0

    await _missed_change(hass, freezer, apple)
    assert hass.states.get(ADOPTED["status_entity"]).state == "on"
    assert lock.missed_reports == 1
    assert lock.last_report_at is None
    await _missed_change(hass, freezer, apple)
    assert lock.missed_reports == 2

    await _reported_change(hass, freezer, apple)
    assert hass.states.get(ADOPTED["status_entity"]).state == "on"
    assert lock.missed_reports == 0
    assert lock.last_report_at is not None


async def test_adopted_helper_turning_unavailable_is_no_report(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """An adopted helper that turns unavailable and comes back, as a switch does when its
    integration reloads, neither sets the run back nor is the last report."""
    entry, apple = await _start_adopted(hass, freezer, fake_apple)
    lock = _lock(entry)
    await _missed_change(hass, freezer, apple)
    await _missed_change(hass, freezer, apple)
    assert lock.missed_reports == 2
    status = ADOPTED["status_entity"]
    was = hass.states.get(status).state
    for state in ("unavailable", was):
        hass.states.async_set(status, state)
        await hass.async_block_till_done()
        assert lock.missed_reports == 2
        assert lock.last_report_at is None


async def test_status_helper_that_is_gone_is_not_counted(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lock whose status helper does not exist shows no state, so the answers it takes
    correct nothing: no run, no warning, no repair."""
    entry, _ = await _start_adopted(hass, freezer, fake_apple, status="switch.gone_status")
    for _ in range(4):
        await _round(hass, freezer)
    assert hass.states.get(FRONT).state == "unknown"
    assert _lock(entry).missed_reports == 0
    assert _warnings(caplog) == []
    assert _issue(hass, entry) is None
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF


async def test_helper_write_that_fails_drops_the_own_write_note(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A correction whose write to the helper fails is counted and logged, and Apple
    writing that value afterwards is a report, not the integration's own write."""
    entry, apple = await _start_adopted(hass, freezer, fake_apple)
    lock = _lock(entry)
    status = ADOPTED["status_entity"]
    real = AdoptedPoint.async_set

    async def fail(point: AdoptedPoint, on: bool) -> None:
        if point.entity_id == status:
            raise RuntimeError("no write")
        await real(point, on)

    apple.locks["front_door"].locked = True
    with patch.object(AdoptedPoint, "async_set", fail):
        await _round(hass, freezer)
    assert hass.states.get(status).state == "off"
    assert lock.missed_reports == 1
    assert _logged(caplog, logging.WARNING, "Front Door: the status helper could not be written")

    apple.report("front_door", LOCKED)
    await advance(hass, freezer, 2)
    assert hass.states.get(status).state == "on"
    assert lock.missed_reports == 0
    assert lock.last_report_at is not None


async def test_command_whose_report_never_comes_is_counted(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple
) -> None:
    """The door moves but its report is lost: the state request after the command's
    timeout corrects it, and that counts."""
    entry, apple = await _start(hass, freezer, fake_apple, locked=False)
    apple.locks["front_door"].obeys = False
    await hass.services.async_call("lock", "lock", {"entity_id": FRONT}, blocking=True)
    apple.locks["front_door"].locked = True
    await advance(hass, freezer, 30)
    assert hass.states.get(FRONT).state == "locked"
    assert _lock(entry).missed_reports == 1


# --- Kept across restarts, reloads and unloads ------------------------------------------------


async def test_run_is_kept_across_a_restart(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two corrections, a restart, the first correction after it (not counted), then one
    more: that one warns."""
    entry, apple = await _start(hass, freezer, fake_apple)
    assert REPORTS_STORAGE_KEY not in hass_storage
    await _missed_change(hass, freezer, apple)
    await _missed_change(hass, freezer, apple)
    assert _stored(hass_storage)[_subentry_id(entry)] == {
        "missed_reports": 2,
        "last_report_at": None,
    }

    await _restart(hass, entry)
    assert _lock(entry).missed_reports == 2
    assert hass.states.get(FRONT_SENSOR).attributes["missed_reports"] == 2
    apple.locks["front_door"].locked = True
    await advance(hass, freezer, 100)
    assert hass.states.get(FRONT).state == "locked"
    assert _lock(entry).missed_reports == 2
    await _missed_change(hass, freezer, apple)
    assert _warnings(caplog) == [WARNING]
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON


async def test_a_report_after_a_restart_clears_the_saved_run(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, hass_storage: dict[str, Any]
) -> None:
    entry, apple = await _start(hass, freezer, fake_apple)
    await _missed_change(hass, freezer, apple)
    await _restart(hass, entry)
    assert _lock(entry).missed_reports == 1
    await _reported_change(hass, freezer, apple)
    assert _lock(entry).missed_reports == 0
    stored = _stored(hass_storage)[_subentry_id(entry)]
    assert stored["missed_reports"] == 0
    assert stored["last_report_at"] == _lock(entry).last_report_at.isoformat()


async def test_late_at_a_restart_raises_the_repair_again(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    fake_apple,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A lock at the warning when Home Assistant stops: unloading deletes the repair,
    and the start raises it again and turns the sensor on before any request, with no
    second warning. A report then deletes it."""
    entry, apple = await _start(hass, freezer, fake_apple)
    for _ in range(3):
        await _missed_change(hass, freezer, apple)
    assert _issue(hass, entry) is not None

    await async_mock_restore_state_shutdown_restart(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is None

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass, entry) is not None
    state = hass.states.get(FRONT_SENSOR)
    assert state.state == STATE_ON
    assert state.attributes["missed_reports"] == 3
    assert _warnings(caplog) == [WARNING]
    assert len(_logged(caplog, logging.INFO, STILL_LATE)) == 1

    await advance(hass, freezer, 100)
    await _reported_change(hass, freezer, apple)
    assert _issue(hass, entry) is None
    assert hass.states.get(FRONT_SENSOR).state == STATE_OFF


async def test_reload_keeps_the_run_and_removals_drop_the_records(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, hass_storage: dict[str, Any]
) -> None:
    """A reload keeps the run as a restart does. A removed lock's record goes; removing
    the entry removes the storage."""
    _known(hass, front_door=True, side_gate=True)
    entry = await setup_entry(hass, lock_subentry("Front Door"), lock_subentry("Side Gate"))
    apple = fake_apple(FakeLock("front_door"), FakeLock("side_gate"))
    await advance(hass, freezer, 100)
    await _missed_change(hass, freezer, apple)
    await _reported_change(hass, freezer, apple, "side_gate")
    gate_id = _subentry_id(entry, "side_gate")
    assert set(_stored(hass_storage)) == {_subentry_id(entry), gate_id}

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _lock(entry).missed_reports == 1
    assert _lock(entry, "side_gate").last_report_at is not None

    hass.config_entries.async_remove_subentry(entry, gate_id)
    await hass.async_block_till_done()
    assert set(_stored(hass_storage)) == {_subentry_id(entry)}

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert REPORTS_STORAGE_KEY not in hass_storage


# --- The sensor ----------------------------------------------------------------------------


async def test_one_sensor_per_lock_on_its_device(
    hass: HomeAssistant,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Every lock has one, with or without a reachability check: on the lock's device,
    a problem sensor, off with no evidence, and not hidden."""
    entry = await setup_entry(
        hass,
        lock_subentry("Front Door", device_id="AA:00:00:00:00:01"),
        lock_subentry("Side Gate"),
    )
    for key, sensor in (("front_door", FRONT_SENSOR), ("side_gate", GATE_SENSOR)):
        subentry_id = _subentry_id(entry, key)
        registered = entity_registry.async_get(sensor)
        assert registered is not None
        assert registered.unique_id == f"{subentry_id}-reports_late"
        assert registered.config_subentry_id == subentry_id
        assert registered.hidden_by is None
        assert registered.entity_category is None
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, subentry_id), entry.entry_id
        )
        assert registered.device_id == device.id
        state = hass.states.get(sensor)
        assert state.state == STATE_OFF
        assert state.attributes["device_class"] == "problem"
        assert state.attributes["missed_reports"] == 0
        assert state.attributes["last_report"] is None
    assert hass.states.get(FRONT_SENSOR).name == "Front Door Lock reports late"


async def test_a_lock_added_later_gets_its_sensor(hass: HomeAssistant) -> None:
    entry = await setup_entry(hass, lock_subentry("Front Door"))
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(**lock_subentry("Side Gate")))
    await hass.async_block_till_done()
    assert hass.states.get(GATE_SENSOR).state == STATE_OFF


# --- The README's automation ------------------------------------------------------------------


async def test_readme_automation_fires_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, fake_apple, tmp_path: Path
) -> None:
    """The automation in the README fires when a lock turns late, and not again when the
    entry reloads while the lock is still late."""
    # The automation integration copies its blueprints into the config folder.
    hass.config.config_dir = str(tmp_path)
    readme = (Path(__file__).parents[1] / "README.md").read_text()
    (block,) = [
        block
        for block in re.findall(r"```yaml\n(.*?)```", readme, re.DOTALL)
        if "_lock_reports_late" in block
    ]
    config = yaml.safe_load(block)
    (automation,) = config["automation"]
    (trigger,) = automation["triggers"]
    assert set(trigger["entity_id"]) == {"binary_sensor.<door>_lock_reports_late"}
    trigger["entity_id"] = [FRONT_SENSOR]
    automation["actions"] = [{"event": "lock_late"}]

    entry, apple = await _start(hass, freezer, fake_apple)
    fired = async_capture_events(hass, "lock_late")
    assert await async_setup_component(hass, "automation", config)
    await hass.async_block_till_done()
    for _ in range(3):
        await _missed_change(hass, freezer, apple)
    await hass.async_block_till_done()
    assert len(fired) == 1

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(FRONT_SENSOR).state == STATE_ON
    assert len(fired) == 1
