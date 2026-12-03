"""Shared test setup.

The integration tests run a real Home Assistant core in-process (pytest-homeassistant's
`hass` fixture) and fail on any logged error. A fake Apple side (FakeApple) stands in
for the Apple TV: it watches the Apple-facing switches the way the Apple Home rules do and
answers through the same light and switch actions HomeKit Bridge would call.

The locks here are made up; nothing names a real home.
"""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass
from datetime import timedelta
import ipaddress
import logging
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from icmplib import Host, ICMPSocketError, SocketPermissionError
import pytest
from zeroconf import (
    DNSAddress,
    DNSCache,
    DNSPointer,
    DNSService,
    DNSText,
    current_time_millis,
)

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import EVENT_STATE_CHANGED, STATE_ON
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import slugify
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
    async_fire_time_changed_exact,
)

from custom_components.homekit_lock_sync.config_flow import DEFAULT_OPTIONS
from custom_components.homekit_lock_sync.const import (
    CONF_APPLE_NAME,
    CONF_DEVICE_ID,
    CONF_HOMECLAW_ID,
    CONF_KEY,
    CONF_NAME,
    DOMAIN,
    SUBENTRY_LOCK,
)

# --- Logging --------------------------------------------------------------------------


class _ErrorRecords(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture(autouse=True)
def fail_on_error_log() -> Generator[None]:
    """Fail a test that logged an error."""
    handler = _ErrorRecords()
    root = logging.getLogger()
    root.addHandler(handler)
    yield
    root.removeHandler(handler)
    if handler.records:
        pytest.fail("logged errors:\n" + "\n".join(handler.format(r) for r in handler.records))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Let the core load custom_components/homekit_lock_sync (integration tests only)."""
    if "hass" in request.fixturenames:
        request.getfixturevalue("enable_custom_integrations")


@pytest.fixture(autouse=True)
def storage(request: pytest.FixtureRequest) -> dict[str, Any] | None:
    """Every integration test runs with Home Assistant's storage in memory: the
    reachability checks save what they find, and no test may read what another wrote."""
    if "hass" not in request.fixturenames:
        return None
    return request.getfixturevalue("hass_storage")


# --- Thread: the zeroconf cache and the ping ------------------------------------------


HAP_UDP = "_hap._udp.local."
# Long enough that no record expires during a test, whatever the clock does.
TTL = 10**7


def _txt(properties: dict[str, str]) -> bytes:
    out = b""
    for key, value in properties.items():
        entry = f"{key}={value}".encode()
        out += bytes([len(entry)]) + entry
    return out


class HapCache:
    """Home Assistant's zeroconf cache (a real python-zeroconf DNSCache), filled by hand
    with the pointer, service, text and address records of `_hap._udp` instances."""

    def __init__(self, cache: DNSCache) -> None:
        self.cache = cache
        self.records: dict[str, list[Any]] = {}

    def add(
        self,
        instance: str,
        device_id: str | None,
        model: str = "Lock 1",
        addresses: tuple[str, ...] = ("fd00::1",),
        category: str = "6",
    ) -> None:
        """Add an instance. Addresses are listed newest first, as python-zeroconf gives
        them; device_id None leaves `id=` out."""
        self.remove(instance)
        name = f"{instance}.{HAP_UDP}"
        host = instance.replace(" ", "-") + ".local."
        now = current_time_millis()
        properties = {"c#": "4", "ff": "1", "md": model, "pv": "1.2", "sf": "0", "ci": category}
        if device_id is not None:
            properties["id"] = device_id
        records: list[Any] = [
            DNSPointer(HAP_UDP, 12, 1, TTL, name, created=now),
            DNSService(name, 33, 1, TTL, 0, 0, 5683, host, created=now),
            DNSText(name, 16, 1, TTL, _txt(properties), created=now),
        ]
        # The cache gives the newest address first; add the oldest first.
        records += [
            DNSAddress(host, 28, 1, TTL, ipaddress.IPv6Address(address).packed, created=now + n)
            for n, address in enumerate(reversed(addresses))
        ]
        self.records[instance] = records
        self.cache.async_add_records(records)

    def remove(self, instance: str) -> None:
        if (records := self.records.pop(instance, None)) is not None:
            self.cache.async_remove_records(records)


@pytest.fixture(autouse=True)
def hap_cache(request: pytest.FixtureRequest) -> HapCache | None:
    """Every integration test runs with Home Assistant's zeroconf mocked (the integration
    depends on it), its cache a real one this fills."""
    if "hass" not in request.fixturenames:
        return None
    aiozc = request.getfixturevalue("mock_async_zeroconf")
    return HapCache(aiozc.zeroconf.cache)


class FakePing:
    """Stands in for icmplib's async_ping. An address in `alive` replies; `drop[address]`
    pings to it are lost first. A ping to an address in `unsent` cannot be sent, which
    icmplib reports as no packet sent, and one to an address in `raises` fails with an
    error. `sockets` are the socket kinds (privileged True or False) that can be opened."""

    def __init__(self) -> None:
        self.alive: set[str] = set()
        self.drop: dict[str, int] = {}
        self.unsent: set[str] = set()
        self.raises: set[str] = set()
        self.sockets: set[bool] = {True, False}
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, address: str, count: int = 4, timeout: float = 2, privileged: bool = True, **_: Any
    ) -> Host:
        if privileged not in self.sockets:
            raise SocketPermissionError(privileged)
        if count == 0:
            return Host(address, 0, [])
        self.calls.append(
            {"address": address, "count": count, "timeout": timeout, "privileged": privileged}
        )
        if address in self.raises:
            raise ICMPSocketError("Address family not supported by protocol")
        if address in self.unsent:
            return Host(address, 0, [])
        if address in self.alive and self.drop.get(address, 0) == 0:
            return Host(address, 1, [800.0])
        if self.drop.get(address, 0) > 0:
            self.drop[address] -= 1
        return Host(address, 1, [])

    def addresses(self) -> list[str]:
        return [call["address"] for call in self.calls]


@pytest.fixture(autouse=True)
def fake_ping(request: pytest.FixtureRequest) -> Generator[FakePing | None]:
    """No test sends a real ping."""
    fake = FakePing()
    with patch("custom_components.homekit_lock_sync.reachability.async_ping", fake):
        yield fake


# --- Config entries -------------------------------------------------------------------


def lock_subentry(
    name: str = "Front Door",
    apple_name: str | None = None,
    device_id: str | None = None,
    homeclaw_id: str | None = None,
    **adopted: str,
) -> ConfigSubentryData:
    """A lock subentry as the flow makes it. adopted: status_entity= and so on."""
    key = slugify(name)
    data = {CONF_NAME: name, CONF_KEY: key, CONF_APPLE_NAME: apple_name or name, **adopted}
    if device_id:
        data[CONF_DEVICE_ID] = device_id
    if homeclaw_id:
        data[CONF_HOMECLAW_ID] = homeclaw_id
    return ConfigSubentryData(
        data=data,
        subentry_type=SUBENTRY_LOCK,
        title=name,
        unique_id=key,
    )


async def setup_entry(
    hass: HomeAssistant,
    *subentries: ConfigSubentryData,
    options: dict[str, Any] | None = None,
) -> MockConfigEntry:
    """Add and set up a HomeKit Lock Sync entry with the given locks."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        minor_version=2,
        title="HomeKit Lock Sync",
        data={},
        options={**DEFAULT_OPTIONS, **(options or {})},
        subentries_data=list(subentries),
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def advance(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    seconds: float,
    step: float = 1,
    exact: bool = False,
) -> None:
    """Move the clock on and run whatever timers fall due, step seconds at a time so
    timers scheduled by other timers fire in order. async_fire_time_changed also fires
    timers due up to 0.5 s later; exact fires only those due by now, for tests that
    look at less than a second."""
    fire = async_fire_time_changed_exact if exact else async_fire_time_changed
    while seconds > 0:
        tick = min(step, seconds)
        freezer.tick(timedelta(seconds=tick))
        fire(hass)
        await hass.async_block_till_done()
        seconds -= tick


# --- The fake Apple side --------------------------------------------------------------


# HomeKit's lock states, as the fake reports them.
LOCKED, UNLOCKED, JAMMED, UNKNOWN = "locked", "unlocked", "jammed", "unknown"
# The state answers (dimmer brightness in percent) of a lock with its own status switch.
STATE_ANSWERS = {LOCKED: 100, UNKNOWN: 75, UNLOCKED: 50, JAMMED: 25}
# The switches each lock state's scene writes: status, jammed, unknown.
SCENE_WRITES = {
    LOCKED: (True, False, False),
    UNLOCKED: (False, False, False),
    JAMMED: (False, True, False),
    UNKNOWN: (False, False, True),
}


@dataclass
class FakeLock:
    """What the Apple side knows about one lock."""

    key: str
    locked: bool = True
    battery: int = 100
    reachable: bool = True
    # The command rules (lock-command on -> lock) are Home app automations; turn off to
    # simulate a lock that does not move.
    obeys: bool = True
    # Seconds before the answer is written; 0 answers at once.
    delay: float = 0
    # Apple's jammed or unknown, which wins over locked.
    jammed: bool = False
    unknown: bool = False
    # A lock told to lock reports jammed instead (its bolt held back).
    jams: bool = False

    @property
    def state(self) -> str:
        if self.jammed:
            return JAMMED
        if self.unknown:
            return UNKNOWN
        return LOCKED if self.locked else UNLOCKED


class FakeApple:
    """Answers requests and commands as the Apple Home rules would.

    State rules: state request on -> state answer 100 (locked), 75 (unknown), 50
    (unlocked) or 25 (jammed); a lock with an adopted status helper has only the two
    rules locked and not locked, 100 and 50.
    Battery rules: battery request on -> battery answer at the band.
    Command and report rules: lock command on -> lock locks -> the lock reports locked,
    and the same for unlock. The rule on one of the integration's own command switches
    has the key conditions: it runs only while the lock's key dimmer is on at the
    command's brightness. `keyed = False` gives the rules of version 0.1.0, which have no
    condition. A report on a lock with its own switches runs its scene,
    which writes the status, jammed and unknown switches one at a time, in `order` and
    `gap` seconds apart; on a lock with an adopted status helper it sets the helper on
    for locked and off for anything else. The switch ids follow the integration's own
    switches unless the test passes the adopted helper ids.
    """

    def __init__(self, hass: HomeAssistant, *locks: FakeLock) -> None:
        self.hass = hass
        self.locks = {lock.key: lock for lock in locks}
        self.status_ids: dict[str, str] = {}
        self.command_ids: dict[str, tuple[str, str]] = {}
        self.answering = True
        self.answer_value_override: int | None = None
        self.keyed = True
        # The order of a scene's writes, as indexes into (status, jammed, unknown), and
        # the seconds between them.
        self.order: tuple[int, int, int] = (0, 1, 2)
        self.gap: float = 0
        self.log: list[tuple[str, str, Any]] = []
        self._timers: list[Any] = []
        self._unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, self._changed)

    def use_helpers(self, key: str, status: str, lock: str, unlock: str) -> None:
        self.status_ids[key] = status
        self.command_ids[key] = (lock, unlock)

    def _status_id(self, key: str) -> str:
        return self.status_ids.get(key, f"switch.hkls_{key}_status")

    def _command_ids(self, key: str) -> tuple[str, str]:
        return self.command_ids.get(key, (f"switch.hkls_{key}_lock", f"switch.hkls_{key}_unlock"))

    @staticmethod
    def band(level: int) -> int:
        for band in range(10, 100, 10):
            if level <= band:
                return band
        return 100

    @callback
    def _changed(self, event: Event) -> None:
        entity_id = event.data["entity_id"]
        new = event.data["new_state"]
        old = event.data["old_state"]
        self.log.append(
            (entity_id, new.state if new else None, new.attributes.get("brightness") if new else None)
        )
        if new is None or new.state != STATE_ON or (old is not None and old.state == STATE_ON):
            return
        for key, lock in self.locks.items():
            if entity_id == f"switch.hkls_{key}_state_request":
                if self.answering and lock.reachable:
                    if key in self.status_ids:
                        value = 100 if lock.state == LOCKED else 50
                    else:
                        value = STATE_ANSWERS[lock.state]
                    self._answer(
                        "light.hkls_state_answer", self.answer_value_override or value, lock.delay
                    )
            elif entity_id == f"switch.hkls_{key}_battery_request":
                if self.answering and lock.reachable:
                    self._answer(
                        "light.hkls_battery_answer",
                        self.answer_value_override or self.band(lock.battery),
                        lock.delay,
                    )
            elif entity_id in self._command_ids(key) and lock.obeys and lock.reachable:
                locking = entity_id == self._command_ids(key)[0]
                if not self._key_fits(key, locking):
                    continue
                if locking and lock.jams:
                    self.report(key, JAMMED)
                else:
                    lock.jammed = lock.unknown = False
                    self.report(key, LOCKED if locking else UNLOCKED)

    def _key_fits(self, key: str, locking: bool) -> bool:
        """The conditions of a command rule: none for an adopted helper or with the old
        rules; otherwise the key is on, at 37 % for lock or 73 % for unlock. HomeKit
        Bridge gives Apple the brightness as round(brightness / 255 * 100)."""
        if key in self.command_ids or not self.keyed:
            return True
        state = self.hass.states.get(f"light.hkls_{key}_command_key")
        if state is None or state.state != STATE_ON:
            return False
        return round(state.attributes["brightness"] / 255 * 100) == (37 if locking else 73)

    def report(self, key: str, state: str) -> None:
        """The lock reports state, and its report rule runs."""
        lock = self.locks[key]
        lock.jammed, lock.unknown = state == JAMMED, state == UNKNOWN
        if state in (LOCKED, UNLOCKED):
            lock.locked = state == LOCKED
        if key in self.status_ids:
            self._write(self._status_id(key), state == LOCKED)
            return
        switches = (
            self._status_id(key),
            f"switch.hkls_{key}_jammed",
            f"switch.hkls_{key}_unknown",
        )
        values = SCENE_WRITES[state]
        for n, index in enumerate(self.order):
            self._write(switches[index], values[index], n * self.gap)

    def _write(self, entity_id: str, on: bool, delay: float = 0) -> None:
        # HomeKit Bridge turns a switch write into switch.turn_on or turn_off, also when
        # the switch already has that value.
        @callback
        def write(_now: Any = None) -> None:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    entity_id.split(".")[0],
                    "turn_on" if on else "turn_off",
                    {"entity_id": entity_id},
                    blocking=True,
                )
            )

        if delay:
            self._timers.append(async_call_later(self.hass, delay, write))
        else:
            write()

    def _answer(self, light: str, pct: int, delay: float = 0) -> None:
        # HomeKit Bridge turns a brightness write into light.turn_on with brightness_pct.
        @callback
        def write(_now: Any = None) -> None:
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "light", "turn_on", {"entity_id": light, "brightness_pct": pct}, blocking=True
                )
            )

        if delay:
            self._timers.append(async_call_later(self.hass, delay, write))
        else:
            write()

    def requests(self) -> list[str]:
        """The request switches turned on, in order."""
        return [
            eid for eid, state, _ in self.log if eid.endswith("_request") and state == STATE_ON
        ]

    def stop(self) -> None:
        self._unsub()
        for cancel in self._timers:
            cancel()


@pytest.fixture
def fake_apple(hass: HomeAssistant) -> Generator[Any]:
    """Make a FakeApple; it stops listening when the test ends."""
    made: list[FakeApple] = []

    def make(*locks: FakeLock) -> FakeApple:
        apple = FakeApple(hass, *locks)
        made.append(apple)
        return apple

    yield make
    for apple in made:
        apple.stop()
