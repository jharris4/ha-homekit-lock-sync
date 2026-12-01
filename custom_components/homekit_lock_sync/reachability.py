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
back. If every checked lock fails in the same round, and there are at least two, the
fault is more likely Home Assistant's own route into Thread than every lock at once: the
failures do not count, and only the reachability sensors go unavailable.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING

from icmplib import ICMPLibError, async_ping
from zeroconf import BadTypeInNameException, Zeroconf, current_time_millis
from zeroconf.asyncio import AsyncServiceInfo, IPVersion

from homeassistant.components import zeroconf
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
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


class LockReach:
    """What one lock's checks have found. Kept in memory only."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.instance: str | None = None
        # The last address seen since start.
        self.address: str | None = None
        self.last_reply: datetime | None = None
        self.failed_checks = 0
        # True once a check has pinged and was counted.
        self.checked = False
        # True after a check found no address to ping.
        self.no_address = False

    @property
    def reachable(self) -> bool | None:
        """None until the first counted check; False after FAILS_UNREACHABLE failed
        checks in a row; otherwise True, also after a single failed check."""
        if not self.checked:
            return None
        return self.failed_checks < FAILS_UNREACHABLE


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
        # Set when every checked lock failed in the same round, until one answers.
        self.route_down = False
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
        """A reachability sensor is unavailable without a socket, after a check found no
        address to ping, and while every lock fails together."""
        return self.can_ping and not self.route_down and not reach.no_address

    async def async_prepare(self) -> None:
        """Find the socket kind, if any lock has a check."""
        if not self.locks:
            return
        self.privileged = await async_socket_kind()
        if self.privileged is None:
            _LOGGER.warning(
                "No ICMP socket can be opened, so the locks cannot be pinged; "
                "the reachability sensors are unavailable"
            )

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
        """Check every lock at once, then count the results."""
        locks = self.locks
        results = await asyncio.gather(*(self._async_check(lock) for lock in locks))
        checked = [(lock, replied) for lock, replied in zip(locks, results) if replied is not None]
        if len(checked) >= 2 and not any(replied for _, replied in checked):
            if not self.route_down:
                self.route_down = True
                _LOGGER.warning(
                    "None of the %s locks answered a ping; Home Assistant's route to "
                    "Thread may be down. Not counted against the locks",
                    len(checked),
                )
        else:
            if self.route_down and any(replied for _, replied in checked):
                self.route_down = False
                _LOGGER.info("A lock answered a ping again; the route to Thread is back")
            for lock, replied in checked:
                self._count(lock, replied)
        for lock in locks:
            lock.notify()

    @callback
    def _count(self, lock: SyncedLock, replied: bool) -> None:
        reach = lock.reach
        assert reach is not None
        was = reach.reachable
        reach.checked = True
        reach.failed_checks = 0 if replied else reach.failed_checks + 1
        if was is False and reach.reachable:
            _LOGGER.info("%s: answered a ping again; reachable", lock.name)
        elif was is not False and reach.reachable is False:
            _LOGGER.warning(
                "%s: no reply to a ping in %s checks in a row; unreachable, so the lock "
                "is unavailable",
                lock.name,
                reach.failed_checks,
            )

    async def _async_check(self, lock: SyncedLock) -> bool | None:
        """True on a reply, False on none, None if there was no address to ping."""
        reach = lock.reach
        assert reach is not None
        record = await async_find_record(self.hass, reach.device_id, reach.instance)
        if record is not None:
            reach.instance = record.instance
            if record.address is not None:
                reach.address = record.address
        if (address := reach.address) is None:
            reach.no_address = True
            _LOGGER.debug("%s: no address seen for %s", lock.name, reach.device_id)
            return None
        reach.no_address = False
        timeout = self.ping_timeout.total_seconds()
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
                return True
        _LOGGER.debug("%s: no reply from %s to %s pings", lock.name, address, self.ping_count)
        return False
