"""The Apple Home scenes and rules the configured locks need.

The result is plain JSON: the `homekit_lock_sync.apple_rules` action returns it and the Mac
script in apple/ applies it with homeclaw-cli. Accessories are named as Apple Home shows
them, with a HomeKit category, because names alone are not unique (a lock and a contact
sensor are both called "Front Door", for example). The lock also carries its HomeClaw id
when the integration has it; the script finds the lock by that, and by name otherwise. An
accessory HomeKit Bridge shares also carries its HomeKit serial number, which HomeKit
Bridge sets to the entity id; the script finds such accessories by it, so a duplicate name
or a rename in the Home app does not matter. Values are strings, as HomeClaw takes them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import APPLE_PREFIX, BATTERY_BANDS, KEY_VALUES, STATE_ANSWERS, AppleState, Command

CATEGORY_LOCK = "lock"
CATEGORY_SWITCH = "switch"
CATEGORY_LIGHT = "lightbulb"

# HomeKit lock target state values: 1 secured, 0 unsecured.
TARGET_LOCKED = "1"
TARGET_UNLOCKED = "0"


@dataclass(frozen=True)
class Bridged:
    """An accessory HomeKit Bridge shares from Home Assistant."""

    name: str  # as Apple Home shows it: the entity's friendly name
    serial: str  # HomeKit Bridge's serial number for it: the entity id


@dataclass(frozen=True)
class LockSpec:
    """What the rule list needs to know about one lock."""

    apple_name: str
    status: Bridged
    status_adopted: bool
    lock_command: Bridged
    lock_command_adopted: bool
    unlock_command: Bridged
    unlock_command_adopted: bool
    state_request: Bridged
    battery_request: Bridged
    # The jammed and unknown switches, which a lock has only beside its own status.
    jammed: Bridged | None = None
    unknown: Bridged | None = None
    # The key dimmer, which a lock has unless both its commands are adopted.
    command_key: Bridged | None = None
    # The lock's accessory id in HomeClaw, if known.
    homeclaw_id: str | None = None


def _lock(apple_name: str, homeclaw_id: str | None = None) -> dict[str, str]:
    """The lock itself is paired to Apple Home, not bridged: name and category, and its
    HomeClaw id if known."""
    ref = {"name": apple_name, "category": CATEGORY_LOCK}
    if homeclaw_id:
        ref["homeclaw_id"] = homeclaw_id
    return ref


def _bridged(accessory: Bridged, category: str) -> dict[str, str]:
    return {"name": accessory.name, "category": category, "serial_number": accessory.serial}


def _action(accessory: dict[str, str], characteristic: str, value: Any) -> dict[str, Any]:
    return {"accessory": accessory, "characteristic": characteristic, "value": str(value)}


def _condition(
    accessory: dict[str, str], characteristic: str, operator: str, value: Any
) -> dict[str, Any]:
    return {
        "accessory": accessory,
        "characteristic": characteristic,
        "operator": operator,
        "value": str(value),
    }


def _trigger(accessory: dict[str, str], characteristic: str, value: Any) -> dict[str, Any]:
    return {"accessory": accessory, "characteristic": characteristic, "value": str(value)}


def _rule(
    name: str,
    trigger: dict[str, Any],
    scene: str,
    conditions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {"name": name, "trigger": trigger, "conditions": conditions or [], "scene": scene}


def battery_conditions(
    apple_name: str, band: int, homeclaw_id: str | None = None
) -> list[dict[str, Any]]:
    """Battery range conditions for band: above the band below it and at most band,
    with one condition only for the lowest and the highest band."""
    lock = _lock(apple_name, homeclaw_id)
    conditions = []
    if band != BATTERY_BANDS[0]:
        conditions.append(_condition(lock, "battery_level", ">", band - 10))
    if band != BATTERY_BANDS[-1]:
        conditions.append(_condition(lock, "battery_level", "<=", band))
    return conditions


def build_apple_rules(
    state_answer: Bridged, battery_answer: Bridged, locks: list[LockSpec]
) -> dict[str, Any]:
    """Every scene and rule, for the Mac script."""
    p = APPLE_PREFIX
    state_light = _bridged(state_answer, CATEGORY_LIGHT)
    battery_light = _bridged(battery_answer, CATEGORY_LIGHT)
    # One answer scene per lock state. Jammed and unknown are only answered by locks with
    # their own status switch, so they are left out when every status is adopted.
    answered = [AppleState.LOCKED, AppleState.UNLOCKED]
    if any(not lock.status_adopted for lock in locks):
        answered += [AppleState.JAMMED, AppleState.UNKNOWN]
    scenes: list[dict[str, Any]] = [
        {
            "name": f"{p} {state}",
            "actions": [_action(state_light, "brightness", STATE_ANSWERS[state])],
        }
        for state in answered
    ]
    scenes.extend(
        {"name": f"{p} battery {band}", "actions": [_action(battery_light, "brightness", band)]}
        for band in BATTERY_BANDS
    )
    rules: list[dict[str, Any]] = []

    for lock in locks:
        a = lock.apple_name
        real_lock = _lock(a, lock.homeclaw_id)
        state_trigger = _trigger(_bridged(lock.state_request, CATEGORY_SWITCH), "power", "true")
        if lock.status_adopted:
            # Its status helper holds locked or not locked only.
            state_rules = [
                (AppleState.LOCKED, "==", AppleState.LOCKED),
                (AppleState.UNLOCKED, "!=", AppleState.LOCKED),
            ]
        else:
            # One rule per lock state, each with ==, so exactly one answers a request.
            state_rules = [(state, "==", state) for state in AppleState]
        rules.extend(
            _rule(
                f"{p} {a} {state}",
                state_trigger,
                f"{p} {state}",
                [_condition(real_lock, "lock_current_state", operator, value)],
            )
            for state, operator, value in state_rules
        )
        battery_trigger = _trigger(
            _bridged(lock.battery_request, CATEGORY_SWITCH), "power", "true"
        )
        rules.extend(
            _rule(
                f"{p} {a} battery {band}",
                battery_trigger,
                f"{p} battery {band}",
                battery_conditions(a, band, lock.homeclaw_id),
            )
            for band in BATTERY_BANDS
        )

        # The rules the Home app automations do today, only for what was not adopted.
        # Each needs its own scenes, because it writes to this lock's own switches or
        # to the lock itself.
        if not lock.status_adopted:
            assert lock.jammed is not None and lock.unknown is not None
            switches = [
                _bridged(switch, CATEGORY_SWITCH)
                for switch in (lock.status, lock.jammed, lock.unknown)
            ]
            # Each report writes all three switches, so it leaves one state standing
            # whatever came before. HomeClaw makes a trigger on one value only, so each
            # lock state is a rule of its own.
            for state, scene_suffix, values in (
                (AppleState.LOCKED, "on", (True, False, False)),
                (AppleState.UNLOCKED, "off", (False, False, False)),
                (AppleState.JAMMED, "jammed", (False, True, False)),
                (AppleState.UNKNOWN, "unknown", (False, False, True)),
            ):
                scene = f"{p} {a} status {scene_suffix}"
                scenes.append(
                    {
                        "name": scene,
                        "actions": [
                            _action(switch, "power", str(value).lower())
                            for switch, value in zip(switches, values)
                        ],
                    }
                )
                rules.append(
                    _rule(
                        f"{p} {a} reports {state}",
                        _trigger(real_lock, "lock_current_state", state),
                        scene,
                    )
                )
        for adopted, switch, command, target in (
            (lock.lock_command_adopted, lock.lock_command, Command.LOCK, TARGET_LOCKED),
            (lock.unlock_command_adopted, lock.unlock_command, Command.UNLOCK, TARGET_UNLOCKED),
        ):
            if adopted:
                continue
            assert lock.command_key is not None
            key = _bridged(lock.command_key, CATEGORY_LIGHT)
            scene = f"{p} {a} {command}"
            scenes.append(
                {"name": scene, "actions": [_action(real_lock, "lock_target_state", target)]}
            )
            # The switch alone moves no door: the lock's key must be on, at the
            # brightness Home Assistant sets for this command and nothing else does.
            rules.append(
                _rule(
                    f"{p} {a} {command} command",
                    _trigger(_bridged(switch, CATEGORY_SWITCH), "power", "true"),
                    scene,
                    [
                        _condition(key, "power", "==", "true"),
                        _condition(key, "brightness", "==", KEY_VALUES[command]),
                    ],
                )
            )

    return {"prefix": p, "scenes": scenes, "rules": rules}
