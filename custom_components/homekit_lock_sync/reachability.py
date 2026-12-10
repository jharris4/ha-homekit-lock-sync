"""Reachability over Thread: a ping to each lock.

A state answer proves only that a home hub ran the lock's rule. The hubs answer from the
state they hold, also for a lock that has gone silent (batteries out, out of range), so
the state requests cannot see a dead lock. A ping reaches the lock itself.

Each lock advertises a `_hap._udp` record through the Thread border routers. The record
carries the lock's HomeKit device id (`id=`), which does not change, and an address in
the Thread network's prefix, which can change when the border routers choose another
prefix. So the address is looked up again before every check, in Home Assistant's own
zeroconf cache, by device id. The instance name last seen is tried first, but a name is
never trusted on its own: names can change too.

A check sends one ping at a time, each waiting the ping timeout, up to the ping count,
and stops at the first reply. Every lock with a check is checked at the same time, once
a round. Two failed checks in a row make a lock unreachable, and one reply brings it
back.

A failed check counts against a lock only when there is reason to think the fault is
the lock's. Without that, the lock keeps the conclusion it had:

- A check with no address to ping, or whose pings could not be sent at all, says
  nothing about the lock. Nothing is counted and the lock's sensor is unavailable.
- A lock that has never answered a ping is not made unreachable by failed checks: a
  route from Home Assistant to that lock has never been seen to work. Its sensor stays
  unknown, and after two rounds a warning and a repair issue say so.
- If no lock answers in a round, and at least two of the locks that failed were
  reachable until then, the fault is more likely Home Assistant's own route into Thread
  than those locks at once: the failures do not count, and the reachability sensors go
  unavailable. A lock that never answered or was already unreachable is no such witness.

Each lock's last instance name and address, whether it has ever answered, and whether
it is unreachable are kept in Home Assistant's storage, so a restart or a reload starts
from what was known: a lock that went silent is still pinged at its last address after
its record has left the network, and an unreachable lock stays unreachable until it
answers.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
import logging
from typing import TYPE_CHECKING, Any

from icmplib import ICMPLibError, async_ping
from zeroconf import BadTypeInNameException, Zeroconf, current_time_millis
from zeroconf.asyncio import AsyncServiceInfo, IPVersion

from homeassistant.components import zeroconf
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    FAILS_UNREACHABLE,
    HAP_UDP_TYPE,
    HOMEKIT_CATEGORY_LOCK,
    RECORD_REQUEST_TIMEOUT,
    STARTUP_DELAY,
)

if TYPE_CHECKING:
    from .hub import Hub
    from .synced_lock import SyncedLock

_LOGGER = logging.getLogger(__name__)

_CLASS_IN = 1
_TYPE_PTR = 12

STORAGE_KEY = f"{DOMAIN}.reachability"
STORAGE_VERSION = 1
# Where the repair issue for a lock that has never answered a ping sends the user.
LEARN_MORE_URL = "https://github.com/jharris4/ha-homekit-lock-sync#reachability-over-thread"


# --- The records ------------------------------------------------------------------------


@dataclass(frozen=True)
class HapRecord:
    """What one `_hap._udp` record says."""

    instance: str
    device_id: str
    model: str | None
    category: str | None
    # The first IPv6 address that is not link-local, or None.
    address: str | None

    @classmethod
    def from_info(cls, info: AsyncServiceInfo) -> HapRecord | None:
        """The record, or None for one without a device id."""
        properties = info.decoded_properties
        if not (device_id := properties.get("id")):
            return None
        return cls(
            instance=info.get_name(),
            device_id=device_id,
            model=properties.get("md"),
            category=properties.get("ci"),
            address=_address(info),
        )

    def has_id(self, device_id: str) -> bool:
        """Device ids are compared ignoring case."""
        return self.device_id.casefold() == device_id.casefold()

    @property
    def label(self) -> str:
        return f"{self.instance} · {self.model or '?'} · {self.device_id}"


def _address(info: AsyncServiceInfo) -> str | None:
    for address in info.ip_addresses_by_version(IPVersion.V6Only):
        if not address.is_link_local:
            return str(address).split("%", 1)[0]
    return None


def _full_name(instance: str) -> str:
    return f"{instance}.{HAP_UDP_TYPE}"


async def _async_zc(hass: HomeAssistant) -> Zeroconf:
    """Home Assistant's shared zeroconf instance, whose browser keeps the cache filled."""
    return (await zeroconf.async_get_async_instance(hass)).zeroconf


def _names(zc: Zeroconf, first: str | None = None) -> list[str]:
    """The full names of the `_hap._udp` records in the cache, `first` (an instance
    name) at the front."""
    names = list(
        dict.fromkeys(
            record.alias
            for record in zc.cache.async_all_by_details(HAP_UDP_TYPE, _TYPE_PTR, _CLASS_IN)
        )
    )
    if first is not None:
        wanted = _full_name(first).casefold()
        names.sort(key=lambda name: name.casefold() != wanted)
    return names


def _info(name: str) -> AsyncServiceInfo | None:
    try:
        return AsyncServiceInfo(HAP_UDP_TYPE, name)
    except BadTypeInNameException:
        return None


async def _async_request(zc: Zeroconf, info: AsyncServiceInfo) -> None:
    """Ask the network for a record that is not complete in the cache."""
    await info.async_request(zc, RECORD_REQUEST_TIMEOUT.total_seconds() * 1000)


async def async_lock_records(hass: HomeAssistant) -> list[HapRecord]:
    """Every door lock's record in the cache (`ci=6`), sorted by instance name."""
    zc = await _async_zc(hass)
    now = current_time_millis()
    infos: list[AsyncServiceInfo] = []
    incomplete: list[AsyncServiceInfo] = []
    for name in _names(zc):
        if (info := _info(name)) is None:
            continue
        infos.append(info)
        if not info.load_from_cache(zc, now):
            incomplete.append(info)
    if incomplete:
        await asyncio.gather(*(_async_request(zc, info) for info in incomplete))
    records = [
        record
        for info in infos
        if (record := HapRecord.from_info(info)) is not None
        and record.category == HOMEKIT_CATEGORY_LOCK
    ]
    return sorted(records, key=lambda record: record.instance.casefold())


async def async_find_record(
    hass: HomeAssistant, device_id: str, last_instance: str | None
) -> HapRecord | None:
    """The record with this device id, or None if the cache has none.

    The instance last seen is read first. A record is asked for on the network only if
    the cache holds its text but not its address and the text has this device id, or if
    the cache does not hold its text at all.
    """
    zc = await _async_zc(hass)
    now = current_time_millis()
    unread: list[AsyncServiceInfo] = []
    for name in _names(zc, last_instance):
        if (info := _info(name)) is None:
            continue
        complete = info.load_from_cache(zc, now)
        if not info.decoded_properties:
            unread.append(info)
            continue
        record = HapRecord.from_info(info)
        if record is None or not record.has_id(device_id):
            continue
        if not complete:
            await _async_request(zc, info)
            record = HapRecord.from_info(info)
        return record
    for info in unread:
        await _async_request(zc, info)
        if (record := HapRecord.from_info(info)) is not None and record.has_id(device_id):
            return record
    return None


# --- The ping ---------------------------------------------------------------------------


async def async_socket_kind() -> bool | None:
    """Which ICMP socket can be opened, found the way Home Assistant's Ping integration
    does: True for a raw socket, False for an unprivileged one, None for neither."""
    for privileged in (True, False):
        try:
            await async_ping("127.0.0.1", count=0, timeout=0, privileged=privileged)
        except ICMPLibError as err:
            _LOGGER.debug("No ICMP socket with privileged=%s: %s", privileged, err)
            continue
        _LOGGER.debug("Pinging with privileged=%s", privileged)
        return privileged
    return None


class Check(Enum):
    """What one check of one lock found."""

    REPLY = "reply"
    # At least one ping was sent and none was answered.
    NO_REPLY = "no reply"
    # No ping could be sent: a fault on Home Assistant's side, such as no route.
    NOT_SENT = "not sent"
    # No address is known for the lock.
    NO_ADDRESS = "no address"


# The results that say nothing about the lock.
_NO_EVIDENCE = (Check.NOT_SENT, Check.NO_ADDRESS)


class LockReach:
    """What one lock's checks have found. The instance, the address, whether the lock
    has ever replied and whether it is unreachable are kept across restarts."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.instance: str | None = None
        # The last address seen.
        self.address: str | None = None
        # True once the lock has answered a ping, ever.
        self.replied = False
        # The last reply since start.
        self.last_reply: datetime | None = None
        self.failed_checks = 0
        # True once a check has pinged and was counted, or once an unreachable lock was
        # restored at start.
        self.checked = False
        # What the last check found; None before the first.
        self.last: Check | None = None
        # Rounds since start without a reply, while the lock has never replied.
        self.rounds_never_replied = 0

    @property
    def reachable(self) -> bool | None:
        """None until the lock has replied once, ever, and until the first counted check
        since start; False after FAILS_UNREACHABLE failed checks in a row; otherwise
        True, also after a single failed check."""
        if not self.replied or not self.checked:
            return None
        return self.failed_checks < FAILS_UNREACHABLE

    def stored(self) -> dict[str, Any]:
        """What is kept across restarts."""
        return {
            "device_id": self.device_id,
            "instance": self.instance,
            "address": self.address,
            "replied": self.replied,
            "unreachable": self.reachable is False,
        }

    def restore(self, stored: dict[str, Any]) -> None:
        """Take up what was kept, unless it is about another device id."""
        if str(stored.get("device_id", "")).casefold() != self.device_id.casefold():
            return
        self.instance = stored.get("instance")
        self.address = stored.get("address")
        self.replied = bool(stored.get("replied"))
        if self.replied and stored.get("unreachable"):
            self.failed_checks = FAILS_UNREACHABLE
            self.checked = True


async def async_remove_stored(hass: HomeAssistant) -> None:
    """Forget what the checks have found, with the entry."""
    await Store(hass, STORAGE_VERSION, STORAGE_KEY).async_remove()


class Pinger:
    """Runs the rounds of checks for every lock that has one."""

    def __init__(
        self, hub: Hub, interval: timedelta, ping_timeout: timedelta, ping_count: int
    ) -> None:
        self.hub = hub
        self.hass = hub.hass
        self.interval = interval
        self.ping_timeout = ping_timeout
        self.ping_count = ping_count
        # True or False once a socket kind is found; None if none can be opened.
        self.privileged: bool | None = None
        # Set when no lock answered and two or more that were reachable failed in the
        # same round, until that is no longer so.
        self.route_down = False
        # Set while some lock's pings cannot be sent.
        self.send_down = False
        self._store: Store[dict[str, Any]] = Store(self.hass, STORAGE_VERSION, STORAGE_KEY)
        # What the storage holds, by subentry id.
        self._saved: dict[str, dict[str, Any]] = {}
        # The repair issues raised for locks that have never replied.
        self._issues: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._unsubs: list[CALLBACK_TYPE] = []

    @property
    def locks(self) -> list[SyncedLock]:
        """The locks with a check."""
        return [lock for lock in self.hub.locks.values() if lock.reach is not None]

    @property
    def can_ping(self) -> bool:
        return self.privileged is not None

    def sensor_available(self, reach: LockReach) -> bool:
        """A reachability sensor is unavailable without a socket, after a check that
        found no address to ping or could send no ping, and while the route is blamed."""
        return self.can_ping and not self.route_down and reach.last not in _NO_EVIDENCE

    async def async_prepare(self) -> None:
        """Take up what the storage holds and find the socket kind, if any lock has a
        check."""
        if not self.locks:
            return
        self._saved = dict((await self._store.async_load() or {}).get("locks", {}))
        for lock in self.locks:
            assert lock.reach is not None
            if (stored := self._saved.get(lock.subentry_id)) is not None:
                lock.reach.restore(stored)
                if lock.reach.reachable is False:
                    _LOGGER.info(
                        "%s: was unreachable when last checked; unavailable until it "
                        "answers a ping",
                        lock.name,
                    )
        self.privileged = await async_socket_kind()
        if self.privileged is None:
            _LOGGER.warning(
                "No ICMP socket can be opened, so the locks cannot be pinged; "
                "the reachability sensors are unavailable"
            )

    async def _async_save(self) -> None:
        """Write the storage if what it should hold has changed. In steady running
        nothing changes, so nothing is written."""
        current = {
            lock.subentry_id: lock.reach.stored()
            for lock in self.locks
            if lock.reach is not None
        }
        if current != self._saved:
            self._saved = current
            await self._store.async_save({"locks": current})

    @callback
    def async_start(self) -> None:
        """First round STARTUP_DELAY after Home Assistant has started, then every
        interval."""
        if not self.locks or not self.can_ping:
            return
        self._unsubs.append(async_at_started(self.hass, self._on_started))
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._on_due, self.interval, name="homekit_lock_sync reachability"
            )
        )

    @callback
    def async_stop(self) -> None:
        while self._unsubs:
            self._unsubs.pop()()
        if self._task is not None:
            self._task.cancel()
            self._task = None
        # A lock may be gone or have no check after a reload; an issue still due comes
        # back after FAILS_UNREACHABLE rounds.
        while self._issues:
            ir.async_delete_issue(self.hass, DOMAIN, self._issues.pop())

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._unsubs.append(
            async_call_later(
                self.hass,
                STARTUP_DELAY,
                HassJob(
                    self._on_due,
                    "homekit_lock_sync first reachability round",
                    cancel_on_shutdown=True,
                ),
            )
        )

    @callback
    def _on_due(self, _now: datetime) -> None:
        if self._task is not None and not self._task.done():
            _LOGGER.debug("Reachability round still running; skipping this one")
            return
        self._task = self.hub.entry.async_create_background_task(
            self.hass, self.async_round(), "homekit_lock_sync reachability round"
        )

    async def async_round(self) -> None:
        """Check every lock at once, then count the results that say something."""
        locks = self.locks
        results = await asyncio.gather(*(self._async_check(lock) for lock in locks))
        pinged = [
            (lock, result is Check.REPLY)
            for lock, result in zip(locks, results)
            if result not in _NO_EVIDENCE
        ]
        self._note_unsent(
            [lock for lock, result in zip(locks, results) if result is Check.NOT_SENT]
        )
        any_reply = any(replied for _, replied in pinged)
        # The locks whose failure is news: reachable until this round.
        witnesses = [
            lock
            for lock, replied in pinged
            if not replied and self._reach(lock).replied and not lock.unreachable
        ]
        if not any_reply and len(witnesses) >= 2:
            if not self.route_down:
                self.route_down = True
                _LOGGER.warning(
                    "None of the %s locks answered a ping; Home Assistant's route to "
                    "Thread may be down. Not counted against the locks",
                    len(pinged),
                )
        else:
            if self.route_down:
                self.route_down = False
                if any_reply:
                    _LOGGER.info("A lock answered a ping again; the route to Thread is back")
            for lock, replied in pinged:
                self._count(lock, replied)
        for lock in locks:
            self._note_never_replied(lock)
        await self._async_save()
        for lock in locks:
            lock.notify()

    @staticmethod
    def _reach(lock: SyncedLock) -> LockReach:
        assert lock.reach is not None
        return lock.reach

    @callback
    def _count(self, lock: SyncedLock, replied: bool) -> None:
        reach = self._reach(lock)
        was = reach.reachable
        reach.checked = True
        if replied:
            reach.replied = True
            reach.failed_checks = 0
        else:
            reach.failed_checks += 1
        if was is False and reach.reachable:
            _LOGGER.info("%s: answered a ping again; reachable", lock.name)
        elif was is not False and reach.reachable is False:
            # A lock off the Thread network sends no reports; when it comes back, the
            # home hub catches up through a state request.
            lock.reports_may_be_lost()
            _LOGGER.warning(
                "%s: no reply to a ping in %s checks in a row; unreachable, so the lock "
                "is unavailable",
                lock.name,
                reach.failed_checks,
            )

    @callback
    def _note_unsent(self, unsent: list[SyncedLock]) -> None:
        """One warning while pings cannot be sent, one line when they can again."""
        if unsent and not self.send_down:
            self.send_down = True
            _LOGGER.warning(
                "No ping could be sent to %s; Home Assistant may have no route into the "
                "Thread network. Not counted against the lock",
                ", ".join(lock.name for lock in unsent),
            )
        elif not unsent and self.send_down:
            self.send_down = False
            _LOGGER.info("Pings can be sent again")

    @callback
    def _note_never_replied(self, lock: SyncedLock) -> None:
        """Say so, once in the log and with a repair issue, when a lock has not answered
        a single ping in FAILS_UNREACHABLE rounds: until it answers once, its check
        cannot make it unavailable."""
        reach = self._reach(lock)
        issue_id = f"never_replied_{lock.subentry_id}"
        if reach.replied:
            if issue_id in self._issues:
                self._issues.discard(issue_id)
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                _LOGGER.info(
                    "%s: answered its first ping; its reachability check works", lock.name
                )
            return
        reach.rounds_never_replied += 1
        if reach.rounds_never_replied != FAILS_UNREACHABLE:
            return
        _LOGGER.warning(
            "%s: has never answered a ping (last check: %s). Until it answers once, the "
            "reachability check cannot notice this lock going silent. Home Assistant may "
            "have no route into the Thread network",
            lock.name,
            reach.last.value if reach.last is not None else "none",
        )
        self._issues.add(issue_id)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            learn_more_url=LEARN_MORE_URL,
            translation_key="never_replied",
            translation_placeholders={"name": lock.name},
        )

    async def _async_check(self, lock: SyncedLock) -> Check:
        """Ping the lock, up to the ping count, and say what came of it."""
        reach = self._reach(lock)
        reach.last = result = await self._async_ping(lock, reach)
        return result

    async def _async_ping(self, lock: SyncedLock, reach: LockReach) -> Check:
        record = await async_find_record(self.hass, reach.device_id, reach.instance)
        if record is not None:
            reach.instance = record.instance
            if record.address is not None:
                reach.address = record.address
        if (address := reach.address) is None:
            _LOGGER.debug("%s: no address seen for %s", lock.name, reach.device_id)
            return Check.NO_ADDRESS
        timeout = self.ping_timeout.total_seconds()
        sent = 0
        for attempt in range(1, self.ping_count + 1):
            try:
                host = await async_ping(
                    address, count=1, timeout=timeout, privileged=self.privileged
                )
            except ICMPLibError as err:
                _LOGGER.debug("%s: ping %s to %s failed: %s", lock.name, attempt, address, err)
                continue
            if host.is_alive:
                reach.last_reply = dt_util.utcnow()
                _LOGGER.debug(
                    "%s: reply from %s to ping %s in %.0f ms",
                    lock.name,
                    address,
                    attempt,
                    host.max_rtt,
                )
                return Check.REPLY
            # icmplib does not raise when a ping cannot be sent: it reports none sent.
            sent += host.packets_sent
        if not sent:
            _LOGGER.debug(
                "%s: none of %s pings to %s could be sent", lock.name, self.ping_count, address
            )
            return Check.NOT_SENT
        _LOGGER.debug("%s: no reply from %s to %s pings", lock.name, address, self.ping_count)
        return Check.NO_REPLY
