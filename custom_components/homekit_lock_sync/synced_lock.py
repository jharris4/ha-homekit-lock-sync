"""One lock that is paired to Apple Home and reached through HomeKit Bridge."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .command_key import CommandKey
from .const import (
    BATTERY_STALE_INTERVALS,
    CONF_APPLE_NAME,
    CONF_DEVICE_ID,
    CONF_HOMECLAW_ID,
    CONF_KEY,
    CONF_LOCK_ENTITY,
    CONF_NAME,
    CONF_STATUS_ENTITY,
    CONF_UNLOCK_ENTITY,
    CONFIRM_ASKS,
    CONFIRMED_END_AFTER,
    ENTITY_PREFIX,
    KEY_LEAD,
    MISSED_REPORTS_WARN,
    MISSES_UNAVAILABLE,
    SETTLE_TIME,
    AppleState,
    Command,
    RequestKind,
)
from .points import AdoptedPoint, OwnPoint, Point
from .reachability import LockReach

if TYPE_CHECKING:
    from .hub import Hub

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Report:
    """What the status, jammed and unknown switches say together."""

    locked: bool | None
    jammed: bool = False
    unknown: bool = False


class SyncedLock:
    """State, commands, requests and battery for one lock."""

    def __init__(self, hub: Hub, subentry: ConfigSubentry) -> None:
        data = subentry.data
        self.hub = hub
        self.subentry_id = subentry.subentry_id
        self.name: str = data[CONF_NAME]
        self.key: str = data[CONF_KEY]
        self.apple_name: str = data[CONF_APPLE_NAME]
        self.homeclaw_id: str | None = data.get(CONF_HOMECLAW_ID)

        self.status = self._point(data.get(CONF_STATUS_ENTITY), "status", "status", True)
        # Apple's jammed and unknown each have a switch of their own, only beside the
        # integration's own status switch: an adopted status helper is written by the Home
        # app automations, which carry locked and not locked only.
        self.jammed: OwnPoint | None = None
        self.unknown: OwnPoint | None = None
        if not self.status.adopted:
            self.jammed = self._own("jammed", "jammed", restore=True, initial=False)
            self.unknown = self._own("unknown", "unknown", restore=True, initial=False)
        self.lock_command = self._point(data.get(CONF_LOCK_ENTITY), "lock", "action lock")
        self.unlock_command = self._point(
            data.get(CONF_UNLOCK_ENTITY), "unlock", "action unlock"
        )
        # The key the Apple rules on this lock's own command switches check. An adopted
        # command helper has no rule from the Mac script, so no key.
        self.command_key: CommandKey | None = None
        if not (self.lock_command.adopted and self.unlock_command.adopted):
            self.command_key = CommandKey(
                name=f"{self.name} Lock command key",
                object_id=f"{ENTITY_PREFIX}{self.key}_command_key",
                unique_id=f"{self.subentry_id}-command_key",
            )
        self.state_request = self._own("state_request", "state request")
        self.battery_request = self._own("battery_request", "battery request")
        # The reachability check, for a lock with a device id while the check is on.
        device_id: str | None = data.get(CONF_DEVICE_ID)
        self.reach: LockReach | None = (
            LockReach(device_id) if device_id and hub.reach_interval.total_seconds() > 0 else None
        )

        self.pending: Command | None = None
        self._command_timer: CALLBACK_TYPE | None = None
        # Runs from the key being set until the command switch turns on.
        self._lead_timer: CALLBACK_TYPE | None = None
        self._lead_job = HassJob(
            self._on_key_lead, f"homekit_lock_sync {self.key} key lead", cancel_on_shutdown=True
        )
        # Set while the integration turns one of its own command switches on.
        self._turning_on = False
        # For a command whose target state the lock showed when it began: when it may end
        # once it is confirmed, and the timer that ends it then.
        self._end_not_before: datetime | None = None
        self._confirmed_timer: CALLBACK_TYPE | None = None
        self._confirmed_job = HassJob(
            self._on_confirmed_end,
            f"homekit_lock_sync {self.key} confirmed end",
            cancel_on_shutdown=True,
        )
        self.state_misses = 0
        self.answered_since_start = False
        self.battery: int | None = None
        self.battery_at: datetime | None = None
        # A battery answer that differed from what the sensor shows and waits for a
        # second one that says the same, and how often in a row the lock has been asked
        # again for it.
        self._battery_doubt: int | None = None
        self._battery_asked_again = 0
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._command_timeout_job = HassJob(
            self._on_command_timeout,
            f"homekit_lock_sync {self.key} command timeout",
            cancel_on_shutdown=True,
        )
        # The report the lock acts on and shows, once the switches have settled; None
        # until the lock starts.
        self._settled: Report | None = None
        self._settle_timer: CALLBACK_TYPE | None = None
        self._settle_job = HassJob(
            self._on_settled, f"homekit_lock_sync {self.key} settled", cancel_on_shutdown=True
        )
        # Set while the integration writes the switches itself, which needs no settling.
        self._writing = False
        # A state answer that differed from what the lock shows and waits for a second
        # one that says the same.
        self._doubt: AppleState | None = None
        # How often in a row the lock has been asked again at once for that second one.
        self._asked_again = 0
        # Changes in a row that reached Home Assistant only as a correction by a state
        # answer, with no report from Apple between them; kept across restarts.
        self.missed_reports = 0
        # The last report from Apple that changed what the lock shows; kept across
        # restarts.
        self.last_report_at: datetime | None = None
        # Set while reports may have been lost for a reason other than a home hub that
        # stopped getting the lock's notifications (Home Assistant not running, the link
        # down, the lock unavailable or unreachable): the next correction is not
        # counted. Cleared by the next answer the lock takes while it is reachable.
        self._reports_may_be_lost = True
        # For an adopted status helper: the value a state answer is writing to it, so
        # the helper's change to that value is not taken for a report from Apple.
        self._own_write: bool | None = None

    # --- Points -------------------------------------------------------------------------

    def _own(
        self, suffix: str, label: str, restore: bool = False, initial: bool | None = None
    ) -> OwnPoint:
        return OwnPoint(
            suffix=suffix,
            name=f"{self.name} Lock {label}",
            object_id=f"{ENTITY_PREFIX}{self.key}_{suffix}",
            unique_id=f"{self.subentry_id}-{suffix}",
            restore=restore,
            initial=initial,
        )

    def _point(
        self, adopted: str | None, suffix: str, label: str, restore: bool = False
    ) -> Point:
        if adopted:
            return AdoptedPoint(self.hub.hass, adopted)
        return self._own(suffix, label, restore)

    @property
    def report_points(self) -> list[Point]:
        """The points Apple writes the lock's state to."""
        return [p for p in (self.status, self.jammed, self.unknown) if p is not None]

    @property
    def points(self) -> list[Point]:
        """Every point of this lock."""
        return [
            *self.report_points,
            self.lock_command,
            self.unlock_command,
            self.state_request,
            self.battery_request,
        ]

    @property
    def own_points(self) -> list[OwnPoint]:
        """The points that need a switch entity of this integration."""
        return [p for p in self.points if isinstance(p, OwnPoint)]

    def request_point(self, kind: RequestKind) -> OwnPoint:
        """The request switch for kind."""
        return self.state_request if kind is RequestKind.STATE else self.battery_request

    def _command_point(self, command: Command) -> Point:
        return self.lock_command if command is Command.LOCK else self.unlock_command

    # --- Life cycle ---------------------------------------------------------------------

    @callback
    def async_start(self, hass: HomeAssistant) -> None:
        """Start watching the points."""
        for point in self.points:
            point.async_start(hass)
        self._settled = self._read()
        for point in self.report_points:
            self._unsubs.append(point.async_add_listener(self._on_report_point))
        for command in Command:
            self._unsubs.append(
                self._command_point(command).async_add_listener(
                    lambda command=command: self._on_command_point(command)
                )
            )
        # An adopted helper restores its own state; never leave a command on after a
        # restart.
        for command in Command:
            point = self._command_point(command)
            if point.adopted and point.is_on:
                self.hub.create_task(point.async_set(False))
        # After a reload HomeKit Bridge may still hold the key of a command that was
        # pending; at a restart this changes nothing on the Apple side.
        if self.command_key is not None:
            self.command_key.clear()

    @callback
    def async_stop(self) -> None:
        """Stop timers and listeners."""
        self._cancel_command_timer()
        self._cancel_lead_timer()
        self._cancel_confirmed_timer()
        self._cancel_settle_timer()
        while self._unsubs:
            self._unsubs.pop()()
        for point in self.points:
            point.async_stop()
        self._listeners.clear()

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call listener whenever anything the entities show changes."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def notify(self) -> None:
        """Tell the entities to write their state."""
        for listener in list(self._listeners):
            listener()

    # --- What the lock reports -----------------------------------------------------------

    @property
    def settles(self) -> bool:
        """True when Apple writes three switches for one report, which then have to settle;
        an adopted status helper is one switch and is shown as it changes."""
        return self.jammed is not None

    def _read(self) -> Report:
        """What the switches say now."""
        return Report(
            locked=self.status.is_on,
            jammed=bool(self.jammed is not None and self.jammed.is_on),
            unknown=bool(self.unknown is not None and self.unknown.is_on),
        )

    @property
    def report(self) -> Report:
        """The report the lock shows: the settled one, or before the lock has started
        (when the entities are first written) what the restored switches say."""
        if not self.settles or self._settled is None:
            return self._read()
        return self._settled

    @callback
    def _on_report_point(self) -> None:
        """Apple (or anything but this integration) wrote a status, jammed or unknown
        switch. Wait until the switches have been quiet for SETTLE_TIME, so the lock goes
        from the old state to the new one without passing through a third."""
        if self._writing:
            return
        if not self.settles:
            report = self._read()
            # The helper changing to the value a state answer wrote is that write, not a
            # report from Apple.
            own = self._own_write is not None and report.locked is self._own_write
            if own:
                self._own_write = None
            self._take(report, from_apple=not own)
            return
        self._cancel_settle_timer()
        self._settle_timer = async_call_later(self.hub.hass, SETTLE_TIME, self._settle_job)

    @callback
    def _on_settled(self, _now: datetime) -> None:
        self._settle_timer = None
        self._take(self._read(), from_apple=True)

    @callback
    def _cancel_settle_timer(self) -> None:
        if self._settle_timer is not None:
            self._settle_timer()
            self._settle_timer = None

    @callback
    def _take(self, report: Report, from_apple: bool) -> None:
        """Act on a new report and show it. from_apple: written by Apple (or anything but
        this integration), not by a state answer."""
        old, self._settled = self._settled, report
        # A report is a change from one state to another. An adopted helper that turns
        # unavailable, or comes back, says nothing about Apple.
        if (
            from_apple
            and old is not None
            and report != old
            and old.locked is not None
            and report.locked is not None
        ):
            self._note_report()
        # What the lock shows is settled anew, so a state answer waiting for its second
        # one starts over.
        self._doubt = None
        self._asked_again = 0
        newly_jammed = report.jammed and not (old is not None and old.jammed)
        newly_unknown = report.unknown and not (old is not None and old.unknown)
        if self.pending is not None and newly_jammed:
            # The jam is the answer to the command: end it now, with no state request.
            command = self.pending
            _LOGGER.warning("%s: jammed while %sing; command ended", self.name, command)
            self._end(command)
        elif newly_jammed:
            _LOGGER.warning("%s: jammed", self.name)
        elif self.pending is not None and self._reached(self.pending):
            self._end_reached(self.pending)
        if newly_unknown:
            _LOGGER.info("%s: unknown", self.name)
        self.notify()

    # --- Missed reports -------------------------------------------------------------------

    @property
    def reports_late(self) -> bool:
        """True while the lock's last MISSED_REPORTS_WARN changes or more reached Home
        Assistant only as corrections by a state answer."""
        return self.missed_reports >= MISSED_REPORTS_WARN

    @callback
    def reports_may_be_lost(self) -> None:
        """Reports may be lost now for a reason other than a home hub: do not count the
        next correction."""
        self._reports_may_be_lost = True

    @callback
    def _note_report(self) -> None:
        """A change reached Home Assistant as a report from Apple."""
        was_late = self.reports_late
        self.last_report_at = dt_util.utcnow()
        self.missed_reports = 0
        if was_late:
            _LOGGER.info("%s: a change arrived as a report again", self.name)
            self.hub.async_reports_on_time(self)
        self.hub.async_reports_changed()

    @callback
    def _note_correction(self, counted: bool) -> None:
        """A state answer the lock takes changes what it shows: the change's report was
        missed."""
        if not counted:
            _LOGGER.debug(
                "%s: corrected by a state answer; not counted, reports may have been lost",
                self.name,
            )
            return
        self.missed_reports += 1
        _LOGGER.debug(
            "%s: corrected by a state answer; %s in a row", self.name, self.missed_reports
        )
        if self.missed_reports == MISSED_REPORTS_WARN:
            _LOGGER.warning(
                "%s: its last %s changes reached Home Assistant only through state requests,"
                " not as reports from Apple Home; a home hub may have stopped getting the"
                " lock's notifications",
                self.name,
                MISSED_REPORTS_WARN,
            )
            self.hub.async_reports_late(self)
        self.hub.async_reports_changed()

    def stored_reports(self) -> dict[str, Any] | None:
        """What is kept across restarts; None when there is nothing to keep."""
        if not self.missed_reports and self.last_report_at is None:
            return None
        return {
            "missed_reports": self.missed_reports,
            "last_report_at": (
                self.last_report_at.isoformat() if self.last_report_at is not None else None
            ),
        }

    @callback
    def restore_reports(self, stored: dict[str, Any]) -> None:
        """Take up what was kept."""
        try:
            self.missed_reports = max(0, int(stored.get("missed_reports") or 0))
        except (TypeError, ValueError):
            self.missed_reports = 0
        at = stored.get("last_report_at")
        self.last_report_at = dt_util.parse_datetime(at) if isinstance(at, str) else None

    # --- What the entities show ---------------------------------------------------------

    @property
    def is_locked(self) -> bool | None:
        """Locked when status is on, unlocked when off, None (unknown) while Apple reports
        unknown or before the status has a value."""
        report = self.report
        return None if report.unknown else report.locked

    @property
    def is_jammed(self) -> bool:
        """True while Apple reports the lock jammed."""
        return self.report.jammed

    @property
    def available(self) -> bool:
        """Unavailable while the link is down, this lock has stopped answering, or it
        does not answer pings. A home hub answers state requests from the state it holds
        even for a lock that has gone silent, so only the ping sees that."""
        return (
            self.hub.link is not False
            and self.state_misses < MISSES_UNAVAILABLE
            and not self.unreachable
        )

    @property
    def unreachable(self) -> bool:
        """True after the reachability check has failed often enough in a row, for a
        lock that has answered a ping before."""
        return self.reach is not None and self.reach.reachable is False

    @property
    def battery_available(self) -> bool:
        """Unavailable after BATTERY_STALE_INTERVALS intervals without a battery answer."""
        if self.battery_at is None:
            return True
        limit = self.hub.battery_interval * BATTERY_STALE_INTERVALS
        return dt_util.utcnow() - self.battery_at <= limit

    # --- Commands -----------------------------------------------------------------------

    def _keyed(self, command: Command) -> bool:
        """True when the command goes through one of the lock's own switches, whose Apple
        rule checks the key."""
        return not self._command_point(command).adopted

    async def async_command(self, command: Command) -> None:
        """Ask the Apple side to lock or unlock."""
        point = self._command_point(command)
        if self.pending is not None and self.pending is not command:
            await self._command_point(self.pending).async_set(False)
        self._begin(command)
        # Make sure the switch turns on, which is what the Apple automation fires on.
        if point.is_on:
            await point.async_set(False)
        if not self._keyed(command):
            self._release_key()
            await point.async_set(True)
            return
        # Set the key first; the switch turns on once the key has had time to reach
        # Apple.
        assert self.command_key is not None
        self.command_key.hold(command)
        self._lead_timer = async_call_later(self.hub.hass, KEY_LEAD, self._lead_job)

    @callback
    def _on_key_lead(self, _now: datetime) -> None:
        self._lead_timer = None
        command = self.pending
        if command is None or not self._keyed(command):
            return
        point = self._command_point(command)
        assert isinstance(point, OwnPoint)
        self._turning_on = True
        try:
            point.set(True)
        finally:
            self._turning_on = False

    @callback
    def _begin(self, command: Command) -> None:
        """Start following command, in place of any other.

        A command whose target state the lock already shows, with no other command
        pending, goes to Apple all the same, since what the lock shows may be stale; and
        the lock's state is asked for, so an answer that agrees can end it without
        waiting for the timeout.
        """
        fresh = self.pending is None
        self.pending = command
        self._cancel_command_timer()
        self._cancel_lead_timer()
        self._cancel_confirmed_timer()
        self._end_not_before = None
        self._command_timer = async_call_later(
            self.hub.hass, self.hub.command_timeout, self._command_timeout_job
        )
        if fresh and self._reached(command):
            self._end_not_before = dt_util.utcnow() + CONFIRMED_END_AFTER
            _LOGGER.debug("%s: already shown %sed; asking for its state", self.name, command)
            self.hub.async_request(self, RequestKind.STATE)
        self.notify()

    @callback
    def _on_command_point(self, command: Command) -> None:
        """A command switch turned on.

        One of the lock's own, turned on by anything but the lock itself: turned off
        again, and no command starts. Its Apple rule checks the key, which only the lock
        sets, so the door does not move.

        An adopted helper turned on by something else (the Home app automations it came
        with, a script) is followed like one of our own commands, so it is reset too.
        """
        point = self._command_point(command)
        if not point.is_on:
            return
        if isinstance(point, OwnPoint):
            if not self._turning_on:
                _LOGGER.warning(
                    "%s: %s switch turned on from outside; turned off again, no command sent",
                    self.name,
                    command,
                )
                point.set(False)
            return
        if self.pending is not command:
            if self.pending is not None:
                self.hub.create_task(self._command_point(self.pending).async_set(False))
            self._release_key()
            self._begin(command)

    def _reached(self, command: Command) -> bool:
        report = self.report
        return not report.jammed and self.is_locked is (command is Command.LOCK)

    @callback
    def _end_reached(self, command: Command) -> None:
        """The lock shows command's target state. End the command, or, for one that began
        with that state shown, end it CONFIRMED_END_AFTER after it began if that is
        later."""
        if self._end_not_before is not None:
            wait = self._end_not_before - dt_util.utcnow()
            if wait > timedelta(0):
                if self._confirmed_timer is None:
                    self._confirmed_timer = async_call_later(
                        self.hub.hass, wait, self._confirmed_job
                    )
                return
            _LOGGER.debug("%s: %s confirmed", self.name, command)
        self._end(command)

    @callback
    def _on_confirmed_end(self, _now: datetime) -> None:
        self._confirmed_timer = None
        command = self.pending
        if command is not None and self._reached(command):
            _LOGGER.debug("%s: %s confirmed", self.name, command)
            self._end(command)
            self.notify()

    @callback
    def _end(self, command: Command) -> None:
        """End a pending command before its timeout."""
        self.pending = None
        self._end_not_before = None
        self._cancel_command_timer()
        self._cancel_lead_timer()
        self._cancel_confirmed_timer()
        self._release_key()
        self.hub.create_task(self._command_point(command).async_set(False))

    @callback
    def _on_command_timeout(self, _now: datetime) -> None:
        self._command_timer = None
        command = self.pending
        if command is None:
            return
        self.pending = None
        self._end_not_before = None
        self._cancel_lead_timer()
        self._cancel_confirmed_timer()
        self._release_key()
        self.hub.create_task(self._command_point(command).async_set(False))
        if self._reached(command):
            # Already in the asked-for state, so the lock did not move and the status
            # did not change.
            _LOGGER.debug("%s: %s needed no change", self.name, command)
        else:
            _LOGGER.warning(
                "%s: %s not confirmed within %s s; asking for its state",
                self.name,
                command,
                int(self.hub.command_timeout.total_seconds()),
            )
            self.hub.async_request(self, RequestKind.STATE)
        self.notify()

    @callback
    def _cancel_command_timer(self) -> None:
        if self._command_timer is not None:
            self._command_timer()
            self._command_timer = None

    @callback
    def _cancel_confirmed_timer(self) -> None:
        if self._confirmed_timer is not None:
            self._confirmed_timer()
            self._confirmed_timer = None

    @callback
    def _cancel_lead_timer(self) -> None:
        if self._lead_timer is not None:
            self._lead_timer()
            self._lead_timer = None

    @callback
    def _release_key(self) -> None:
        """Put the key at rest, if a command holds it."""
        if self.command_key is not None and self.command_key.held is not None:
            self.command_key.clear()

    @callback
    def async_release_key(self) -> None:
        """The entry is unloading: stop a command that has not reached its switch, and
        leave no key set on the Apple side."""
        self._cancel_lead_timer()
        self._release_key()

    # --- Answers ------------------------------------------------------------------------

    def _report_for(self, state: AppleState) -> Report:
        """What the lock shows once it has taken state as an answer. An adopted status
        helper holds locked or not locked only."""
        locked = state is AppleState.LOCKED
        if not self.settles:
            return Report(locked=locked)
        return Report(
            locked=locked,
            jammed=state is AppleState.JAMMED,
            unknown=state is AppleState.UNKNOWN,
        )

    @callback
    def apply_state_answer(self, state: AppleState) -> bool:
        """A state answer was credited to this lock. Return True when the lock is to be
        asked again at once.

        An answer that says what the lock shows is taken. One that differs changes
        nothing by itself: it is kept, the lock is asked again, and the answer is taken
        when the next one says the same. An answer can be credited to the wrong lock, or
        be read before a change and arrive after its report, and either would otherwise
        show a false state until the next round. Until it is taken, a differing answer
        also does not end a run of missed requests.

        An answer that arrives while a report is settling is not judged at all: the lock
        is asked again, and by then the report shows.
        """
        settling = self._settle_timer is not None
        if settling or (self._report_for(state) != self.report and state is not self._doubt):
            if not settling:
                self._doubt = state
            if self._asked_again >= CONFIRM_ASKS:
                self._asked_again = 0
                _LOGGER.warning(
                    "%s: state answers still differ after asking %s times in a row;"
                    " left until the next round",
                    self.name,
                    CONFIRM_ASKS + 1,
                )
                return False
            self._asked_again += 1
            if settling:
                _LOGGER.info(
                    "%s: state answer %s while a report settles; asking again", self.name, state
                )
            else:
                _LOGGER.info(
                    "%s: state answer %s differs from what the lock shows; asking again",
                    self.name,
                    state,
                )
            return True
        self._doubt = None
        self._asked_again = 0
        # An answer that changes what the lock shows is a correction: the change's report
        # never came. Counted unless reports may have been lost for another reason. A
        # lock that showed no state (a new one, or an adopted helper that is unavailable
        # or gone) had no report to miss.
        if self.report.locked is not None and self._report_for(state) != self.report:
            self._note_correction(counted=not self._reports_may_be_lost)
        # While the lock is unreachable a home hub answers from the state it holds, so
        # an answer then says nothing about the reports to come when the lock is back.
        if not self.unreachable:
            self._reports_may_be_lost = False
        if self.state_misses >= MISSES_UNAVAILABLE:
            _LOGGER.info("%s: answering again", self.name)
        self.state_misses = 0
        first = not self.answered_since_start
        self.answered_since_start = True
        locked = state is AppleState.LOCKED
        if self.jammed is not None and self.unknown is not None:
            # Own switches: write all three, then show the result once, without settling.
            assert isinstance(self.status, OwnPoint)
            self._cancel_settle_timer()
            self._writing = True
            try:
                self.status.set(locked)
                self.jammed.set(state is AppleState.JAMMED)
                self.unknown.set(state is AppleState.UNKNOWN)
            finally:
                self._writing = False
            self._take(self._read(), from_apple=False)
        else:
            # An adopted status helper: locked or not locked; its listener shows it, and
            # knows the change for this write.
            self._own_write = locked if self.status.is_on is not locked else None
            self.hub.create_task(self._async_write_status(locked))
            # A helper that does not change does not run its listener.
            if (
                self.pending is not None
                and self.status.is_on is locked
                and self._reached(self.pending)
            ):
                self._end_reached(self.pending)
        if first:
            self.hub.async_request(self, RequestKind.BATTERY)
        self.notify()
        return False

    async def _async_write_status(self, locked: bool) -> None:
        """Write an adopted status helper for a state answer. A write that fails changes
        nothing, so the helper's next change to that value is not this write."""
        try:
            await self.status.async_set(locked)
        except Exception as err:  # noqa: BLE001
            # An adopted switch can belong to any integration, so anything can be raised.
            self._own_write = None
            _LOGGER.warning("%s: the status helper could not be written: %r", self.name, err)

    @callback
    def apply_battery_answer(self, band: int) -> bool:
        """A battery answer was credited to this lock. Return True when the lock is to
        be asked again, once battery requests are no longer held back.

        As with a state answer, one that differs from what the sensor shows, the first
        one ever included, is taken only when the next one says the same.
        """
        if band not in (self.battery, self._battery_doubt):
            if self._battery_asked_again >= CONFIRM_ASKS:
                _LOGGER.info(
                    "%s: battery answers still differ after asking %s times in a row;"
                    " left until the next round",
                    self.name,
                    CONFIRM_ASKS + 1,
                )
                self._drop_battery_doubt()
                return False
            self._battery_doubt = band
            self._battery_asked_again += 1
            _LOGGER.info(
                "%s: battery answer %s %% differs from what the sensor shows; asking again",
                self.name,
                band,
            )
            return True
        self._drop_battery_doubt()
        self.battery = band
        self.battery_at = dt_util.utcnow()
        self.notify()
        return False

    @callback
    def _drop_battery_doubt(self) -> None:
        """The next round is hours away, so a kept answer is not carried over to it."""
        self._battery_doubt = None
        self._battery_asked_again = 0

    @callback
    def record_miss(self, kind: RequestKind) -> bool:
        """Count an unanswered request. Only state requests count towards availability.

        Return True when the lock is to be asked again after the quiet wait, not at the
        next round: a state answer waits for its second one, so what the lock shows is
        in doubt, and one more miss makes the lock unavailable.
        """
        if kind is not RequestKind.STATE:
            _LOGGER.info("%s: battery request not answered", self.name)
            self._drop_battery_doubt()
            return False
        self.state_misses += 1
        if self.state_misses == MISSES_UNAVAILABLE:
            # Unanswered requests may mean no home hub ran the lock's rules, reports
            # included.
            self.reports_may_be_lost()
            _LOGGER.warning(
                "%s: %s state requests in a row not answered; unavailable",
                self.name,
                MISSES_UNAVAILABLE,
            )
        else:
            _LOGGER.info("%s: state request not answered", self.name)
        self.notify()
        return self._doubt is not None and self.state_misses < MISSES_UNAVAILABLE
