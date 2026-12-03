#!/usr/bin/env python3
"""Create the Apple Home scenes and rules HomeKit Lock Sync needs, with HomeClaw's command line.

The list of what is wanted comes from Home Assistant (the `homekit_lock_sync.apple_rules`
action) or from a JSON file holding that action's response. The script compares it with
what exists in Apple Home: it creates what is missing (scenes first, then the rules
linked to them), and it reads every existing scene and rule of the list and brings its
content up to date in place, keeping its id. A scene's actions, a rule's conditions and
the scene a rule is linked to can be changed; a rule's trigger cannot (HomeClaw has no
way to), so a changed trigger stops the run and the rule has to be deleted by hand. A
rule HomeClaw reads back with no trigger at all gets a warning instead, and the rest of
it is still brought up to date: HomeClaw on one Mac can fail to show the trigger of a
rule the home's hub still runs. It
only ever touches scenes and rules whose name starts with the list's prefix ("zz HKLS"),
and it acts on them by id. Whether a rule is enabled is never changed.

By default it is a dry run: it prints the plan and checks every command it would run with
HomeClaw's own --dry-run, so nothing in Apple Home changes. --apply makes the changes.
Scenes and rules with the prefix that are no longer wanted are listed, and only deleted
with --apply --delete. --remove-all wants nothing, so it lists every scene and rule with
the prefix, and with --apply --delete deletes them all; it needs no Home Assistant, for
uninstalling. After applying it reads everything again and checks that each wanted scene
and rule exists once with the wanted content, that each one deleted is gone, and that
everything without the prefix is unchanged.

Every run that reads from Home Assistant first sends it the locks in Apple Home, so
"Add lock" can offer them (`homekit_lock_sync.set_apple_locks`). That writes only Home
Assistant's storage. --locks-only sends them and stops. With each lock goes its model and
HomeKit device id, read from a copy of Apple's own HomeKit store on this Mac
(~/Library/HomeKit/core.sqlite; the live file is only read, to copy it, and never
written), so the integration can match the lock to its record on the Thread network for
its reachability check. HomeClaw cannot give the device id. If the store cannot be read,
or a lock cannot be matched in it for certain, that lock is sent without them and a
warning is printed. --show-locks prints what would be sent and sends nothing.

The Home Assistant token is read from the HKLS_HA_TOKEN environment variable or from
--token-file, never from the command line. Only Python's standard library is used.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Callable, Optional
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_CLI = "/Applications/HomeClaw.app/Contents/MacOS/homeclaw-cli"
SERVICE_PATH = "/api/services/homekit_lock_sync/apple_rules?return_response"
SET_LOCKS_PATH = "/api/services/homekit_lock_sync/set_apple_locks"
# The integration's prefix (APPLE_PREFIX in its const.py), for --remove-all, which asks
# Home Assistant for nothing.
APPLE_PREFIX = "zz HKLS"
# Apple's HomeKit store on a Mac that is a member of the home. Read only to copy it; only
# the copy is opened as a database.
DEFAULT_HOMEKIT_STORE = "~/Library/HomeKit/core.sqlite"
# HomeKit's accessory category of a door lock.
HOMEKIT_LOCK_CATEGORY = 6

# homeclaw-cli parses only "locked" and "unlocked" by name for a lock state; any other
# value of an integer characteristic must be the number (CharacteristicMapper.parseValue,
# checked 2026-11-29). It reads them back as words. HomeKit: 2 jammed, 3 unknown.
HOMECLAW_VALUES = {
    "lock_current_state": {"jammed": "2", "unknown": "3"},
}


def homeclaw_value(characteristic: str, value: str) -> str:
    """The value as homeclaw-cli can parse it when creating."""
    return HOMECLAW_VALUES.get(characteristic, {}).get(value, value)


# HomeClaw reads values back in more than one form: a scene's power as "0" where "false"
# was sent, a condition's lock state as "1", a trigger's lock state as "jammed". Both
# sides are compared in HomeKit's numbers.
HOMEKIT_NUMBERS = {
    "power": {"false": "0", "true": "1"},
    "lock_current_state": {
        "unlocked": "0",
        "unsecured": "0",
        "locked": "1",
        "secured": "1",
        "jammed": "2",
        "unknown": "3",
    },
    "lock_target_state": {"unlocked": "0", "unsecured": "0", "locked": "1", "secured": "1"},
}
OPERATORS = {"eq": "==", "ne": "!=", "lt": "<", "lte": "<=", "gt": ">", "gte": ">="}


def homekit_number(characteristic: str, value: Any) -> str:
    """The value in HomeKit's numbers, for comparing what exists with what is wanted."""
    text = str(value).strip().lower()
    text = HOMEKIT_NUMBERS.get(characteristic, {}).get(text, text)
    try:
        number = float(text)
    except ValueError:
        return text
    return str(int(number)) if number.is_integer() else text


class Failure(Exception):
    """An ordinary failure, such as a wrong option or a service that does not answer.
    main() prints it as one line and exits with `code`."""

    code = 1


class InputError(Failure):
    """An option or a file given on the command line cannot be used."""

    code = 2


class HomeClawError(Failure):
    """homeclaw-cli failed."""


class HomeAssistantError(Failure):
    """Home Assistant could not be reached, or did not do what was asked."""


class HomeAssistantHTTPError(HomeAssistantError):
    """Home Assistant answered an action with an HTTP error other than 401 or 403."""

    def __init__(self, code: int, body: str, action: str) -> None:
        super().__init__(f"Home Assistant answered {code} to {action}: {body}.")
        self.status = code
        self.body = body


# --- Planning (no HomeClaw calls) -------------------------------------------------------


@dataclass
class SceneToCreate:
    name: str
    # [{"accessory_id", "characteristic", "value"}], with the names kept for printing.
    actions: list[dict[str, str]]


@dataclass
class RuleToCreate:
    name: str
    trigger: dict[str, str]
    conditions: list[dict[str, str]]
    scene: str


@dataclass
class SceneUpdate:
    """An existing scene whose actions are not the wanted ones."""

    name: str
    id: str
    old: list[dict[str, str]]  # as read back: {"accessory_id", "accessory", ...}
    actions: list[dict[str, str]]  # wanted, resolved like SceneToCreate.actions


@dataclass
class ConditionEdit:
    """An existing rule whose conditions are not the wanted ones."""

    name: str
    id: str
    old: list[dict[str, str]]
    conditions: list[dict[str, str]]  # wanted, resolved like RuleToCreate.conditions


@dataclass
class Rewire:
    """An existing rule not linked to (only) the wanted scene."""

    name: str
    id: str
    remove: list[dict[str, str]]  # linked scenes to detach: {"id", "name"}
    scene: str  # the wanted scene's name
    add: bool  # False when the wanted scene is already linked


@dataclass
class Plan:
    prefix: str
    create_scenes: list[SceneToCreate] = field(default_factory=list)
    create_rules: list[RuleToCreate] = field(default_factory=list)
    existing_scenes: dict[str, str] = field(default_factory=dict)  # wanted name -> id
    existing_rules: dict[str, str] = field(default_factory=dict)
    update_scenes: list[SceneUpdate] = field(default_factory=list)
    edit_conditions: list[ConditionEdit] = field(default_factory=list)
    rewires: list[Rewire] = field(default_factory=list)
    delete_scenes: list[dict[str, str]] = field(default_factory=list)  # {"name", "id"}
    delete_rules: list[dict[str, str]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # What could not be checked; the run goes on.
    warnings: list[str] = field(default_factory=list)
    # What was found other than asked, without harm; the run goes on.
    notes: list[str] = field(default_factory=list)
    # Names of accessories by id, for printing what exists.
    names: dict[str, str] = field(default_factory=dict)

    @property
    def changed_rules(self) -> list[str]:
        names = [e.name for e in self.edit_conditions] + [r.name for r in self.rewires]
        return sorted(set(names))

    @property
    def has_changes(self) -> bool:
        return bool(
            self.create_scenes
            or self.create_rules
            or self.update_scenes
            or self.edit_conditions
            or self.rewires
        )


def owned(name: str, prefix: str) -> bool:
    """True for a scene or rule this script manages."""
    return name.startswith(prefix + " ")


SerialLookup = Callable[[str], Optional[str]]
Reader = Callable[[str], dict[str, Any]]


def from_home_assistant(accessory: dict[str, Any]) -> bool:
    """True for an accessory shared by a HomeKit Bridge of Home Assistant."""
    bridge = accessory.get("bridge")
    return isinstance(bridge, dict) and bridge.get("manufacturer") == "Home Assistant"


class AccessoryIndex:
    """Find an accessory for a reference in the wanted list.

    A reference with a `serial_number` is an accessory HomeKit Bridge shares, and
    HomeKit Bridge sets the serial number to the entity id. It is found by that, among the
    accessories of Home Assistant bridges with its category, so a duplicate name (an
    existing helper called the same as one of the integration's switches) or a rename in
    the Home app does not matter. `homeclaw-cli list` does not show serial numbers, so
    they are read with `get`, the accessories with the expected name first.

    A reference with a `homeclaw_id` (the lock itself, picked in "Add lock") is found by
    that id, so a second lock of the same name or a rename in the Home app does not
    matter. HomeKit gives each app on each Mac ids of its own, and a lock paired again
    gets a new one, so an id not in the home is not an error: the lock is then found by
    name, with a note.

    Any other reference is found by Apple Home name and HomeKit category. Names are not
    unique in a home (a lock and a contact sensor can both be "Front Door"), so the
    category is part of the key. A name matches the accessory's `name`; only if nothing
    matches is `display_name` (room and name) tried. The lock is never shared by a Home
    Assistant bridge, so those accessories are left out: a bridge that includes the
    `lock` domain shares the integration's own lock entity back to Apple Home, under the
    lock's name.
    """

    def __init__(
        self, accessories: list[dict[str, Any]], serial_of: SerialLookup | None = None
    ) -> None:
        self._accessories = accessories
        self._serial_of = serial_of
        self._serials: dict[str, str | None] = {}
        self.notes: list[str] = []

    def _note(self, note: str) -> None:
        if note not in self.notes:
            self.notes.append(note)

    def _serial(self, accessory: dict[str, Any]) -> str | None:
        accessory_id = accessory["id"]
        if accessory_id not in self._serials:
            assert self._serial_of is not None
            self._serials[accessory_id] = self._serial_of(accessory_id)
        return self._serials[accessory_id]

    def resolve(self, ref: dict[str, str], errors: list[str]) -> dict[str, Any] | None:
        if ref.get("serial_number"):
            if self._serial_of is not None:
                return self._by_serial(ref, errors)
            return self._by_name(ref, errors, self._accessories)
        own = [a for a in self._accessories if not from_home_assistant(a)]
        if ref.get("homeclaw_id"):
            return self._by_id(ref, errors, own)
        return self._by_name(ref, errors, own)

    def _by_id(
        self, ref: dict[str, str], errors: list[str], own: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        name, category, accessory_id = ref["name"], ref["category"], ref["homeclaw_id"]
        found = next((a for a in self._accessories if a["id"] == accessory_id), None)
        if found is None:
            accessory = self._by_name(ref, errors, own)
            if accessory is not None:
                self._note(
                    f'{category} "{name}": its HomeClaw id {accessory_id} is not in this home '
                    "(paired again, or another Mac), so it was found by name; save its "
                    "Reconfigure step after this script has sent the locks, to store the new id"
                )
            return accessory
        if found.get("category") != category or from_home_assistant(found):
            what = (
                "shared by a Home Assistant bridge"
                if from_home_assistant(found)
                else f'a {found.get("category")}'
            )
            message = (
                f'the HomeClaw id {accessory_id} of {category} "{name}" is "{found.get("name")}", '
                f"{what}, not the {category}"
            )
            if message not in errors:
                errors.append(message)
            return None
        if name not in (found.get("name"), found.get("display_name")):
            self._note(
                f'{category} "{name}" is named "{found.get("name")}" in Apple Home now (found by '
                f'its HomeClaw id); rule and scene names keep "{name}" until its name in Apple '
                "Home is changed in its Reconfigure step"
            )
        return found

    def _by_serial(self, ref: dict[str, str], errors: list[str]) -> dict[str, Any] | None:
        name, category, serial = ref["name"], ref["category"], ref["serial_number"]
        candidates = [
            a
            for a in self._accessories
            if a.get("category") == category and from_home_assistant(a)
        ]
        named = [a for a in candidates if name in (a.get("name"), a.get("display_name"))]
        named_ids = {a["id"] for a in named}
        # The first group with a match wins: another accessory with the same serial number
        # would be the same entity on a second bridge, so either would do.
        for group in (named, [a for a in candidates if a["id"] not in named_ids]):
            found = [a for a in group if self._serial(a) == serial]
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                message = f'{len(found)} {category} accessories have serial number "{serial}"'
                if message not in errors:
                    errors.append(message)
                return None
        message = (
            f'no {category} accessory with serial number "{serial}" ("{name}"); '
            "is that entity shared with HomeKit Bridge, and has the bridge been restarted?"
        )
        if message not in errors:
            errors.append(message)
        return None

    def _by_name(
        self, ref: dict[str, str], errors: list[str], accessories: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        name, category = ref["name"], ref["category"]
        for key in ("name", "display_name"):
            found = [
                a
                for a in accessories
                if a.get(key) == name and a.get("category") == category
            ]
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                rooms = ", ".join(sorted(str(a.get("room")) for a in found))
                message = f'{len(found)} {category} accessories named "{name}" (rooms: {rooms})'
                if message not in errors:
                    errors.append(message)
                return None
        message = f'no {category} accessory named "{name}"'
        if message not in errors:
            errors.append(message)
        return None


def _resolved(index: AccessoryIndex, ref: dict[str, str], errors: list[str]) -> dict[str, str]:
    accessory = index.resolve(ref, errors)
    return {"accessory_id": accessory["id"] if accessory else "", "accessory": ref["name"]}


def _action_key(a: dict[str, Any]) -> tuple:
    characteristic = a.get("characteristic") or a.get("property") or ""
    return (a.get("accessory_id"), characteristic, homekit_number(characteristic, a.get("value")))


def _condition_key(c: dict[str, Any]) -> tuple:
    operator = str(c.get("operator", "==")).strip()
    return _action_key(c) + (OPERATORS.get(operator, operator),)


def _same(old: list[dict[str, Any]], new: list[dict[str, Any]], key: Callable) -> bool:
    """The same items, in any order."""
    return sorted(map(key, old), key=repr) == sorted(map(key, new), key=repr)


def _old_trigger(detail: dict[str, Any]) -> dict[str, str] | None:
    """A rule's trigger as read back, if it is one characteristic event."""
    events = [e for e in detail.get("events", []) if e.get("type", "characteristic") == "characteristic"]
    if len(events) != 1 or len(detail.get("events", [])) != 1:
        return None
    event = events[0]
    return {
        "accessory_id": event.get("accessory_id"),
        "accessory": event.get("accessory", ""),
        "characteristic": event.get("characteristic"),
        "value": event.get("trigger_value"),
    }


def make_plan(
    wanted: dict[str, Any],
    accessories: list[dict[str, Any]],
    scenes: list[dict[str, Any]],
    automations: list[dict[str, Any]],
    serial_of: SerialLookup | None = None,
    read_scene: Reader | None = None,
    read_rule: Reader | None = None,
) -> Plan:
    """Compare what is wanted with what exists. Calls HomeClaw only through serial_of,
    to read serial numbers (without it, every accessory is found by name), and through
    read_scene and read_rule, to read the content of existing scenes and rules (without
    them, an existing item counts as up to date)."""
    prefix = wanted["prefix"]
    plan = Plan(prefix=prefix)
    errors = plan.errors
    index = AccessoryIndex(accessories, serial_of)
    plan.names = {a["id"]: a.get("name", a["id"]) for a in accessories}

    wanted_scenes = {s["name"]: s for s in wanted["scenes"]}
    wanted_rules = {r["name"]: r for r in wanted["rules"]}
    for kind, items, unique in (
        ("scene", wanted["scenes"], wanted_scenes),
        ("rule", wanted["rules"], wanted_rules),
    ):
        if len(unique) != len(items):
            errors.append(f"the wanted list names a {kind} twice")
        for item in items:
            if not owned(item["name"], prefix):
                errors.append(f'wanted {kind} "{item["name"]}" does not start with "{prefix} "')

    def by_name(items: list[dict[str, Any]], kind: str) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for item in items:
            name = item.get("name", "")
            if not owned(name, prefix):
                continue
            if name in result:
                errors.append(
                    f'two {kind}s in Apple Home are named "{name}" '
                    f'({result[name]["id"]}, {item["id"]}); remove one by hand'
                )
            result[name] = item
        return result

    have_scenes = by_name(scenes, "scene")
    have_rules = by_name(automations, "automation")

    for name, scene in wanted_scenes.items():
        actions = []
        for action in scene["actions"]:
            resolved = _resolved(index, action["accessory"], errors)
            resolved.update(characteristic=action["characteristic"], value=action["value"])
            actions.append(resolved)
        if name not in have_scenes:
            plan.create_scenes.append(SceneToCreate(name, actions))
            continue
        scene_id = have_scenes[name]["id"]
        plan.existing_scenes[name] = scene_id
        if read_scene is not None:
            old = read_scene(scene_id).get("actions", [])
            if not _same(old, actions, _action_key):
                plan.update_scenes.append(SceneUpdate(name, scene_id, old, actions))

    for name, rule in wanted_rules.items():
        if rule["scene"] not in wanted_scenes:
            errors.append(f'rule "{name}" uses scene "{rule["scene"]}", which is not wanted')
        trigger = _resolved(index, rule["trigger"]["accessory"], errors)
        trigger.update(
            characteristic=rule["trigger"]["characteristic"], value=rule["trigger"]["value"]
        )
        conditions = []
        for condition in rule["conditions"]:
            resolved = _resolved(index, condition["accessory"], errors)
            resolved.update(
                characteristic=condition["characteristic"],
                operator=condition["operator"],
                value=condition["value"],
            )
            conditions.append(resolved)
        if name not in have_rules:
            plan.create_rules.append(RuleToCreate(name, trigger, conditions, rule["scene"]))
            continue
        rule_id = have_rules[name]["id"]
        plan.existing_rules[name] = rule_id
        if read_rule is None:
            continue
        detail = read_rule(rule_id)
        old_trigger = _old_trigger(detail)
        if detail.get("events") == []:
            # HomeClaw shows no trigger event when this Mac cannot see it, although the
            # home's hub may still run the rule (seen for rules the hub ran fine).
            # Deleting a working rule would be worse than not checking it.
            plan.warnings.append(
                f'HomeClaw on this Mac shows no trigger for rule "{name}" ({rule_id}); '
                "its trigger was not checked"
            )
        elif old_trigger is None or _action_key(old_trigger) != _action_key(trigger):
            was = (
                _text(plan, old_trigger)
                if old_trigger is not None
                else str(detail.get("event_summary") or f'{len(detail.get("events", []))} events')
            )
            errors.append(
                f'rule "{name}" ({rule_id}) has the trigger {was}, and {_text(plan, trigger)} '
                "is wanted; HomeClaw cannot change a trigger: delete the rule by hand "
                f"(automations delete {rule_id}) and run this again"
            )
            continue
        old_conditions = [
            c
            for c in detail.get("conditions", [])
            if c.get("type", "characteristic") == "characteristic"
        ]
        if not _same(old_conditions, conditions, _condition_key):
            plan.edit_conditions.append(ConditionEdit(name, rule_id, old_conditions, conditions))
        linked = [
            {"id": s["id"], "name": s.get("name", s["id"])} for s in detail.get("action_sets", [])
        ]
        wanted_id = have_scenes.get(rule["scene"], {}).get("id")
        remove = [s for s in linked if s["id"] != wanted_id]
        add = wanted_id is None or wanted_id not in {s["id"] for s in linked}
        if remove or add:
            plan.rewires.append(Rewire(name, rule_id, remove, rule["scene"], add))

    plan.notes = index.notes
    plan.delete_rules = [
        {"name": name, "id": item["id"]}
        for name, item in sorted(have_rules.items())
        if name not in wanted_rules
    ]
    plan.delete_scenes = [
        {"name": name, "id": item["id"]}
        for name, item in sorted(have_scenes.items())
        if name not in wanted_scenes
    ]
    return plan


def _name(plan: Plan, item: dict[str, Any]) -> str:
    return plan.names.get(item.get("accessory_id") or "") or item.get("accessory") or str(
        item.get("accessory_id")
    )


def _text(plan: Plan, item: dict[str, Any]) -> str:
    """An action, trigger or condition as text, with the value in HomeKit's numbers."""
    characteristic = item.get("characteristic") or item.get("property") or ""
    operator = item.get("operator")
    sign = OPERATORS.get(operator, operator) if operator else "="
    value = homekit_number(characteristic, item.get("value"))
    return f"{_name(plan, item)} {characteristic} {sign} {value}"


def format_plan(plan: Plan) -> str:
    """The plan as text for the terminal."""
    lines = [f'Prefix: "{plan.prefix}"']

    def action_text(a: dict[str, str]) -> str:
        return f'{a["accessory"]} {a["characteristic"]} = {a["value"]}'

    def joined(items: list[dict[str, Any]], separator: str) -> str:
        return separator.join(_text(plan, item) for item in items) or "none"

    updated = {u.name for u in plan.update_scenes}
    lines.append(
        f"Scenes: {len(plan.create_scenes)} to create, {len(updated)} to change, "
        f"{len(plan.existing_scenes) - len(updated)} unchanged, "
        f"{len(plan.delete_scenes)} no longer wanted"
    )
    for scene in plan.create_scenes:
        lines.append(f"  + {scene.name}: " + "; ".join(action_text(a) for a in scene.actions))
    for update in plan.update_scenes:
        lines.append(
            f"  ~ {update.name}: was {joined(update.old, '; ')}; "
            f"now {joined(update.actions, '; ')}"
        )
    for item in plan.delete_scenes:
        lines.append(f'  - {item["name"]} ({item["id"]})')
    changed = plan.changed_rules
    lines.append(
        f"Rules: {len(plan.create_rules)} to create, {len(changed)} to change, "
        f"{len(plan.existing_rules) - len(changed)} unchanged, "
        f"{len(plan.delete_rules)} no longer wanted"
    )
    for rule in plan.create_rules:
        text = f"  + {rule.name}: when {action_text(rule.trigger)}"
        for c in rule.conditions:
            text += f' and {c["accessory"]} {c["characteristic"]} {c["operator"]} {c["value"]}'
        lines.append(text + f" -> {rule.scene}")
    for edit in plan.edit_conditions:
        lines.append(
            f"  ~ {edit.name}: conditions were {joined(edit.old, ' and ')}; "
            f"now {joined(edit.conditions, ' and ')}"
        )
    for rewire in plan.rewires:
        was = ", ".join(s["name"] for s in rewire.remove) if rewire.remove else "none"
        if not rewire.add:
            was = f"{rewire.scene}, {was}"
        lines.append(f"  ~ {rewire.name}: scene was {was}; now {rewire.scene}")
    for item in plan.delete_rules:
        lines.append(f'  - {item["name"]} ({item["id"]})')
    if plan.notes:
        lines.append("Notes (the run goes on):")
        lines.extend(f"  * {note}" for note in plan.notes)
    if plan.warnings:
        lines.append("Warnings (the run goes on):")
        lines.extend(f"  ? {warning}" for warning in plan.warnings)
    if plan.errors:
        lines.append("Problems (nothing will be changed):")
        lines.extend(f"  ! {error}" for error in plan.errors)
    return "\n".join(lines)


# --- HomeClaw ---------------------------------------------------------------------------


Runner = Callable[..., "subprocess.CompletedProcess[str]"]
# How long one homeclaw-cli command may take.
HOMECLAW_TIMEOUT = 900


def _one_line(text: str, limit: int = 200) -> str:
    """text with its whitespace folded to single spaces, cut at limit characters."""
    return " ".join(text.split())[:limit]


class HomeClaw:
    """Thin wrapper around homeclaw-cli. Every call asks for JSON output."""

    def __init__(self, cli: str, home: str | None = None, runner: Runner = subprocess.run):
        self.cli = cli
        self.home = home
        self.runner = runner

    def _run(self, args: list[str], stdin: str | None = None, home: bool = True) -> Any:
        command = [self.cli, *args, "--json"]
        if self.home and home:
            command += ["--home", self.home]
        what = " ".join(args[:2])
        try:
            result = self.runner(
                command, input=stdin, capture_output=True, text=True, timeout=HOMECLAW_TIMEOUT
            )
        except FileNotFoundError as err:
            raise HomeClawError(
                f"homeclaw-cli not found at {self.cli}. Install HomeClaw (see the README), "
                "or give the path of its homeclaw-cli with --cli."
            ) from err
        except OSError as err:
            raise HomeClawError(
                f"cannot run homeclaw-cli at {self.cli}: {err.strerror or err}. Give the path "
                "of HomeClaw's homeclaw-cli with --cli."
            ) from err
        except subprocess.TimeoutExpired as err:
            raise HomeClawError(
                f'homeclaw-cli did not answer "{what}" within {HOMECLAW_TIMEOUT // 60} '
                "minutes. Check that HomeClaw is running and can reach the home, then run again."
            ) from err
        if result.returncode != 0:
            raise HomeClawError(
                f"{what} failed ({result.returncode}): "
                f"{(result.stderr or result.stdout).strip()}"
            )
        if not result.stdout.strip():
            return None
        try:
            return json.loads(result.stdout)
        except ValueError as err:
            raise HomeClawError(
                f'homeclaw-cli {what} did not print JSON: "{_one_line(result.stdout)}". '
                "Check that HomeClaw is running and up to date."
            ) from err

    def accessories(self) -> list[dict[str, Any]]:
        return self._run(["list"])

    def locks(self) -> list[dict[str, str | None]]:
        """The lock accessories in Apple Home, as "Add lock" offers them: id, name and
        room. A lock shared by a Home Assistant bridge is left out."""
        return [
            {"id": a["id"], "name": a.get("name"), "room": a.get("room")}
            for a in self._run(["list", "--category", "lock"])
            if a.get("category") == "lock" and a.get("name") and not from_home_assistant(a)
        ]

    def home_name(self) -> str | None:
        """The name of the home HomeClaw works in: the one --home names (by name or id),
        else the one HomeClaw has selected (`config --default-home`), else its primary
        home. None if that is not exactly one home. HomeClaw's home ids are its own, not
        those of Apple's store, so the store is matched by this name."""
        config = self._run(["config"], home=False) or {}
        homes = config.get("available_homes") or []
        if self.home:
            found = [h for h in homes if self.home in (h.get("id"), h.get("name"))]
        else:
            found = [h for h in homes if h.get("is_selected")] or [
                h for h in homes if h.get("is_primary")
            ]
        return found[0].get("name") if len(found) == 1 else None

    def cached_serial_number(self, accessory_id: str) -> str | None:
        """The serial number in HomeClaw's cache, without reading the accessory."""
        return self._serial_from(self._run(["get", accessory_id, "--no-refresh"]))

    def serial_number(self, accessory_id: str) -> str | None:
        """The accessory's HomeKit serial number, from `get`.

        First with --no-refresh, which returns HomeClaw's cached values: a serial number
        never changes, and a live read fails the whole `get` if any one characteristic
        does not answer. Until HomeClaw has read the accessory live once, the cache holds
        "--" instead of the serial number (seen 2026-11-29), so then read it live.
        """
        serial = self._serial_from(self._run(["get", accessory_id, "--no-refresh"]))
        if serial is None:
            serial = self._serial_from(self._run(["get", accessory_id]))
        return serial

    @staticmethod
    def _serial_from(details: Any) -> str | None:
        for service in (details or {}).get("services", []):
            for characteristic in service.get("characteristics", []):
                if characteristic.get("name") == "serial_number":
                    value = characteristic.get("value")
                    if value is None or str(value).strip() in ("", "--"):
                        return None
                    return str(value)
        return None

    def scenes(self) -> list[dict[str, Any]]:
        return self._run(["scenes"])

    def automations(self) -> list[dict[str, Any]]:
        return self._run(["automations", "list"])

    def scene_detail(self, scene_id: str) -> dict[str, Any]:
        """A scene with its actions."""
        return self._run(["get-scene", scene_id]) or {}

    def rule_detail(self, rule_id: str) -> dict[str, Any]:
        """A rule with its trigger events, conditions and linked scenes."""
        return self._run(["automations", "get", rule_id]) or {}

    @staticmethod
    def _scene_actions(actions: list[dict[str, str]]) -> list[dict[str, str]]:
        return [
            {
                "accessory_id": a["accessory_id"],
                "characteristic": a["characteristic"],
                "value": homeclaw_value(a["characteristic"], a["value"]),
            }
            for a in actions
        ]

    @staticmethod
    def _condition_args(conditions: list[dict[str, str]]) -> list[str]:
        args: list[str] = []
        for c in conditions:
            args += [
                "--condition-json",
                json.dumps(
                    {
                        "accessory": c["accessory_id"],
                        "property": c["characteristic"],
                        "operator": c["operator"],
                        "value": homeclaw_value(c["characteristic"], c["value"]),
                    }
                ),
            ]
        return args

    def create_scene(self, scene: SceneToCreate, dry_run: bool) -> Any:
        body = {"name": scene.name, "actions": self._scene_actions(scene.actions)}
        args = ["import-scene", "-"] + (["--dry-run"] if dry_run else [])
        return self._run(args, stdin=json.dumps(body))

    def update_scene(self, update: SceneUpdate, dry_run: bool) -> Any:
        """Replace a scene's actions, by id; the scene keeps its id and its rules."""
        body = {"id": update.id, "actions": self._scene_actions(update.actions)}
        args = ["update-scene", "-"] + (["--dry-run"] if dry_run else [])
        return self._run(args, stdin=json.dumps(body))

    def edit_conditions(self, edit: ConditionEdit, dry_run: bool) -> Any:
        """Replace all of a rule's conditions, by id."""
        args = ["automations", "edit", edit.id]
        args += self._condition_args(edit.conditions) or ["--clear-conditions"]
        return self._run(args + (["--dry-run"] if dry_run else []))

    def rewire(self, rewire: Rewire, scene_id: str | None, dry_run: bool) -> Any:
        """Link a rule to the wanted scene and unlink the others, by id."""
        args = ["automations", "rewire", rewire.id]
        if rewire.add:
            assert scene_id is not None
            args += ["--add-scene", scene_id]
        for scene in rewire.remove:
            args += ["--remove-scene", scene["id"]]
        return self._run(args + (["--dry-run"] if dry_run else []))

    @staticmethod
    def rule_args(
        rule: RuleToCreate,
        scene_id: str | None,
        inline_actions: list[dict[str, str]] | None = None,
    ) -> list[str]:
        """Arguments for `automations create`: linked to a scene by id, or (for checking a
        rule whose scene does not exist yet) with the scene's actions inline."""
        args = [
            "automations",
            "create",
            "--name",
            rule.name,
            "--accessory",
            rule.trigger["accessory_id"],
            "--characteristic",
            rule.trigger["characteristic"],
            "--trigger-value",
            homeclaw_value(rule.trigger["characteristic"], rule.trigger["value"]),
        ]
        args += HomeClaw._condition_args(rule.conditions)
        if scene_id is not None:
            args += ["--scene", scene_id]
        else:
            for a in inline_actions or []:
                args += [
                    "--action-json",
                    json.dumps(
                        {
                            "accessory": a["accessory_id"],
                            "property": a["characteristic"],
                            "value": homeclaw_value(a["characteristic"], a["value"]),
                        }
                    ),
                ]
        return args

    def create_rule(
        self,
        rule: RuleToCreate,
        scene_id: str | None,
        dry_run: bool,
        inline_actions: list[dict[str, str]] | None = None,
    ) -> Any:
        args = self.rule_args(rule, scene_id, inline_actions)
        return self._run(args + (["--dry-run"] if dry_run else []))

    def delete_rule(self, rule_id: str) -> Any:
        return self._run(["automations", "delete", rule_id])

    def delete_scene(self, scene_id: str) -> Any:
        return self._run(["delete-scene", scene_id])


# --- Running ----------------------------------------------------------------------------


def check_url(url: str) -> None:
    """Raise InputError unless url is an http or https URL with a host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise InputError(
            f'--ha-url "{url}" is not a URL; give it with http:// or https://, for example '
            "http://homeassistant.local:8123."
        )


def _post(url: str, token: str, path: str, data: bytes, action: str) -> bytes:
    """Call one of the integration's actions and return the answer's body.

    A 401 or 403 is a token Home Assistant does not take (a wrong one, or one of a user
    who is not an administrator): HomeAssistantError. Any other HTTP error is
    HomeAssistantHTTPError, for the caller to explain.
    """
    request = urllib.request.Request(
        url.rstrip("/") + path,
        data=data,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as err:
        if err.code in (401, 403):
            raise HomeAssistantError(
                f"Home Assistant refused the token ({err.code}). Use a long-lived access "
                "token of an administrator, made in your Home Assistant profile under Security."
            ) from err
        body = _one_line(err.read().decode(errors="replace"))
        raise HomeAssistantHTTPError(err.code, body, action) from err
    except urllib.error.URLError as err:
        raise HomeAssistantError(
            f"cannot reach Home Assistant at {url}: {err.reason}. Check --ha-url (or "
            "HKLS_HA_URL) and that Home Assistant is running."
        ) from err
    except OSError as err:
        # A timeout or a dropped connection while reading the answer.
        raise HomeAssistantError(
            f"cannot reach Home Assistant at {url}: {err}. Check --ha-url (or "
            "HKLS_HA_URL) and that Home Assistant is running."
        ) from err


def fetch_wanted(url: str, token: str) -> dict[str, Any]:
    """Call the homekit_lock_sync.apple_rules action and return its response."""
    try:
        body = _post(url, token, SERVICE_PATH, b"{}", "homekit_lock_sync.apple_rules")
    except HomeAssistantHTTPError as err:
        # 400 is what Home Assistant answers when the action is not there (the
        # integration not added) or the integration is not loaded.
        if err.status != 400:
            raise
        raise HomeAssistantError(
            f"Home Assistant has no HomeKit Lock Sync set up (400: {err.body}). Add the "
            "integration under Settings → Devices & services, then run again."
        ) from err
    try:
        answer = json.loads(body)
    except ValueError:
        answer, reason = None, "not JSON"
    else:
        reason = "no service_response"
    if not isinstance(answer, dict) or "service_response" not in answer:
        raise HomeAssistantError(
            f"the answer from {url} is not Home Assistant's ({reason}). Check --ha-url."
        )
    return answer["service_response"]


def send_locks(url: str, token: str, locks: list[dict[str, str | None]]) -> None:
    """Call the homekit_lock_sync.set_apple_locks action with the locks in Apple Home."""
    _post(
        url,
        token,
        SET_LOCKS_PATH,
        json.dumps({"locks": locks}).encode(),
        "homekit_lock_sync.set_apple_locks",
    )


class StoreError(Exception):
    """Apple's HomeKit store could not be copied or read."""


@dataclass
class StoreAccessory:
    """One accessory row of Apple's HomeKit store."""

    name: str | None
    model: str | None
    serial: str | None
    device_id: str | None
    category: int | None
    home: str | None


STORE_QUERY = """
SELECT COALESCE(a.ZCONFIGUREDNAME, a.ZPROVIDEDNAME), a.ZMODEL, a.ZSERIALNUMBER,
       COALESCE(a.ZPAIRINGUSERNAME, a.ZIDENTIFIER), a.ZACCESSORYCATEGORY, h.ZNAME
FROM ZMKFACCESSORY AS a LEFT JOIN ZMKFHOME AS h ON a.ZHOME = h.Z_PK
"""


def read_homekit_store(store: str) -> tuple[list[str], list[StoreAccessory]]:
    """The home names and accessories in Apple's HomeKit store.

    The store (with its -wal and -shm files) is copied to a temporary directory and only
    the copy is opened, so nothing here can write to ~/Library/HomeKit. Reading it may
    need Full Disk Access for the app the script runs in.
    """
    live = Path(store).expanduser()
    with tempfile.TemporaryDirectory(prefix="hkls-homekit-") as directory:
        copy = Path(directory) / live.name
        try:
            shutil.copyfile(str(live), str(copy))
            for suffix in ("-wal", "-shm"):
                side = live.with_name(live.name + suffix)
                if side.is_file():
                    shutil.copyfile(str(side), str(copy.with_name(copy.name + suffix)))
        except OSError as err:
            raise StoreError(f"cannot copy {live}: {err}") from err
        try:
            connection = sqlite3.connect(str(copy))
            try:
                homes = [row[0] for row in connection.execute("SELECT ZNAME FROM ZMKFHOME")]
                rows = connection.execute(STORE_QUERY).fetchall()
            finally:
                connection.close()
        except sqlite3.Error as err:
            raise StoreError(f"cannot read the copy of {live}: {err}") from err
    accessories = [
        StoreAccessory(
            name=row[0],
            model=row[1],
            serial=row[2],
            device_id=row[3],
            category=row[4] if isinstance(row[4], int) else None,
            home=row[5],
        )
        for row in rows
    ]
    return homes, accessories


def add_store_fields(
    locks: list[dict[str, str | None]],
    homes: list[str],
    accessories: list[StoreAccessory],
    home: str | None,
    serial_of: SerialLookup,
) -> tuple[list[dict[str, str | None]], list[str]]:
    """Each lock with its model and device id from the store, and warnings.

    A lock is matched by its name and the door lock category, among the accessories of
    HomeClaw's home only (another home can have a lock of the same name, and a contact
    sensor can share a lock's name), and by its serial number too where HomeClaw has it
    cached. A lock not matched to exactly one row is left without them; so is a device id
    that two locks would get.
    """
    joined = [dict(lock) for lock in locks]
    if home is None:
        return joined, ["HomeClaw's home is not known; the locks are sent without model and device id."]
    if homes.count(home) != 1:
        return joined, [
            (
                f"Apple's HomeKit store has {homes.count(home)} homes named {home!r}; "
                "the locks are sent without model and device id."
            )
        ]
    in_home = [
        a for a in accessories if a.home == home and a.category == HOMEKIT_LOCK_CATEGORY
    ]
    warnings: list[str] = []
    for lock in joined:
        found = [a for a in in_home if a.name == lock["name"]]
        serial = serial_of(str(lock["id"])) if found else None
        if serial:
            found = [a for a in found if a.serial == serial]
        if len(found) != 1 or not found[0].device_id:
            what = (
                "no lock" if not found else
                f"{len(found)} locks" if len(found) > 1 else "a lock without a device id"
            )
            with_serial = f" with serial number {serial}" if serial else ""
            warnings.append(
                f"{lock['name']}: {what} of that name{with_serial} in {home!r} in Apple's "
                "HomeKit store; sent without model and device id."
            )
            continue
        lock["device_id"] = found[0].device_id
        if found[0].model:
            lock["model"] = found[0].model
    counts = Counter(lock.get("device_id") for lock in joined if lock.get("device_id"))
    for lock in joined:
        if counts.get(lock.get("device_id"), 0) > 1:
            warnings.append(
                f"{lock['name']}: device id {lock['device_id']} matched more than one lock; "
                "sent without model and device id."
            )
            lock.pop("device_id")
            lock.pop("model", None)
    return joined, warnings


def gather_locks(hc: HomeClaw, store: str, out: Callable[[str], None]) -> list[dict[str, str | None]]:
    """The locks in Apple Home, each with its model and device id where the store gives
    them for certain. Warnings are printed."""
    locks = hc.locks()
    try:
        homes, accessories = read_homekit_store(store)
    except StoreError as err:
        out(
            f"Warning: Apple's HomeKit store could not be read ({err}). The locks are sent "
            "without model and device id. If macOS refused it, give the app this runs in "
            "(Terminal) Full Disk Access."
        )
        return locks
    joined, warnings = add_store_fields(
        locks, homes, accessories, hc.home_name(), hc.cached_serial_number
    )
    for warning in warnings:
        out(f"Warning: {warning}")
    return joined


def describe_lock(lock: dict[str, str | None]) -> str:
    room = f" ({lock['room']})" if lock.get("room") else ""
    if lock.get("device_id"):
        return f"{lock['name']}{room}: model {lock.get('model') or '?'}, device id {lock['device_id']}"
    return f"{lock['name']}{room}: no model or device id"


def offer_locks(
    hc: HomeClaw, url: str, token: str, out: Callable[[str], None], store: str
) -> bool:
    """Send the locks in Apple Home to Home Assistant. False if it did not take them."""
    locks = gather_locks(hc, store, out)
    try:
        send_locks(url, token, locks)
    except HomeAssistantHTTPError as err:
        # 400 is what Home Assistant answers when the action is not there: the
        # integration is not added, or is a version without it. The run goes on.
        if err.status != 400:
            raise
        out(
            f"Home Assistant did not take the list of locks (400: {err.body}). HomeKit Lock "
            'Sync is not set up there, or is a version without this action; "Add lock" '
            "offers only manual entry."
        )
        return False
    names = ", ".join(lock["name"] or "" for lock in locks) or "none"
    with_id = sum(1 for lock in locks if lock.get("device_id"))
    out(
        f'Sent {len(locks)} locks in Apple Home to Home Assistant for "Add lock": {names} '
        f"({with_id} with a device id)."
    )
    return True


def snapshot_others(
    prefix: str, scenes: list[dict[str, Any]], automations: list[dict[str, Any]]
) -> dict[str, Any]:
    """Everything without the prefix, to check afterwards that it did not change."""
    return {
        "scenes": sorted(
            (s["id"], s.get("name", ""), s.get("action_count"))
            for s in scenes
            if not owned(s.get("name", ""), prefix)
        ),
        "automations": sorted(
            (a["id"], a.get("name", ""), a.get("enabled"), a.get("event_summary"))
            for a in automations
            if not owned(a.get("name", ""), prefix)
        ),
    }


def _new_id(result: Any, name: str, listing: Callable[[], list[dict[str, Any]]]) -> str:
    """The id of something just created: from HomeClaw's answer, else by listing."""
    if isinstance(result, dict) and isinstance(result.get("id"), str):
        return result["id"]
    found = [item["id"] for item in listing() if item.get("name") == name]
    if len(found) != 1:
        raise HomeClawError(f'cannot find the id of "{name}" after creating it ({found})')
    return found[0]


@dataclass
class Checked:
    """What HomeClaw's dry run accepted, refused, and could not check."""

    creates: int = 0
    changes: int = 0
    unchecked: int = 0
    failures: list[str] = field(default_factory=list)


def validate(hc: HomeClaw, plan: Plan) -> Checked:
    """Run every create and change with HomeClaw's --dry-run.

    A rewire to a scene this run creates cannot be checked: the scene has no id yet, and
    HomeClaw refuses an unknown scene (and refuses detaching the old scene alone, which
    would leave the rule with none)."""
    checked = Checked()
    planned = {scene.name: scene for scene in plan.create_scenes}

    def attempt(label: str, call: Callable[[], Any]) -> int:
        try:
            call()
        except HomeClawError as err:
            checked.failures.append(f"{label}: {err}")
        return 1

    for scene in plan.create_scenes:
        checked.creates += attempt(
            f"scene {scene.name}", lambda scene=scene: hc.create_scene(scene, dry_run=True)
        )
    for update in plan.update_scenes:
        checked.changes += attempt(
            f"scene {update.name}", lambda update=update: hc.update_scene(update, dry_run=True)
        )
    for edit in plan.edit_conditions:
        checked.changes += attempt(
            f"rule {edit.name}", lambda edit=edit: hc.edit_conditions(edit, dry_run=True)
        )
    for rewire in plan.rewires:
        scene_id = plan.existing_scenes.get(rewire.scene)
        if rewire.add and scene_id is None:
            checked.unchecked += 1
            continue
        checked.changes += attempt(
            f"rule {rewire.name}",
            lambda rewire=rewire, scene_id=scene_id: hc.rewire(rewire, scene_id, dry_run=True),
        )
    for rule in plan.create_rules:
        scene_id = plan.existing_scenes.get(rule.scene)
        inline = None if scene_id else planned[rule.scene].actions
        checked.creates += attempt(
            f"rule {rule.name}",
            lambda rule=rule, scene_id=scene_id, inline=inline: hc.create_rule(
                rule, scene_id, dry_run=True, inline_actions=inline
            ),
        )
    return checked


def apply(hc: HomeClaw, plan: Plan, delete: bool, out: Callable[[str], None]) -> None:
    """Create the missing scenes, update scenes, edit conditions, rewire, then create the
    missing rules; delete what is no longer wanted only when asked. Conditions are
    narrowed before new rules are made, so a request during the run can go unanswered
    but never gets two answers."""
    scene_ids = dict(plan.existing_scenes)
    for scene in plan.create_scenes:
        result = hc.create_scene(scene, dry_run=False)
        scene_ids[scene.name] = _new_id(result, scene.name, hc.scenes)
        out(f"created scene {scene.name} ({scene_ids[scene.name]})")
    for update in plan.update_scenes:
        hc.update_scene(update, dry_run=False)
        out(f"updated scene {update.name} ({update.id})")
    for edit in plan.edit_conditions:
        hc.edit_conditions(edit, dry_run=False)
        out(f"changed the conditions of rule {edit.name} ({edit.id})")
    for rewire in plan.rewires:
        hc.rewire(rewire, scene_ids[rewire.scene], dry_run=False)
        out(f"linked rule {rewire.name} ({rewire.id}) to scene {rewire.scene}")
    for rule in plan.create_rules:
        result = hc.create_rule(rule, scene_ids[rule.scene], dry_run=False)
        out(f"created rule {rule.name} ({_new_id(result, rule.name, hc.automations)})")
    if delete:
        for item in plan.delete_rules:
            hc.delete_rule(item["id"])
            out(f'deleted rule {item["name"]} ({item["id"]})')
        for item in plan.delete_scenes:
            hc.delete_scene(item["id"])
            out(f'deleted scene {item["name"]} ({item["id"]})')


def check_after(
    hc: HomeClaw,
    wanted: dict[str, Any],
    before: dict[str, Any],
    serial_of: SerialLookup | None = None,
    deleted: tuple[tuple[str, dict[str, str]], ...] = (),
) -> tuple[list[str], list[str]]:
    """Each wanted scene and rule exists once with the wanted content, each one deleted
    (kind and item) is gone by id, and nothing without the prefix changed. When nothing
    is wanted, nothing with the prefix may be left. Returns the problems and the warnings
    (what could not be checked)."""
    prefix = wanted["prefix"]
    scenes, automations = hc.scenes(), hc.automations()
    problems = []
    ids = {"scene": {s["id"] for s in scenes}, "rule": {a["id"] for a in automations}}
    problems.extend(
        f'{kind} "{item["name"]}" ({item["id"]}) was deleted but is still there'
        for kind, item in deleted
        if item["id"] in ids[kind]
    )
    for kind, wanted_items, have in (
        ("scene", wanted["scenes"], scenes),
        ("rule", wanted["rules"], automations),
    ):
        names = [item.get("name") for item in have]
        for item in wanted_items:
            if names.count(item["name"]) != 1:
                problems.append(
                    f'{kind} "{item["name"]}" exists {names.count(item["name"])} times'
                )
    again = make_plan(
        wanted,
        hc.accessories(),
        scenes,
        automations,
        serial_of or hc.serial_number,
        hc.scene_detail,
        hc.rule_detail,
    )
    problems.extend(again.errors)
    problems.extend(
        f'scene "{update.name}" does not have the wanted actions' for update in again.update_scenes
    )
    problems.extend(
        f'rule "{edit.name}" does not have the wanted conditions' for edit in again.edit_conditions
    )
    problems.extend(
        f'rule "{rewire.name}" is not linked to the wanted scene' for rewire in again.rewires
    )
    if not wanted["scenes"] and not wanted["rules"]:
        deleted_ids = {item["id"] for _, item in deleted}
        problems.extend(
            f'{kind} "{item["name"]}" ({item["id"]}) starts with "{prefix} " and is still there'
            for kind, items in (("scene", again.delete_scenes), ("rule", again.delete_rules))
            for item in items
            if item["id"] not in deleted_ids
        )
    after = snapshot_others(prefix, scenes, automations)
    for key in ("scenes", "automations"):
        if after[key] != before[key]:
            gone = sorted(set(before[key]) - set(after[key]))
            new = sorted(set(after[key]) - set(before[key]))
            problems.append(f"{key} without the prefix changed: before {gone}, after {new}")
    return problems, again.warnings


def counted(number: int, noun: str) -> str:
    """A count with its noun: "1 scene", "2 scenes"."""
    return f"{number} {noun}{'' if number == 1 else 's'}"


def run(args: argparse.Namespace, hc: HomeClaw, out: Callable[[str], None] = print) -> int:
    if args.show_locks:
        locks = gather_locks(hc, args.homekit_store, out)
        out(f"Would send {len(locks)} locks to Home Assistant (nothing sent):")
        for lock in locks:
            out(f"  {describe_lock(lock)}")
        out(json.dumps({"locks": locks}, indent=2))
        return 0
    if args.remove_all:
        # Wants nothing, so everything with the prefix is no longer wanted.
        wanted = {"prefix": APPLE_PREFIX, "scenes": [], "rules": []}
    elif args.wanted:
        try:
            wanted = json.loads(Path(args.wanted).read_text())
        except (OSError, ValueError) as err:
            raise InputError(
                f"cannot read --wanted {args.wanted}: {getattr(err, 'strerror', None) or err}."
            ) from err
        wanted = wanted.get("service_response", wanted)
    else:
        token = os.environ.get("HKLS_HA_TOKEN")
        if args.token_file:
            try:
                token = Path(args.token_file).expanduser().read_text().strip()
            except (OSError, ValueError) as err:
                raise InputError(
                    f"cannot read --token-file {args.token_file}: "
                    f"{getattr(err, 'strerror', None) or err}."
                ) from err
        if not args.ha_url or not token:
            out(
                "Give --wanted FILE, or --ha-url (or HKLS_HA_URL) and a token "
                "(HKLS_HA_TOKEN or --token-file)."
            )
            return 2
        check_url(args.ha_url)
        sent = offer_locks(hc, args.ha_url, token, out, args.homekit_store)
        if args.locks_only:
            return 0 if sent else 1
        wanted = fetch_wanted(args.ha_url, token)

    # A serial number never changes; read each once, for the plan and the check after.
    serials: dict[str, str | None] = {}

    def serial_of(accessory_id: str) -> str | None:
        if accessory_id not in serials:
            serials[accessory_id] = hc.serial_number(accessory_id)
        return serials[accessory_id]

    scenes, automations = hc.scenes(), hc.automations()
    plan = make_plan(
        wanted, hc.accessories(), scenes, automations, serial_of, hc.scene_detail, hc.rule_detail
    )
    out(format_plan(plan))
    if plan.errors:
        return 2
    unwanted = bool(plan.delete_rules or plan.delete_scenes)
    if args.remove_all:
        if not unwanted:
            out(f'Nothing to delete: no scene or rule starts with "{plan.prefix} ".')
            return 0
        if not args.apply:
            out("Dry run: nothing changed. Run again with --remove-all --apply --delete to delete them.")
            return 0

    # --remove-all only deletes, and validate() checks creates and changes only.
    if not args.remove_all:
        checked = validate(hc, plan)
        if checked.failures:
            out("HomeClaw refused these in its dry run (nothing changed):")
            for failure in checked.failures:
                out(f"  ! {failure}")
            return 2
        line = (
            f"HomeClaw accepted all {checked.creates} creates and {checked.changes} changes "
            "in its dry run."
        )
        if checked.unchecked:
            line += (
                f" {checked.unchecked} scene links to scenes this run creates are checked "
                "only when they are made."
            )
        out(line)

    if not args.apply:
        also = (
            ", and with --apply --delete to also remove what is no longer wanted"
            if unwanted
            else ""
        )
        out(f"Dry run: nothing changed. Run again with --apply to make the changes{also}.")
        return 0
    if not (plan.has_changes or (args.delete and unwanted)):
        hint = " Add --delete to remove what is no longer wanted." if unwanted else ""
        out("Nothing to change." + hint)
        return 0

    before = snapshot_others(plan.prefix, scenes, automations)
    apply(hc, plan, args.delete, out)
    deleted = (
        tuple(("rule", item) for item in plan.delete_rules)
        + tuple(("scene", item) for item in plan.delete_scenes)
        if args.delete
        else ()
    )
    problems, warnings = check_after(hc, wanted, before, serial_of, deleted)
    if warnings:
        out("Check after applying, warnings:")
        for warning in warnings:
            out(f"  ? {warning}")
    if problems:
        out("Check after applying found problems:")
        for problem in problems:
            out(f"  ! {problem}")
        return 1
    except_ = (
        f", except the trigger{'s' if len(warnings) != 1 else ''} of {len(warnings)} "
        f"rule{'s' if len(warnings) != 1 else ''} that HomeClaw does not show (warnings above)"
        if warnings
        else ""
    )
    if args.remove_all:
        out(
            f'Checked: no scene or rule starting with "{plan.prefix} " is left; '
            "nothing without the prefix changed."
        )
        return 0
    gone = (
        f" the {len(deleted)} deleted {'is' if len(deleted) == 1 else 'are'} gone;"
        if deleted
        else ""
    )
    out(
        f"Checked: every wanted scene and rule exists once with the wanted content{except_};"
        f"{gone} nothing without the prefix changed."
    )
    if unwanted and not args.delete:
        left = [
            counted(len(items), kind)
            for items, kind in ((plan.delete_scenes, "scene"), (plan.delete_rules, "rule"))
            if items
        ]
        one = len(plan.delete_scenes) + len(plan.delete_rules) == 1
        out(
            f"Left in place: {' and '.join(left)} no longer wanted. "
            f"Run again with --apply --delete to remove {'it' if one else 'them'}."
        )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wanted", help="JSON file with the apple_rules response")
    source.add_argument(
        "--ha-url", default=os.environ.get("HKLS_HA_URL"), help="Home Assistant URL"
    )
    parser.add_argument("--token-file", help="file holding a long-lived access token")
    parser.add_argument("--home", help="Apple Home name or UUID (default: HomeClaw's)")
    parser.add_argument("--cli", default=DEFAULT_CLI, help="path to homeclaw-cli")
    parser.add_argument(
        "--locks-only",
        action="store_true",
        help='only send the locks in Apple Home to Home Assistant, for "Add lock"',
    )
    parser.add_argument(
        "--show-locks",
        action="store_true",
        help="print the locks that would be sent, with model and device id from Apple's "
        "HomeKit store, and send nothing (needs no Home Assistant)",
    )
    parser.add_argument(
        "--homekit-store",
        default=DEFAULT_HOMEKIT_STORE,
        help="Apple's HomeKit store, read from a copy (default: %(default)s)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="create what is missing and update what differs"
    )
    parser.add_argument(
        "--delete",
        action="store_true",
        help="with --apply, also delete prefixed scenes and rules no longer wanted",
    )
    parser.add_argument(
        "--remove-all",
        action="store_true",
        help=f'want nothing: list every scene and rule starting with "{APPLE_PREFIX} ", and '
        "with --apply --delete delete them, for uninstalling (needs no Home Assistant)",
    )
    args = parser.parse_args(argv)
    if args.delete and not args.apply:
        parser.error("--delete needs --apply")
    if args.locks_only and (args.wanted or args.apply):
        parser.error("--locks-only takes neither --wanted nor --apply")
    if args.show_locks and (args.wanted or args.apply or args.locks_only):
        parser.error("--show-locks takes neither --wanted, --apply nor --locks-only")
    if args.remove_all and (args.wanted or args.locks_only or args.show_locks):
        parser.error("--remove-all takes neither --wanted, --locks-only nor --show-locks")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return run(args, HomeClaw(args.cli, args.home))
    except Failure as err:
        print(f"error: {err}", file=sys.stderr)
        return err.code


if __name__ == "__main__":
    sys.exit(main())
