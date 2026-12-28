"""Diagnostics download: what the hub, the locks and the reachability checks know now.

The file is meant to be attached to a public issue, so nothing in it may name or locate
anything in a home. Locks are "lock 1", "lock 2", in the order they were added. No lock
or room name, Apple name or entity id is written, since entity ids are made from the
names; an entity is described by its role and, for an adopted helper, its domain. The
HomeKit device ids, the HomeClaw ids, the zeroconf instance names and the addresses are
redacted, leaving only whether each is known and what kind of address it is.
"""

from __future__ import annotations

import ipaddress
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .apple_locks import AppleLock, async_get_apple_locks
from .command_key import CommandKey
from .const import CONF_APPLE_NAME, CONF_DEVICE_ID, CONF_HOMECLAW_ID, SUBENTRY_LOCK, RequestKind
from .hub import AnswerChannel, HomeKitSyncConfigEntry, Hub, brightness_to_pct
from .points import AdoptedPoint, OwnPoint, Point
from .reachability import LockReach
from .synced_lock import SyncedLock

TO_REDACT = {"device_id", "homeclaw_id", "instance", "address", "room"}

_UNIQUE_LOCAL = ipaddress.IPv6Network("fc00::/7")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HomeKitSyncConfigEntry
) -> dict[str, Any]:
    """The download for the entry."""
    subentries = {
        subentry_id: subentry
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == SUBENTRY_LOCK
    }
    labels = {subentry_id: f"lock {n}" for n, subentry_id in enumerate(subentries, 1)}
    apple_locks = await async_get_apple_locks(hass)
    apple_names = {lock.name for lock in apple_locks.locks}
    folded = {name.casefold() for name in apple_names}

    def in_apple_list(apple_name: str) -> str:
        if apple_name in apple_names:
            return "exact"
        if apple_name.casefold() in folded:
            return "ignoring case"
        return "no"

    def added_as(apple_lock: AppleLock) -> str | None:
        """The lock that stores this one's HomeClaw id; else the one without an id that
        has its Apple name."""
        by_id = (
            labels[subentry_id]
            for subentry_id, subentry in subentries.items()
            if subentry.data.get(CONF_HOMECLAW_ID) == apple_lock.id
        )
        by_name = (
            labels[subentry_id]
            for subentry_id, subentry in subentries.items()
            if not subentry.data.get(CONF_HOMECLAW_ID)
            and subentry.data.get(CONF_APPLE_NAME, "").casefold() == apple_lock.name.casefold()
        )
        return next(by_id, None) or next(by_name, None)

    def id_in_apple_list(homeclaw_id: str | None) -> bool | None:
        return None if homeclaw_id is None else apple_locks.by_id(homeclaw_id) is not None

    hub: Hub | None = entry.runtime_data if entry.state is ConfigEntryState.LOADED else None
    data: dict[str, Any] = {
        "entry": {
            "state": entry.state.value,
            "version": f"{entry.version}.{entry.minor_version}",
            "options": dict(entry.options),
        },
        "locks": [
            {
                "lock": labels[subentry_id],
                "subentry_id": subentry_id,
                "apple_name_in_apple_list": in_apple_list(subentry.data.get(CONF_APPLE_NAME, "")),
                "homeclaw_id": subentry.data.get(CONF_HOMECLAW_ID),
                "homeclaw_id_in_apple_list": id_in_apple_list(
                    subentry.data.get(CONF_HOMECLAW_ID)
                ),
                "device_id": subentry.data.get(CONF_DEVICE_ID),
                **(_lock(hub.locks[subentry_id]) if hub and subentry_id in hub.locks else {}),
            }
            for subentry_id, subentry in subentries.items()
        ],
        "apple_list": {
            "updated": apple_locks.updated,
            "locks": [
                {
                    "added_as": added_as(lock),
                    "room": lock.room,
                    "model": lock.model,
                    "device_id": lock.device_id,
                }
                for lock in apple_locks.locks
            ],
        },
    }
    if hub is not None:
        data["hub"] = _hub(hub, labels)
    return async_redact_data(data, TO_REDACT)


def _hub(hub: Hub, labels: dict[str, str]) -> dict[str, Any]:
    def request(item: tuple[str, RequestKind]) -> dict[str, str]:
        subentry_id, kind = item
        return {"lock": labels.get(subentry_id, "removed lock"), "kind": kind.value}

    pinger = hub.pinger
    return {
        "link": hub.link,
        "last_sync": hub.last_sync,
        "phase": hub._phase.name.lower(),
        "current": request(hub._current) if hub._current is not None else None,
        "queue": [request(item) for item in hub._queue],
        "battery_held": hub._battery_hold_timer is not None,
        "answer_dimmers": {
            kind.value: _dimmer(channel) for kind, channel in hub.channels.items()
        },
        "reachability": {
            "can_ping": pinger.can_ping,
            "privileged": pinger.privileged,
            "route_down": pinger.route_down,
            "send_down": pinger.send_down,
        },
    }


def _lock(lock: SyncedLock) -> dict[str, Any]:
    report = lock.report
    return {
        "available": lock.available,
        "is_locked": lock.is_locked,
        "is_jammed": lock.is_jammed,
        "report": {"locked": report.locked, "jammed": report.jammed, "unknown": report.unknown},
        "settling": lock._settle_timer is not None,
        "pending": lock.pending.value if lock.pending is not None else None,
        "state_misses": lock.state_misses,
        "answered_since_start": lock.answered_since_start,
        "doubted_answer": lock._doubt.value if lock._doubt is not None else None,
        "asked_again": lock._asked_again,
        "battery": lock.battery,
        "battery_at": lock.battery_at,
        "battery_available": lock.battery_available,
        "doubted_battery": lock._battery_doubt,
        "battery_asked_again": lock._battery_asked_again,
        "missed_reports": lock.missed_reports,
        "reports_may_be_lost": lock._reports_may_be_lost,
        "last_report_at": lock.last_report_at,
        "reports_missed_issue": lock.hub.reports_issue_raised(lock),
        "switches": {
            "status": _point(lock.status),
            "jammed": _point(lock.jammed),
            "unknown": _point(lock.unknown),
            "lock_command": _point(lock.lock_command),
            "unlock_command": _point(lock.unlock_command),
            "state_request": _point(lock.state_request),
            "battery_request": _point(lock.battery_request),
        },
        "command_key": _dimmer(lock.command_key) if lock.command_key is not None else None,
        "reachability": _reach(lock.reach) if lock.reach is not None else None,
    }


def _point(point: Point | None) -> dict[str, Any] | None:
    if point is None:
        return None
    if isinstance(point, AdoptedPoint):
        state = point._hass.states.get(point.entity_id)
        return {
            "adopted": True,
            "domain": point.entity_id.split(".", 1)[0],
            "state": state.state if state is not None else None,
        }
    assert isinstance(point, OwnPoint)
    return {
        "adopted": False,
        "is_on": point.is_on,
        "entity_id_as_expected": _as_expected(point.entity, f"switch.{point.object_id}"),
    }


def _dimmer(dimmer: AnswerChannel | CommandKey) -> dict[str, Any]:
    out: dict[str, Any] = {
        "is_on": dimmer.is_on,
        # In percent, as Apple sees it and as the answer and key values are given.
        "brightness_pct": (
            round(brightness_to_pct(dimmer.brightness)) if dimmer.brightness is not None else None
        ),
        "entity_id_as_expected": _as_expected(dimmer.entity, f"light.{dimmer.object_id}"),
    }
    if isinstance(dimmer, CommandKey):
        out["held"] = dimmer.held.value if dimmer.held is not None else None
    return out


def _as_expected(entity: Any, expected: str) -> bool | None:
    """Whether the entity got the id it asked for, which HomeKit Bridge's filter and the
    Mac script count on; None before it is added."""
    if entity is None or not entity.entity_id:
        return None
    return bool(entity.entity_id == expected)


def _reach(reach: LockReach) -> dict[str, Any]:
    return {
        "instance": reach.instance,
        "address": reach.address,
        "address_kind": _address_kind(reach.address),
        "replied": reach.replied,
        "reachable": reach.reachable,
        "failed_checks": reach.failed_checks,
        "checked": reach.checked,
        "last_check": reach.last.value if reach.last is not None else None,
        "last_reply": reach.last_reply,
        "rounds_never_replied": reach.rounds_never_replied,
    }


def _address_kind(address: str | None) -> str | None:
    """What kind of IPv6 address the lock was last seen at, without the address."""
    if address is None:
        return None
    try:
        ip = ipaddress.IPv6Address(address)
    except ValueError:
        return "not IPv6"
    if ip in _UNIQUE_LOCAL:
        return "unique local"
    if ip.is_link_local:
        return "link-local"
    if ip.is_global:
        return "global"
    return "other"
