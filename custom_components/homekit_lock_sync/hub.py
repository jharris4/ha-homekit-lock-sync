"""The shared side of HomeKit Lock Sync: the poller, the answer dimmers and the link.

One request is in flight at a time, because every lock answers on the same two dimmers.
For a request the hub resets the answer dimmer, turns the lock's request switch on and
waits for Apple to write a brightness to the dimmer. The first write is the answer and
belongs to the lock that was asked. Any answer also proves an Apple TV is running
rules, which is the heartbeat.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from enum import Enum, auto
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_BANDS,
    CONF_ANSWER_TIMEOUT,
    CONF_BATTERY_INTERVAL,
    CONF_COMMAND_TIMEOUT,
    CONF_PING_COUNT,
    CONF_PING_TIMEOUT,
    CONF_REACH_INTERVAL,
    CONF_STATE_INTERVAL,
    DEFAULT_ANSWER_TIMEOUT,
    DEFAULT_BATTERY_INTERVAL,
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_PING_COUNT,
    DEFAULT_PING_TIMEOUT,
    DEFAULT_REACH_INTERVAL,
    DEFAULT_STATE_INTERVAL,
    ENTITY_PREFIX,
    GAP_AFTER_ANSWER,
    MISSES_UNAVAILABLE,
    QUIET_AFTER_MISS,
    RESET_BRIGHTNESS,
    STARTUP_DELAY,
    STATE_ANSWERS,
    SUBENTRY_LOCK,
    AppleState,
    RequestKind,
)
from .reachability import Pinger
from .synced_lock import SyncedLock

if TYPE_CHECKING:
    from homeassistant.helpers.entity import Entity

_LOGGER = logging.getLogger(__name__)

type HomeKitSyncConfigEntry = ConfigEntry[Hub]


def brightness_to_pct(brightness: int) -> float:
    """Home Assistant brightness (0-255) to percent, as HomeKit Bridge reports it."""
    return brightness * 100 / 255


def snap_state(pct: float) -> AppleState:
    """Snap a state answer to the lock state with the nearest answer value. Brightness is
    converted between percent and 0-255 on the way, so 25 % arrives as 25.1 %."""
    return min(STATE_ANSWERS, key=lambda state: abs(STATE_ANSWERS[state] - pct))


def snap_band(pct: float) -> int:
    """Snap a battery answer to the nearest band value. Brightness is converted between
    percent and 0-255 on the way, so an answer may not arrive exactly."""
    return min(BATTERY_BANDS, key=lambda band: abs(band - pct))


def band_range(band: int) -> str:
    """The battery range a band stands for, such as "81–90"."""
    if band == BATTERY_BANDS[0]:
        return f"0–{band}"
    return f"{band - 9}–{band}"


class AnswerChannel:
    """One shared answer dimmer (light.hkls_state_answer, light.hkls_battery_answer)."""

    def __init__(self, kind: RequestKind, entry_id: str) -> None:
        self.kind = kind
        self.name = f"HKLS {kind} answer"
        self.object_id = f"{ENTITY_PREFIX}{kind}_answer"
        self.unique_id = f"{entry_id}-{kind}_answer"
        self.is_on = False
        self.brightness: int | None = None
        self.entity: Entity | None = None

    @property
    def homekit_serial(self) -> str:
        """The serial number HomeKit Bridge gives the dimmer's accessory: its entity id."""
        if self.entity is not None and self.entity.entity_id:
            return self.entity.entity_id
        return f"light.{self.object_id}"

    @callback
    def _write(self) -> None:
        if self.entity is not None and self.entity.hass is not None:
            self.entity.async_write_ha_state()

    @callback
    def reset(self) -> None:
        """Set 1 %, then off, so the next answer is always a change on the Apple side.

        HomeKit Bridge does not touch a lightbulb's brightness while the light is off, so
        Apple would otherwise still hold the previous answer's brightness.
        """
        self.is_on, self.brightness = True, RESET_BRIGHTNESS
        self._write()
        self.is_on = False
        self._write()

    @callback
    def receive(self, brightness: int) -> None:
        """Show a brightness written from outside."""
        self.is_on, self.brightness = True, brightness
        self._write()


class Phase(Enum):
    """What the poller is doing."""

    IDLE = auto()
    WAITING = auto()  # a request switch is on and no answer has come yet
    GAP = auto()  # answered; short pause before the next request
    QUIET = auto()  # timed out; longer pause so a late answer is not misread


class Hub:
    """Everything one config entry runs."""

    def __init__(self, hass: HomeAssistant, entry: HomeKitSyncConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        options = entry.options
        self.state_interval = timedelta(
            minutes=options.get(CONF_STATE_INTERVAL, DEFAULT_STATE_INTERVAL)
        )
        self.battery_interval = timedelta(
            hours=options.get(CONF_BATTERY_INTERVAL, DEFAULT_BATTERY_INTERVAL)
        )
        self.command_timeout = timedelta(
            seconds=options.get(CONF_COMMAND_TIMEOUT, DEFAULT_COMMAND_TIMEOUT)
        )
        self.answer_timeout = timedelta(
            seconds=options.get(CONF_ANSWER_TIMEOUT, DEFAULT_ANSWER_TIMEOUT)
        )
        # 0 turns the reachability check off for every lock.
        self.reach_interval = timedelta(
            minutes=options.get(CONF_REACH_INTERVAL, DEFAULT_REACH_INTERVAL)
        )

        self.locks: dict[str, SyncedLock] = {
            subentry_id: SyncedLock(self, subentry)
            for subentry_id, subentry in entry.subentries.items()
            if subentry.subentry_type == SUBENTRY_LOCK
        }
        self.channels = {kind: AnswerChannel(kind, entry.entry_id) for kind in RequestKind}
        self.pinger = Pinger(
            self,
            self.reach_interval,
            timedelta(seconds=options.get(CONF_PING_TIMEOUT, DEFAULT_PING_TIMEOUT)),
            int(options.get(CONF_PING_COUNT, DEFAULT_PING_COUNT)),
        )

        # None until the first answer or until every lock has missed.
        self.link: bool | None = None
        self.last_sync: datetime | None = None

        self._queue: list[tuple[str, RequestKind]] = []
        self._current: tuple[str, RequestKind] | None = None
        self._phase = Phase.IDLE
        self._phase_timer: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []
        self._next_job = HassJob(
            self._start_next, "homekit_lock_sync next request", cancel_on_shutdown=True
        )
        self._timeout_job = HassJob(
            self._on_answer_timeout, "homekit_lock_sync answer timeout", cancel_on_shutdown=True
        )

    # --- Life cycle ---------------------------------------------------------------------

    @callback
    def async_restore_early(self) -> None:
        """Restore the locks' own status switches before the entities are added."""
        for lock in self.locks.values():
            for point in lock.own_points:
                point.async_restore_early(self.hass)

    @callback
    def async_start(self) -> None:
        """Start the locks and the timers."""
        for lock in self.locks.values():
            lock.async_start(self.hass)
            # Show what the switches restored before the lock was listening.
            lock.notify()
        self._unsubs.append(async_at_started(self.hass, self._on_started))
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._on_state_interval,
                self.state_interval,
                name="homekit_lock_sync state requests",
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._on_battery_interval,
                self.battery_interval,
                name="homekit_lock_sync battery requests",
            )
        )
        self.pinger.async_start()

    @callback
    def async_stop(self) -> None:
        """Cancel every timer and listener."""
        self._cancel_phase_timer()
        self.pinger.async_stop()
        while self._unsubs:
            self._unsubs.pop()()
        for lock in self.locks.values():
            lock.async_stop()
        self._queue.clear()
        self._current = None
        self._phase = Phase.IDLE
        self._listeners.clear()

    def create_task(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run coro as a task of this config entry."""
        self.entry.async_create_task(self.hass, coro)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener when the link or the last sync time changes."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def _set_link(self, up: bool) -> None:
        if self.link is up:
            return
        if up:
            if self.link is False:
                _LOGGER.info("Apple side answering again; link up")
        else:
            _LOGGER.warning(
                "No lock has answered %s state requests in a row; link down",
                MISSES_UNAVAILABLE,
            )
        self.link = up
        self._notify()
        for lock in self.locks.values():
            lock.notify()

    # --- Schedules ----------------------------------------------------------------------

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._unsubs.append(
            async_call_later(
                self.hass,
                STARTUP_DELAY,
                HassJob(
                    self._on_startup_delay,
                    "homekit_lock_sync first state requests",
                    cancel_on_shutdown=True,
                ),
            )
        )

    @callback
    def _on_startup_delay(self, _now: datetime) -> None:
        self.async_request_all(RequestKind.STATE)

    @callback
    def _on_state_interval(self, _now: datetime) -> None:
        self.async_request_all(RequestKind.STATE)

    @callback
    def _on_battery_interval(self, _now: datetime) -> None:
        self.async_request_all(RequestKind.BATTERY)
        # Re-check staleness on the battery sensors.
        for lock in self.locks.values():
            lock.notify()

    @callback
    def async_request_all(self, kind: RequestKind) -> None:
        """Queue a request of kind for every lock, all before the first one starts."""
        for lock in self.locks.values():
            self._enqueue(lock, kind)
        self._start_if_idle()

    # --- The poller ---------------------------------------------------------------------

    @callback
    def async_request(self, lock: SyncedLock, kind: RequestKind) -> None:
        """Queue a request, unless the same one is queued or in flight."""
        self._enqueue(lock, kind)
        self._start_if_idle()

    @callback
    def _enqueue(self, lock: SyncedLock, kind: RequestKind) -> None:
        item = (lock.subentry_id, kind)
        if item != self._current and item not in self._queue:
            self._queue.append(item)

    @callback
    def _start_if_idle(self) -> None:
        if self._phase is Phase.IDLE:
            self._start_next()

    @callback
    def _start_next(self, _now: datetime | None = None) -> None:
        self._phase_timer = None
        self._current = None
        self._phase = Phase.IDLE
        while self._queue:
            subentry_id, kind = self._queue.pop(0)
            if (lock := self.locks.get(subentry_id)) is not None:
                break
        else:
            return
        self._current = (subentry_id, kind)
        self._phase = Phase.WAITING
        _LOGGER.debug("%s: %s request", lock.name, kind)
        self.channels[kind].reset()
        # Start the timeout first: an answer can arrive while the switch is being turned
        # on, and it replaces this timer with the pause before the next request.
        self._phase_timer = async_call_later(
            self.hass, self.answer_timeout, self._timeout_job
        )
        point = lock.request_point(kind)
        point.set(False)  # so turning it on is always a change
        point.set(True)

    @callback
    def async_answer(self, kind: RequestKind, brightness: int) -> None:
        """A brightness was written to the answer dimmer for kind."""
        self.channels[kind].receive(brightness)
        pct = brightness_to_pct(brightness)
        if (
            self._phase is not Phase.WAITING
            or self._current is None
            or self._current[1] is not kind
        ):
            _LOGGER.debug("Ignoring %s answer %.0f %%: nothing asked", kind, pct)
            return
        lock = self.locks[self._current[0]]
        self._cancel_phase_timer()
        lock.request_point(kind).set(False)
        _LOGGER.debug("%s: %s answer %.0f %%", lock.name, kind, pct)
        self.last_sync = dt_util.utcnow()
        self._set_link(True)
        self._notify()
        if kind is RequestKind.STATE:
            lock.apply_state_answer(snap_state(pct))
        else:
            lock.apply_battery_answer(snap_band(pct))
        self._phase = Phase.GAP
        self._phase_timer = async_call_later(self.hass, GAP_AFTER_ANSWER, self._next_job)

    @callback
    def _on_answer_timeout(self, _now: datetime) -> None:
        self._phase_timer = None
        assert self._current is not None
        subentry_id, kind = self._current
        lock = self.locks[subentry_id]
        lock.request_point(kind).set(False)
        lock.record_miss(kind)
        if kind is RequestKind.STATE and all(
            other.state_misses >= MISSES_UNAVAILABLE for other in self.locks.values()
        ):
            self._set_link(False)
        self._phase = Phase.QUIET
        self._phase_timer = async_call_later(self.hass, QUIET_AFTER_MISS, self._next_job)

    @callback
    def _cancel_phase_timer(self) -> None:
        if self._phase_timer is not None:
            self._phase_timer()
            self._phase_timer = None
