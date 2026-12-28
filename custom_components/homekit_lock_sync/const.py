"""Constants for HomeKit Lock Sync."""

from __future__ import annotations

from datetime import timedelta
from enum import StrEnum
from typing import Final

DOMAIN: Final = "homekit_lock_sync"

# Apple-facing entity ids start with this, so HomeKit Bridge can include them all with
# `include_entity_globs: ["switch.hkls_*", "light.hkls_*"]`.
ENTITY_PREFIX: Final = "hkls_"
# Every Apple Home scene and rule the Mac script owns has a name starting with this.
APPLE_PREFIX: Final = "zz HKLS"

SUBENTRY_LOCK: Final = "lock"

# Lock subentry data.
CONF_NAME: Final = "name"
CONF_KEY: Final = "key"
CONF_APPLE_NAME: Final = "apple_name"
CONF_STATUS_ENTITY: Final = "status_entity"
CONF_LOCK_ENTITY: Final = "lock_entity"
CONF_UNLOCK_ENTITY: Final = "unlock_entity"
# The HomeKit device id of the lock's `_hap._udp` record, for the reachability check;
# absent when the lock has no check.
CONF_DEVICE_ID: Final = "device_id"
# The lock's accessory id in HomeClaw on the Mac, as the Mac script sent it, so the
# script finds the lock by id rather than by name; absent when not known.
CONF_HOMECLAW_ID: Final = "homeclaw_id"

# Options of the main entry.
CONF_STATE_INTERVAL: Final = "state_interval"  # minutes
CONF_BATTERY_INTERVAL: Final = "battery_interval"  # hours
CONF_COMMAND_TIMEOUT: Final = "command_timeout"  # seconds
CONF_ANSWER_TIMEOUT: Final = "answer_timeout"  # seconds
CONF_REACH_INTERVAL: Final = "reachability_interval"  # minutes; 0 turns the check off
CONF_PING_TIMEOUT: Final = "ping_timeout"  # seconds
CONF_PING_COUNT: Final = "ping_count"  # pings per check at most

DEFAULT_STATE_INTERVAL: Final = 15
DEFAULT_BATTERY_INTERVAL: Final = 6
DEFAULT_COMMAND_TIMEOUT: Final = 20
DEFAULT_ANSWER_TIMEOUT: Final = 30
# A lock wakes about every 2.5 s to poll its Thread parent, so a reply can take that
# long; Home Assistant's Ping integration waits only 1 s.
DEFAULT_REACH_INTERVAL: Final = 5
DEFAULT_PING_TIMEOUT: Final = 5
DEFAULT_PING_COUNT: Final = 3

# Wait after Home Assistant has started before the first state requests, so the Apple
# TVs have reconnected to the bridge.
STARTUP_DELAY: Final = timedelta(seconds=90)
# Pause after an answer before the next request.
GAP_AFTER_ANSWER: Final = timedelta(seconds=2)
# After a battery answer the next battery request waits this long; state requests do not.
# A lock can answer twice, most likely when its level is near the edge of a band; a second
# answer has come 3 s after the first. An answer can take 9 s.
BATTERY_HOLD: Final = timedelta(seconds=15)
# Pause after a request timed out, so a late answer is not credited to the next one.
QUIET_AFTER_MISS: Final = timedelta(seconds=30)

# A lock with its own status switch shows a change Apple writes only once its status,
# jammed and unknown switches have been quiet this long. An Apple scene writes the three
# one at a time, in no promised order, and in between they can say something that is
# neither the old state nor the new one (jammed to locked can pass through unlocked).
SETTLE_TIME: Final = timedelta(seconds=1)

# A lock goes unavailable after this many state requests in a row went unanswered.
MISSES_UNAVAILABLE: Final = 2
# An answer that differs from what the lock shows changes nothing until a second answer
# says the same. The lock is asked again at once at most this many times in a
# row; after that it waits for the next round.
CONFIRM_ASKS: Final = 3
# A warning and a repair after this many changes of a lock in a row reached Home
# Assistant only as corrections by a state answer, with no report from Apple between
# them: a home hub has likely stopped getting the lock's notifications. In nine days of
# three locks, healthy ones missed at most two reports in a row; a hub that had stopped
# would have been caught at its third missed change.
MISSED_REPORTS_WARN: Final = 3
# A lock is unreachable after this many reachability checks in a row got no reply.
FAILS_UNREACHABLE: Final = 2
# A battery sensor goes unavailable after this many battery intervals without an answer.
BATTERY_STALE_INTERVALS: Final = 3

# HomeKit accessories over Thread advertise this mDNS service, through the border
# routers. Home Assistant's zeroconf always browses it, so its cache holds the records.
HAP_UDP_TYPE: Final = "_hap._udp.local."
# The `ci=` (accessory category) of a door lock in a HomeKit record.
HOMEKIT_CATEGORY_LOCK: Final = "6"
# How long to ask the network for a record that is not complete in the cache.
RECORD_REQUEST_TIMEOUT: Final = timedelta(seconds=3)

BATTERY_BANDS: Final = (10, 20, 30, 40, 50, 60, 70, 80, 90, 100)

# Brightness (0-255) the answer dimmer is set to just before it is turned off, so that
# Apple's copy of its brightness is 1 % and no answer value equals it. HomeKit Bridge
# keeps the last brightness while a light is off, so turning off alone would leave the
# previous answer in place.
RESET_BRIGHTNESS: Final = 3


class RequestKind(StrEnum):
    """What a request asks the Apple side for."""

    STATE = "state"
    BATTERY = "battery"


class AppleState(StrEnum):
    """A lock's current state in HomeKit. HomeKit has no locking or unlocking."""

    LOCKED = "locked"
    UNLOCKED = "unlocked"
    JAMMED = "jammed"
    UNKNOWN = "unknown"


# State answers, as dimmer brightness in percent: one per lock state, all far from the
# reset value of 1 %. A lock with an adopted status helper has only the locked and not
# locked rules, so it only ever gets 100 and 50.
STATE_ANSWERS: Final = {
    AppleState.LOCKED: 100,
    AppleState.UNKNOWN: 75,
    AppleState.UNLOCKED: 50,
    AppleState.JAMMED: 25,
}


class Command(StrEnum):
    """A lock command."""

    LOCK = "lock"
    UNLOCK = "unlock"


# A lock's command key: the brightness, in percent, its key dimmer holds while Home
# Assistant sends the command. The Apple rule on a command switch has a condition on it,
# so a switch turned on by anything else moves no door. The same for every lock, since
# each lock has a key of its own. Neither is a value the key has at rest: 1 % after it
# is cleared (RESET_BRIGHTNESS), and 100 % after a restart, which is the brightness
# HomeKit Bridge gives a light it has only seen off.
KEY_VALUES: Final = {Command.LOCK: 37, Command.UNLOCK: 73}
# How long the key is set before the command switch turns on. HomeKit Bridge sends
# changes to Apple in batches, at most 0.5 s after the first one (HAP-python's
# EVENT_COALESCE_TIME_WINDOW), so after this long the key has gone out in an earlier
# batch than the switch.
KEY_LEAD: Final = timedelta(seconds=0.75)
# A command whose target state the lock already shows asks for the lock's state, and an
# answer that agrees ends it, but not sooner than this after it began: by then the home
# hub has had the key and the switch, which the command clears when it ends. In a trial
# the key was held 4.7 to 6.7 s after the switch turned on, always in time.
CONFIRMED_END_AFTER: Final = timedelta(seconds=6)
