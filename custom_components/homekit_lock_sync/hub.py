"""The shared side of HomeKit Lock Sync: the poller, the answer dimmers and the link.

One request is in flight at a time, because every lock answers on the same two dimmers.
For a request the hub resets the answer dimmer, turns the lock's request switch on and
waits for Apple to write a brightness to the dimmer. The first answer value written is
the answer and is credited to the lock that was asked. Any answer also proves an Apple
TV is running rules, which is the heartbeat.

Nothing in an answer says which lock it is for, so an answer can be credited to the
wrong lock: one that comes very late, a second one from a leftover rule set, one that
follows a request switch turned on from outside, or a value something else wrote. Four
things keep that from showing a false state or battery. A brightness that is no answer
value is ignored. A request switch turned on by anything but the poller is turned off
again. A lock takes an answer that differs from what it shows only once a second answer
says the same (synced_lock.py). And after a battery answer the next battery request is
held back for a while, so a second answer to the first one finds nothing asked.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from enum import Enum, auto
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    BATTERY_BANDS,
    BATTERY_HOLD,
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
    DOMAIN,
    ENTITY_PREFIX,
    GAP_AFTER_ANSWER,
    MISSED_REPORTS_WARN,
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

# Each lock's run of missed reports and its last report, kept across restarts.
REPORTS_STORAGE_KEY = f"{DOMAIN}.reports"
REPORTS_STORAGE_VERSION = 1
# Where the repair issue for a lock whose reports stopped sends the user.
REPORTS_LEARN_MORE_URL = "https://github.com/jharris4/ha-homekit-lock-sync#troubleshooting"


async def async_remove_reports(hass: HomeAssistant) -> None:
    """Forget the locks' missed reports, with the entry."""
    await Store(hass, REPORTS_STORAGE_VERSION, REPORTS_STORAGE_KEY).async_remove()


def brightness_to_pct(brightness: int) -> float:
    """Home Assistant brightness (0-255) to percent, as HomeKit Bridge reports it."""
    return brightness * 100 / 255


def state_answer(pct: float) -> AppleState | None:
    """The lock state a state answer stands for; None for a brightness that is no answer
    value. Apple writes whole percents. Brightness is converted to 0-255 and back on the
    way, so 25 % arrives as 25.1 %, which rounds to 25 again."""
    value = round(pct)
    return next((state for state, answer in STATE_ANSWERS.items() if answer == value), None)


def battery_answer(pct: float) -> int | None:
    """The band a battery answer stands for; None for a brightness that is no band."""
    value = round(pct)
    return value if value in BATTERY_BANDS else None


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
        # Runs while battery requests are held back after a battery answer.
        self._battery_hold_timer: CALLBACK_TYPE | None = None
        # Set while the poller turns a request switch on.
        self._asking = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._listeners: list[Callable[[], None]] = []
        self._next_job = HassJob(
            self._start_next, "homekit_lock_sync next request", cancel_on_shutdown=True
        )
        self._timeout_job = HassJob(
            self._on_answer_timeout, "homekit_lock_sync answer timeout", cancel_on_shutdown=True
        )
        self._battery_hold_job = HassJob(
            self._on_battery_hold_end,
            "homekit_lock_sync battery hold end",
            cancel_on_shutdown=True,
        )
        self._reports_store: Store[dict[str, Any]] = Store(
            hass, REPORTS_STORAGE_VERSION, REPORTS_STORAGE_KEY
        )
        # What the reports storage holds, by subentry id.
        self._reports_saved: dict[str, dict[str, Any]] = {}
        # The repair issues raised for locks whose changes arrive only as corrections.
        self._report_issues: set[str] = set()

    # --- Life cycle ---------------------------------------------------------------------

    @callback
    def async_restore_early(self) -> None:
        """Restore the locks' own status switches before the entities are added."""
        for lock in self.locks.values():
            for point in lock.own_points:
                point.async_restore_early(self.hass)

    async def async_load_reports(self) -> None:
        """Take up each lock's run of missed reports and its last report, before the
        locks start and the entities are added. A lock still at the warning raises its
        repair again, with no second warning in the log. A removed lock's record goes."""
        stored = await self._reports_store.async_load() or {}
        self._reports_saved = dict(stored.get("locks", {}))
        for lock in self.locks.values():
            if (saved := self._reports_saved.get(lock.subentry_id)) is not None:
                lock.restore_reports(saved)
            if lock.reports_late:
                _LOGGER.info(
                    "%s: its changes were arriving only through state requests when Home"
                    " Assistant last ran; the repair stays until a change arrives as a report",
                    lock.name,
                )
                self.async_reports_late(lock)
        await self._async_save_reports()

    async def _async_save_reports(self) -> None:
        """Write the reports storage if what it should hold has changed."""
        current = {
            subentry_id: stored
            for subentry_id, lock in self.locks.items()
            if (stored := lock.stored_reports()) is not None
        }
        if current != self._reports_saved:
            self._reports_saved = current
            await self._reports_store.async_save({"locks": current})

    @callback
    def async_reports_changed(self) -> None:
        """A lock's run of missed reports or its last report changed."""
        self.create_task(self._async_save_reports())

    @staticmethod
    def _reports_issue_id(lock: SyncedLock) -> str:
        return f"reports_missed_{lock.subentry_id}"

    @callback
    def async_reports_late(self, lock: SyncedLock) -> None:
        """Raise the repair for a lock whose changes arrive only as corrections."""
        issue_id = self._reports_issue_id(lock)
        self._report_issues.add(issue_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            learn_more_url=REPORTS_LEARN_MORE_URL,
            translation_key="reports_missed",
            translation_placeholders={"name": lock.name, "count": str(MISSED_REPORTS_WARN)},
        )

    @callback
    def async_reports_on_time(self, lock: SyncedLock) -> None:
        """Delete the lock's repair: a change arrived as a report again."""
        issue_id = self._reports_issue_id(lock)
        if issue_id in self._report_issues:
            self._report_issues.discard(issue_id)
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def reports_issue_raised(self, lock: SyncedLock) -> bool:
        """Whether the lock's repair is up."""
        return self._reports_issue_id(lock) in self._report_issues

    @callback
    def async_start(self) -> None:
        """Start the locks and the timers."""
        for lock in self.locks.values():
            lock.async_start(self.hass)
            # Show what the switches restored before the lock was listening.
            lock.notify()
            for kind in RequestKind:
                self._unsubs.append(
                    lock.request_point(kind).async_add_listener(
                        lambda lock=lock, kind=kind: self._on_request_point(lock, kind)
                    )
                )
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
        self._cancel_battery_hold()
        self.pinger.async_stop()
        while self._unsubs:
            self._unsubs.pop()()
        for lock in self.locks.values():
            lock.async_stop()
        self._queue.clear()
        self._current = None
        self._phase = Phase.IDLE
        self._listeners.clear()
        # A lock may be gone after a reload; one still late raises its repair again when
        # the entry loads.
        while self._report_issues:
            ir.async_delete_issue(self.hass, DOMAIN, self._report_issues.pop())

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
            if not up:
                # The home hub calls each lock when the link comes back.
                lock.reports_may_be_lost()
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
    def _next_item(self) -> tuple[str, RequestKind] | None:
        """The first queued request that may start now: battery requests are passed over
        while they are held back, and the end of the hold starts them."""
        return next(
            (
                item
                for item in self._queue
                if item[1] is not RequestKind.BATTERY or self._battery_hold_timer is None
            ),
            None,
        )

    @callback
    def _start_next(self, _now: datetime | None = None) -> None:
        self._phase_timer = None
        self._current = None
        self._phase = Phase.IDLE
        while (item := self._next_item()) is not None:
            self._queue.remove(item)
            subentry_id, kind = item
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
        self._asking = True
        try:
            point.set(True)
        finally:
            self._asking = False

    @callback
    def _on_request_point(self, lock: SyncedLock, kind: RequestKind) -> None:
        """A request switch changed. One turned on by anything but the poller is turned
        off again, with a warning, and nothing is asked.

        A request rule on the Apple side has no condition on who asked. If the home hub
        saw the switch on, it answers all the same, and that answer is credited to
        whichever lock is being asked just then. What keeps it from showing a false
        state or battery is that a lock takes a differing answer only when a second one
        agrees.
        """
        point = lock.request_point(kind)
        if not point.is_on or self._asking:
            return
        _LOGGER.warning(
            "%s: %s request switch turned on from outside; turned off again, nothing asked",
            lock.name,
            kind,
        )
        point.set(False)

    @callback
    def async_answer(self, kind: RequestKind, brightness: int) -> None:
        """A brightness was written to the answer dimmer for kind."""
        self.channels[kind].receive(brightness)
        pct = brightness_to_pct(brightness)
        current = self._current
        if self._phase is not Phase.WAITING or current is None or current[1] is not kind:
            _LOGGER.warning("Ignoring %s answer %.0f %%: nothing asked", kind, pct)
            return
        lock = self.locks[current[0]]
        state = state_answer(pct) if kind is RequestKind.STATE else None
        band = battery_answer(pct) if kind is RequestKind.BATTERY else None
        if state is None and band is None:
            # Not from an answer rule; keep waiting for the answer.
            _LOGGER.warning(
                "Ignoring %s answer %.0f %% while asking %s: not an answer value",
                kind,
                pct,
                lock.name,
            )
            return
        self._cancel_phase_timer()
        lock.request_point(kind).set(False)
        _LOGGER.debug("%s: %s answer %.0f %%", lock.name, kind, pct)
        self.last_sync = dt_util.utcnow()
        self._set_link(True)
        self._notify()
        if state is not None:
            if lock.apply_state_answer(state):
                self._ask_again(current)
        elif band is not None:
            if lock.apply_battery_answer(band):
                self._ask_again(current)
            self._cancel_battery_hold()
            self._battery_hold_timer = async_call_later(
                self.hass, BATTERY_HOLD, self._battery_hold_job
            )
        self._phase = Phase.GAP
        self._phase_timer = async_call_later(self.hass, GAP_AFTER_ANSWER, self._next_job)

    @callback
    def _on_battery_hold_end(self, _now: datetime) -> None:
        self._battery_hold_timer = None
        self._start_if_idle()

    @callback
    def _cancel_battery_hold(self) -> None:
        if self._battery_hold_timer is not None:
            self._battery_hold_timer()
            self._battery_hold_timer = None

    @callback
    def _on_answer_timeout(self, _now: datetime) -> None:
        self._phase_timer = None
        assert self._current is not None
        subentry_id, kind = self._current
        lock = self.locks[subentry_id]
        lock.request_point(kind).set(False)
        if lock.record_miss(kind):
            self._ask_again(self._current)
        if kind is RequestKind.STATE and all(
            other.state_misses >= MISSES_UNAVAILABLE for other in self.locks.values()
        ):
            self._set_link(False)
        self._phase = Phase.QUIET
        self._phase_timer = async_call_later(self.hass, QUIET_AFTER_MISS, self._next_job)

    @callback
    def _ask_again(self, item: tuple[str, RequestKind]) -> None:
        """Make the request that just ended the next one: after the pause that follows
        an answer (for battery, the hold), or the quiet wait that follows a miss."""
        if item not in self._queue:
            self._queue.insert(0, item)

    @callback
    def _cancel_phase_timer(self) -> None:
        if self._phase_timer is not None:
            self._phase_timer()
            self._phase_timer = None
