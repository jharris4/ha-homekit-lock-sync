"""The Mac script's planning step and its use of homeclaw-cli, without calling HomeClaw.

The wanted list comes from the integration's own builder, so these tests also check that
the script reads what the integration writes. HomeClaw is replaced by FakeHomeClaw, a
runner that answers like homeclaw-cli from an in-memory home and records each command.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import sqlite3
import subprocess
from typing import Any

from apple import hkls_apply
from apple.hkls_apply import HomeClaw, make_plan
from custom_components.homekit_lock_sync.rules import Bridged, LockSpec, build_apple_rules

CLI = "homeclaw-cli"


def lock_spec(apple_name: str = "Front Door", adopted: bool = True) -> LockSpec:
    key = apple_name.lower().replace(" ", "_")

    def command(suffix: str, own: str) -> Bridged:
        # An adopted helper's serial number is its own entity id.
        entity_id = f"input_boolean.lock_{key}_{suffix}" if adopted else f"switch.hkls_{key}_{own}"
        return Bridged(f"{apple_name} Lock {suffix.replace('_', ' ')}", entity_id)

    def own(suffix: str) -> Bridged | None:
        if adopted:
            return None
        return Bridged(f"{apple_name} Lock {suffix}", f"switch.hkls_{key}_{suffix}")

    return LockSpec(
        jammed=own("jammed"),
        unknown=own("unknown"),
        apple_name=apple_name,
        status=command("status", "status"),
        status_adopted=adopted,
        lock_command=command("action_lock", "lock"),
        lock_command_adopted=adopted,
        unlock_command=command("action_unlock", "unlock"),
        unlock_command_adopted=adopted,
        state_request=Bridged(f"{apple_name} Lock state request", f"switch.hkls_{key}_state_request"),
        battery_request=Bridged(
            f"{apple_name} Lock battery request", f"switch.hkls_{key}_battery_request"
        ),
        command_key=(
            None
            if adopted
            else Bridged(f"{apple_name} Lock command key", f"light.hkls_{key}_command_key")
        ),
    )


def wanted(*specs: LockSpec) -> dict[str, Any]:
    return build_apple_rules(
        Bridged("HKLS state answer", "light.hkls_state_answer"),
        Bridged("HKLS battery answer", "light.hkls_battery_answer"),
        list(specs or [lock_spec()]),
    )


HA_BRIDGE = {"id": "BR-HA", "name": "Home Assistant Bridge", "manufacturer": "Home Assistant"}
OTHER_BRIDGE = {"id": "BR-CASETA", "name": "Caseta Smart Bridge Pro", "manufacturer": "Lutron"}


def accessory(
    id_: str, name: str, category: str, room: str = "Hall", bridge: dict | None = None
) -> dict[str, Any]:
    result = {"id": id_, "name": name, "category": category, "room": room}
    if bridge:
        result["bridge"] = bridge
    return result


ACCESSORIES = [
    accessory("L-FRONT", "Front Door", "lock"),
    accessory("L-GARAGE", "Garage Door", "lock", room="Garage"),
    # A Home Assistant lock shared back to Apple Home: not offered by "Add lock".
    accessory("L-BRIDGED", "Shed Lock", "lock", bridge=HA_BRIDGE),
    # A contact sensor with the same name as the lock.
    accessory("S-FRONT", "Front Door", "sensor"),
    # The existing helpers, adopted or not.
    accessory("SW-STATUS", "Front Door Lock status", "switch", bridge=HA_BRIDGE),
    accessory("SW-LOCK", "Front Door Lock action lock", "switch", bridge=HA_BRIDGE),
    accessory("SW-UNLOCK", "Front Door Lock action unlock", "switch", bridge=HA_BRIDGE),
    # The integration's own switches, named exactly like the helpers.
    accessory("OWN-STATUS", "Front Door Lock status", "switch", bridge=HA_BRIDGE),
    accessory("OWN-LOCK", "Front Door Lock action lock", "switch", bridge=HA_BRIDGE),
    accessory("OWN-UNLOCK", "Front Door Lock action unlock", "switch", bridge=HA_BRIDGE),
    accessory("OWN-JAMMED", "Front Door Lock jammed", "switch", bridge=HA_BRIDGE),
    accessory("OWN-UNKNOWN", "Front Door Lock unknown", "switch", bridge=HA_BRIDGE),
    accessory("SW-STATE", "Front Door Lock state request", "switch", bridge=HA_BRIDGE),
    accessory("SW-BATT", "Front Door Lock battery request", "switch", bridge=HA_BRIDGE),
    accessory("LT-STATE", "HKLS state answer", "lightbulb", bridge=HA_BRIDGE),
    accessory("LT-BATT", "HKLS battery answer", "lightbulb", bridge=HA_BRIDGE),
    accessory("LT-KEY", "Front Door Lock command key", "lightbulb", bridge=HA_BRIDGE),
    # Another bridge's lamp with the same name: never looked at for a serial number.
    accessory("LT-CASETA", "HKLS state answer", "lightbulb", bridge=OTHER_BRIDGE),
]
# HomeKit Bridge sets an accessory's serial number to its entity id.
SERIALS = {
    "SW-STATUS": "input_boolean.lock_front_door_status",
    "SW-LOCK": "input_boolean.lock_front_door_action_lock",
    "SW-UNLOCK": "input_boolean.lock_front_door_action_unlock",
    "OWN-STATUS": "switch.hkls_front_door_status",
    "OWN-LOCK": "switch.hkls_front_door_lock",
    "OWN-UNLOCK": "switch.hkls_front_door_unlock",
    "OWN-JAMMED": "switch.hkls_front_door_jammed",
    "OWN-UNKNOWN": "switch.hkls_front_door_unknown",
    "SW-STATE": "switch.hkls_front_door_state_request",
    "SW-BATT": "switch.hkls_front_door_battery_request",
    "LT-STATE": "light.hkls_state_answer",
    "LT-BATT": "light.hkls_battery_answer",
    "LT-KEY": "light.hkls_front_door_command_key",
    "LT-CASETA": "light.hkls_state_answer",
}


class Serials:
    """serial_of for make_plan, recording which accessories were looked up."""

    def __init__(self, serials: dict[str, str] | None = None) -> None:
        self.serials = SERIALS if serials is None else serials
        self.looked_up: list[str] = []

    def __call__(self, accessory_id: str) -> str | None:
        self.looked_up.append(accessory_id)
        return self.serials.get(accessory_id)
OTHER_SCENE = {"id": "SC-OTHER", "name": "Lock Doors", "action_count": 3}
OTHER_RULE = {
    "id": "AU-OTHER",
    "name": "Front Door Locks",
    "enabled": True,
    "event_summary": "Front Door lock_current_state = locked",
}
# Starts with the letters of the prefix but not "zz HKLS ", so it is not ours.
LOOKALIKE = {"id": "AU-LOOK", "name": "zz HKLSX test", "enabled": True, "event_summary": ""}


# --- Planning -------------------------------------------------------------------------


def test_plan_creates_everything_missing() -> None:
    plan = make_plan(wanted(), ACCESSORIES, [OTHER_SCENE], [OTHER_RULE, LOOKALIKE], Serials())
    assert plan.errors == []
    assert len(plan.create_scenes) == 12
    assert len(plan.create_rules) == 12
    assert plan.delete_rules == [] and plan.delete_scenes == []

    locked = next(s for s in plan.create_scenes if s.name == "zz HKLS locked")
    assert locked.actions == [
        {
            "accessory_id": "LT-STATE",
            "accessory": "HKLS state answer",
            "characteristic": "brightness",
            "value": "100",
        }
    ]
    rule = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door battery 60")
    assert rule.trigger["accessory_id"] == "SW-BATT"
    # The lock, not the contact sensor with the same name.
    assert [c["accessory_id"] for c in rule.conditions] == ["L-FRONT", "L-FRONT"]
    assert [(c["operator"], c["value"]) for c in rule.conditions] == [(">", "50"), ("<=", "60")]
    assert rule.scene == "zz HKLS battery 60"


def test_plan_only_what_is_missing() -> None:
    scenes = [OTHER_SCENE, {"id": "SC-1", "name": "zz HKLS locked"}]
    automations = [OTHER_RULE, {"id": "AU-1", "name": "zz HKLS Front Door locked"}]
    plan = make_plan(wanted(), ACCESSORIES, scenes, automations, Serials())
    assert plan.errors == []
    assert plan.existing_scenes == {"zz HKLS locked": "SC-1"}
    assert plan.existing_rules == {"zz HKLS Front Door locked": "AU-1"}
    assert len(plan.create_scenes) == 11
    assert len(plan.create_rules) == 11


def test_plan_lists_only_owned_unwanted_for_deletion() -> None:
    scenes = [OTHER_SCENE, {"id": "SC-OLD", "name": "zz HKLS Old Door lock"}]
    automations = [
        OTHER_RULE,
        LOOKALIKE,
        {"id": "AU-OLD", "name": "zz HKLS Old Door locked"},
    ]
    plan = make_plan(wanted(), ACCESSORIES, scenes, automations, Serials())
    assert plan.errors == []
    assert plan.delete_scenes == [{"name": "zz HKLS Old Door lock", "id": "SC-OLD"}]
    assert plan.delete_rules == [{"name": "zz HKLS Old Door locked", "id": "AU-OLD"}]


def test_plan_own_switches_need_status_and_command_rules() -> None:
    plan = make_plan(wanted(lock_spec(adopted=False)), ACCESSORIES, [], [], Serials())
    assert plan.errors == []
    # 14 shared scenes (with jammed and unknown) and 6 of the lock's own.
    assert len(plan.create_scenes) == 14 + 6
    # 4 state rules, 10 battery rules, 4 report rules, 2 command rules.
    assert len(plan.create_rules) == 4 + 10 + 4 + 2
    jammed = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door reports jammed")
    assert jammed.trigger == {
        "accessory_id": "L-FRONT",
        "accessory": "Front Door",
        "characteristic": "lock_current_state",
        "value": "jammed",
    }
    assert jammed.scene == "zz HKLS Front Door status jammed"
    scene = next(s for s in plan.create_scenes if s.name == "zz HKLS Front Door status jammed")
    assert [(a["accessory_id"], a["value"]) for a in scene.actions] == [
        ("OWN-STATUS", "false"),
        ("OWN-JAMMED", "true"),
        ("OWN-UNKNOWN", "false"),
    ]


def test_plan_missing_and_ambiguous_accessories() -> None:
    """Without serial numbers, every accessory goes by name and category."""
    accessories = [a for a in ACCESSORIES if a["id"] != "SW-BATT"]
    accessories.append(accessory("L-FRONT-2", "Front Door", "lock", room="Garage"))
    plan = make_plan(wanted(), accessories, [], [])
    assert 'no switch accessory named "Front Door Lock battery request"' in plan.errors
    assert '2 lock accessories named "Front Door" (rooms: Garage, Hall)' in plan.errors
    assert '2 lightbulb accessories named "HKLS state answer" (rooms: Hall, Hall)' in plan.errors
    # Each problem is listed once, not once per rule.
    assert len(plan.errors) == 3


def test_plan_finds_bridged_accessories_by_serial_number() -> None:
    """A helper and an own switch share a name; the serial number tells them apart."""
    serials = Serials()
    plan = make_plan(wanted(lock_spec(adopted=False)), ACCESSORIES, [], [], serials)
    assert plan.errors == []
    status_on = next(s for s in plan.create_scenes if s.name == "zz HKLS Front Door status on")
    assert [a["accessory_id"] for a in status_on.actions] == [
        "OWN-STATUS",
        "OWN-JAMMED",
        "OWN-UNKNOWN",
    ]
    lock_command = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door lock command")
    assert lock_command.trigger["accessory_id"] == "OWN-LOCK"
    locked = next(s for s in plan.create_scenes if s.name == "zz HKLS locked")
    assert [a["accessory_id"] for a in locked.actions] == ["LT-STATE"]
    # The lock itself is not bridged: found by name and category.
    reports = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door reports locked")
    assert reports.trigger["accessory_id"] == "L-FRONT"
    # Only accessories of Home Assistant bridges with the expected name were read, each once.
    assert "LT-CASETA" not in serials.looked_up
    assert len(serials.looked_up) == len(set(serials.looked_up))
    assert set(serials.looked_up) <= {a["id"] for a in ACCESSORIES if a.get("bridge") == HA_BRIDGE}

    adopted = make_plan(wanted(lock_spec(adopted=True)), ACCESSORIES, [], [], Serials())
    assert adopted.errors == []


def test_plan_serial_number_survives_a_rename_in_apple_home() -> None:
    accessories = [dict(a) for a in ACCESSORIES]
    for a in accessories:
        if a["id"] == "SW-STATE":
            a["name"] = "Renamed in the Home app"
    plan = make_plan(wanted(), accessories, [], [], Serials())
    assert plan.errors == []
    rule = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door locked")
    assert rule.trigger["accessory_id"] == "SW-STATE"


def test_plan_serial_number_missing_or_twice() -> None:
    serials = dict(SERIALS)
    del serials["SW-BATT"]
    # No accessory has the expected name, and two have the serial number.
    accessories = [dict(a) for a in ACCESSORIES]
    for a in accessories:
        if a["id"] == "SW-STATE":
            a["name"] = "Renamed"
    serials["OWN-STATUS"] = "switch.hkls_front_door_state_request"
    plan = make_plan(wanted(), accessories, [], [], Serials(serials))
    assert plan.errors == [
        '2 switch accessories have serial number "switch.hkls_front_door_state_request"',
        (
            'no switch accessory with serial number "switch.hkls_front_door_battery_request" '
            '("Front Door Lock battery request"); is that entity shared with HomeKit Bridge, '
            "and has the bridge been restarted?"
        ),
    ]


def test_plan_leaves_out_the_bridged_copy_of_the_lock() -> None:
    """A bridge that includes the lock domain shares the integration's own lock entity
    back to Apple Home under the lock's name. The lock is never that copy."""
    copy_ = accessory("L-COPY", "Front Door", "lock", room="Bridge", bridge=HA_BRIDGE)
    errors: list[str] = []
    index = hkls_apply.AccessoryIndex([*ACCESSORIES, copy_], Serials())
    assert index.resolve({"name": "Front Door", "category": "lock"}, errors)["id"] == "L-FRONT"
    assert errors == []
    assert make_plan(wanted(), [*ACCESSORIES, copy_], [], [], Serials()).errors == []

    # With only the copy, there is no lock.
    alone = [a for a in ACCESSORIES if a["id"] != "L-FRONT"] + [copy_]
    assert make_plan(wanted(), alone, [], [], Serials()).errors == [
        'no lock accessory named "Front Door"'
    ]


def test_plan_display_name_is_a_fallback() -> None:
    """Without serial numbers: display_name is tried when no name matches."""
    accessories = [dict(a) for a in ACCESSORIES if a["id"] != "LT-CASETA"]
    for a in accessories:
        if a["id"] == "SW-STATE":
            a["name"], a["display_name"] = "State request", "Front Door Lock state request"
    plan = make_plan(wanted(), accessories, [], [])
    assert plan.errors == []


def test_plan_refuses_two_existing_with_one_name() -> None:
    automations = [
        {"id": "AU-1", "name": "zz HKLS Front Door locked"},
        {"id": "AU-2", "name": "zz HKLS Front Door locked"},
    ]
    plan = make_plan(wanted(), ACCESSORIES, [], automations, Serials())
    assert plan.errors == [
        (
            'two automations in Apple Home are named "zz HKLS Front Door locked" (AU-1, AU-2); '
            "remove one by hand"
        )
    ]


def test_plan_refuses_a_bad_wanted_list() -> None:
    bad = wanted()
    bad["scenes"].append({"name": "Not ours", "actions": []})
    bad["rules"][0]["scene"] = "zz HKLS missing"
    plan = make_plan(bad, ACCESSORIES, [], [], Serials())
    assert 'wanted scene "Not ours" does not start with "zz HKLS "' in plan.errors
    assert (
        'rule "zz HKLS Front Door locked" uses scene "zz HKLS missing", which is not wanted'
        in plan.errors
    )


def test_format_plan() -> None:
    text = hkls_apply.format_plan(make_plan(wanted(), ACCESSORIES, [], [], Serials()))
    assert "Scenes: 12 to create, 0 to change, 0 unchanged, 0 no longer wanted" in text
    assert "Rules: 12 to create, 0 to change, 0 unchanged, 0 no longer wanted" in text
    assert (
        "  + zz HKLS Front Door unlocked: when Front Door Lock state request power = true"
        " and Front Door lock_current_state != locked -> zz HKLS unlocked"
    ) in text


# --- homeclaw-cli arguments ------------------------------------------------------------


def test_rule_args_lock_states_as_homeclaw_parses_them() -> None:
    """homeclaw-cli takes "locked" and "unlocked" by name, jammed and unknown as numbers."""
    plan = make_plan(wanted(lock_spec(adopted=False)), ACCESSORIES, [], [], Serials())
    values = {}
    for rule in plan.create_rules:
        if " reports " in rule.name:
            args = HomeClaw.rule_args(rule, "SC-1")
            values[rule.name.rsplit(" ", 1)[1]] = args[args.index("--trigger-value") + 1]
    assert values == {"locked": "locked", "unlocked": "unlocked", "jammed": "2", "unknown": "3"}
    # The plan itself, and what it prints, keeps the words.
    jammed = next(r for r in plan.create_rules if r.name.endswith("reports jammed"))
    assert jammed.trigger["value"] == "jammed"
    # Conditions on the lock state: by name where HomeClaw can parse it, else a number.
    values = {}
    for state in ("locked", "unlocked", "jammed", "unknown"):
        rule = next(r for r in plan.create_rules if r.name == f"zz HKLS Front Door {state}")
        values[state] = json.loads(HomeClaw.rule_args(rule, "SC-1")[-3])["value"]
    assert values == {"locked": "locked", "unlocked": "unlocked", "jammed": "2", "unknown": "3"}


def test_rule_args_with_scene_and_inline() -> None:
    plan = make_plan(wanted(), ACCESSORIES, [], [], Serials())
    rule = next(r for r in plan.create_rules if r.name == "zz HKLS Front Door battery 100")
    args = HomeClaw.rule_args(rule, "SC-9")
    assert args == [
        "automations",
        "create",
        "--name",
        "zz HKLS Front Door battery 100",
        "--accessory",
        "SW-BATT",
        "--characteristic",
        "power",
        "--trigger-value",
        "true",
        "--condition-json",
        json.dumps(
            {"accessory": "L-FRONT", "property": "battery_level", "operator": ">", "value": "90"}
        ),
        "--scene",
        "SC-9",
    ]
    scene = next(s for s in plan.create_scenes if s.name == "zz HKLS battery 100")
    inline = HomeClaw.rule_args(rule, None, scene.actions)
    assert "--scene" not in inline
    assert inline[-2:] == [
        "--action-json",
        json.dumps({"accessory": "LT-BATT", "property": "brightness", "value": "100"}),
    ]


# --- Running against a fake homeclaw-cli -----------------------------------------------


# How HomeClaw reads values back, which is not always how they were given: a scene's
# power as a number, a condition's lock state as a number, a trigger's lock state as a
# word.
READ_BACK_ACTION = {"power": {"true": "1", "false": "0"}}
READ_BACK_CONDITION = {"lock_current_state": {"unlocked": "0", "locked": "1"}}
READ_BACK_TRIGGER = {"lock_current_state": {"2": "jammed", "3": "unknown"}}


def _read_back(table: dict, characteristic: str, value: str) -> str:
    return table.get(characteristic, {}).get(value, value)


def _options(args: list[str], option: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args) if a == option]


class FakeHomeClaw:
    """Answers homeclaw-cli commands from an in-memory home and records them.

    Scenes and rules keep their content (actions; trigger, conditions and linked scenes),
    read back in HomeClaw's forms. update-scene, automations edit and automations rewire
    change it in place and keep the id.
    """

    def __init__(self, scenes: list[dict], automations: list[dict]) -> None:
        self.accessories = copy.deepcopy(ACCESSORIES)
        self.scenes = copy.deepcopy(scenes)
        self.automations = copy.deepcopy(automations)
        self.commands: list[list[str]] = []
        self.stdin: list[Any] = []
        self.counter = 0
        self.on_create: Any = None
        # Accessories whose serial number HomeClaw has cached, and those read live here.
        self.cached: set[str] = {"SW-STATE", "LT-STATE"}
        self.serials = dict(SERIALS)
        self.read_live: set[str] = set()
        # Accept updates without making them, to test the check afterwards.
        self.ignore_updates = False
        # Ids whose delete is accepted but not made, to test the check afterwards.
        self.ignore_deletes: set[str] = set()
        self.homes = [
            {"id": "HC-HOME", "name": "Test Home", "is_primary": True, "is_selected": True},
            {"id": "HC-OTHER", "name": "Other Home", "is_primary": False, "is_selected": False},
        ]

    def _scene(self, nameorid: str) -> dict | None:
        return next((x for x in self.scenes if nameorid in (x["id"], x["name"])), None)

    def _automation(self, id_: str) -> dict:
        return next(a for a in self.automations if a["id"] == id_)

    @staticmethod
    def _actions(body: dict) -> list[dict]:
        return [
            {
                "accessory_id": a["accessory_id"],
                "characteristic": a["characteristic"],
                "value": _read_back(READ_BACK_ACTION, a["characteristic"], a["value"]),
            }
            for a in body["actions"]
        ]

    @staticmethod
    def _conditions(args: list[str]) -> list[dict]:
        result = []
        for raw in _options(args, "--condition-json"):
            c = json.loads(raw)
            result.append(
                {
                    "accessory_id": c["accessory"],
                    "property": c["property"],
                    "operator": c["operator"],
                    "type": "characteristic",
                    "value": _read_back(READ_BACK_CONDITION, c["property"], c["value"]),
                }
            )
        return result

    def __call__(self, command: list[str], input: str | None = None, **_: Any):
        assert command[0] == CLI and "--json" in command
        args = [a for a in command[1:] if a != "--json"]
        self.commands.append(args)
        dry = "--dry-run" in args
        out: Any
        if args == ["list"]:
            out = self.accessories
        elif args == ["config"]:
            assert "--home" not in command
            out = {"available_homes": self.homes, "config": {}}
        elif args == ["list", "--category", "lock"]:
            out = [a for a in self.accessories if a["category"] == "lock"]
        elif args[0] == "get":
            # Like HomeClaw: the cache holds "--" until the accessory has been read live.
            live = args[2:] == []
            assert live or args[2:] == ["--no-refresh"]
            if live:
                self.read_live.add(args[1])
            serial = self.serials.get(args[1])
            characteristics = [{"name": "name", "value": "x"}]
            if serial is not None:
                cached = args[1] in self.read_live or args[1] in self.cached
                characteristics.append(
                    {"name": "serial_number", "value": serial if cached else "--"}
                )
            out = {"id": args[1], "services": [{"characteristics": characteristics}]}
        elif args == ["scenes"]:
            out = self.scenes
        elif args[:2] == ["automations", "list"]:
            out = self.automations
        elif args[0] == "get-scene":
            out = self._scene(args[1])
        elif args[:2] == ["automations", "get"]:
            out = self._automation(args[2])
        elif args[0] == "import-scene":
            body = json.loads(input or "{}")
            self.stdin.append(body)
            out = {"name": body["name"], "dry_run": dry}
            if not dry:
                self.counter += 1
                out["id"] = f"SC-NEW-{self.counter}"
                actions = self._actions(body)
                self.scenes.append(
                    {
                        "id": out["id"],
                        "name": body["name"],
                        "action_count": len(actions),
                        "actions": actions,
                    }
                )
        elif args[0] == "update-scene":
            body = json.loads(input or "{}")
            self.stdin.append(body)
            scene = self._scene(body["id"])
            assert scene is not None and "name" not in body
            out = {"id": scene["id"], "name": scene["name"], "dry_run": dry}
            if not dry and not self.ignore_updates:
                scene["actions"] = self._actions(body)
                scene["action_count"] = len(scene["actions"])
        elif args[:2] == ["automations", "create"]:
            name = args[args.index("--name") + 1]
            out = {"name": name, "dry_run": dry}
            if not dry:
                self.counter += 1
                out["id"] = f"AU-NEW-{self.counter}"
                characteristic = args[args.index("--characteristic") + 1]
                value = args[args.index("--trigger-value") + 1]
                scene = self._scene(args[args.index("--scene") + 1])
                assert scene is not None
                self.automations.append(
                    {
                        "id": out["id"],
                        "name": name,
                        "enabled": True,
                        "event_summary": f"{characteristic} = {value}",
                        "events": [
                            {
                                "accessory_id": args[args.index("--accessory") + 1],
                                "characteristic": characteristic,
                                "trigger_value": _read_back(
                                    READ_BACK_TRIGGER, characteristic, value
                                ),
                                "type": "characteristic",
                            }
                        ],
                        "conditions": self._conditions(args),
                        "action_sets": [{"id": scene["id"], "name": scene["name"]}],
                    }
                )
                if self.on_create:
                    self.on_create(self)
        elif args[:2] == ["automations", "edit"]:
            automation = self._automation(args[2])
            out = {"id": automation["id"], "name": automation["name"], "dry_run": dry}
            if not dry and not self.ignore_updates:
                automation["conditions"] = self._conditions(args)
        elif args[:2] == ["automations", "rewire"]:
            automation = self._automation(args[2])
            add = [self._scene(x) for x in _options(args, "--add-scene")]
            if None in add:
                # Like HomeClaw: an unknown scene fails before anything changes.
                return subprocess.CompletedProcess(command, 1, "", "Scene not found")
            remove = set(_options(args, "--remove-scene"))
            kept = [x for x in automation["action_sets"] if x["id"] not in remove]
            after = kept + [{"id": x["id"], "name": x["name"]} for x in add]
            if not after:
                return subprocess.CompletedProcess(command, 1, "", "no attached scenes")
            out = {"id": automation["id"], "dry_run": dry}
            if not dry and not self.ignore_updates:
                automation["action_sets"] = after
        elif args[:2] == ["automations", "delete"]:
            if args[2] not in self.ignore_deletes:
                self.automations = [a for a in self.automations if a["id"] != args[2]]
            out = {"deleted": args[2]}
        elif args[0] == "delete-scene":
            if args[1] not in self.ignore_deletes:
                self.scenes = [s for s in self.scenes if s["id"] != args[1]]
            out = {"deleted": args[1]}
        else:
            raise AssertionError(f"unexpected command {args}")
        return subprocess.CompletedProcess(command, 0, json.dumps(out), "")

    def writes(self) -> list[list[str]]:
        """Commands that would change the home."""
        return [
            c
            for c in self.commands
            if c
            not in (["list"], ["list", "--category", "lock"], ["scenes"], ["automations", "list"], ["config"])
            and c[0] not in ("get", "get-scene")
            and c[:2] != ["automations", "get"]
            and "--dry-run" not in c
        ]


def _args(
    tmp_path, apply: bool = False, delete: bool = False, specs=(), wanted_list=None
) -> argparse.Namespace:
    path = tmp_path / "wanted.json"
    # As saved from the action's REST response.
    response = wanted_list if wanted_list is not None else wanted(*specs)
    path.write_text(json.dumps({"changed_states": [], "service_response": response}))
    return argparse.Namespace(
        wanted=str(path),
        ha_url=None,
        token_file=None,
        apply=apply,
        delete=delete,
        locks_only=False,
        show_locks=False,
        remove_all=False,
        homekit_store=NO_STORE,
    )


def test_dry_run_changes_nothing(tmp_path) -> None:
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert fake.writes() == []
    # Every create was checked with HomeClaw's dry run; rules whose scene does not exist
    # yet were checked with the scene's actions inline.
    creates = [c for c in fake.commands if c[0] == "import-scene" or c[:2] == ["automations", "create"]]
    assert len(creates) == 24
    assert all("--dry-run" in c for c in creates)
    assert all("--action-json" in c for c in creates if c[0] == "automations")
    assert "Dry run: nothing changed. Run again with --apply to make the changes." in lines


def test_apply_creates_scenes_then_rules_and_checks(tmp_path) -> None:
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE, LOOKALIKE])
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    writes = fake.writes()
    assert [c[0] for c in writes[:12]] == ["import-scene"] * 12
    assert all(c[:2] == ["automations", "create"] for c in writes[12:])
    assert len(writes) == 24
    # Rules are linked to the new scenes by id.
    scene_ids = {s["name"]: s["id"] for s in fake.scenes}
    for command in writes[12:]:
        name = command[command.index("--name") + 1]
        rule = next(r for r in wanted()["rules"] if r["name"] == name)
        assert command[command.index("--scene") + 1] == scene_ids[rule["scene"]]
    assert lines[-1].startswith("Checked: every wanted scene and rule exists once")

    # A second run finds nothing to do.
    lines.clear()
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "Nothing to change." in lines
    assert len(fake.writes()) == 24


def test_serial_number_from_cache_then_live() -> None:
    fake = FakeHomeClaw([], [])
    hc = HomeClaw(CLI, runner=fake)
    # Cached: one `get --no-refresh`, no live read.
    assert hc.serial_number("SW-STATE") == "switch.hkls_front_door_state_request"
    assert fake.commands == [["get", "SW-STATE", "--no-refresh"]]
    # Not cached ("--"): read live once, then cached.
    assert hc.serial_number("SW-BATT") == "switch.hkls_front_door_battery_request"
    assert fake.commands[1:] == [["get", "SW-BATT", "--no-refresh"], ["get", "SW-BATT"]]
    assert hc.serial_number("SW-BATT") == "switch.hkls_front_door_battery_request"
    assert fake.commands[3:] == [["get", "SW-BATT", "--no-refresh"]]
    # No serial number at all.
    assert hc.serial_number("L-FRONT") is None


def test_apply_reports_a_change_to_something_not_ours(tmp_path) -> None:
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])

    def disable_other(home: FakeHomeClaw) -> None:
        for a in home.automations:
            if a["id"] == "AU-OTHER":
                a["enabled"] = False

    fake.on_create = disable_other
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 1
    assert any("automations without the prefix changed" in line for line in lines)


def test_problems_stop_before_any_homeclaw_create(tmp_path) -> None:
    fake = FakeHomeClaw([], [])
    fake.accessories = [a for a in fake.accessories if a["id"] != "L-FRONT"]
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 2
    # Only reads: the listings and serial numbers.
    assert fake.commands[:3] == [["scenes"], ["automations", "list"], ["list"]]
    assert all(c[0] == "get" for c in fake.commands[3:])
    assert any('no lock accessory named "Front Door"' in line for line in lines)


def test_delete_only_with_delete(tmp_path) -> None:
    old = {"id": "AU-OLD", "name": "zz HKLS Old Door locked", "enabled": True}
    old_scene = {"id": "SC-OLD", "name": "zz HKLS Old Door lock"}
    fake = FakeHomeClaw([OTHER_SCENE, old_scene], [OTHER_RULE, old])
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "AU-OLD" in {a["id"] for a in fake.automations}
    # After the check, what was left is named, with the way to remove it.
    assert lines[-2].startswith("Checked: every wanted scene and rule exists once")
    assert lines[-1] == (
        "Left in place: 1 scene and 1 rule no longer wanted. "
        "Run again with --apply --delete to remove them."
    )

    # With nothing else to change, the hint stays as it was.
    lines.clear()
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert lines[-1] == "Nothing to change. Add --delete to remove what is no longer wanted."

    lines.clear()
    args = _args(tmp_path, apply=True, delete=True)
    assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "AU-OLD" not in {a["id"] for a in fake.automations}
    assert "SC-OLD" not in {s["id"] for s in fake.scenes}
    assert ["automations", "delete", "AU-OLD"] in fake.commands
    assert ["delete-scene", "SC-OLD"] in fake.commands
    assert "AU-OTHER" in {a["id"] for a in fake.automations}
    assert not any(line.startswith("Left in place") for line in lines)
    assert lines[-1] == (
        "Checked: every wanted scene and rule exists once with the wanted content; "
        "the 2 deleted are gone; nothing without the prefix changed."
    )


def test_check_after_finds_a_delete_not_made(tmp_path) -> None:
    old = {"id": "AU-OLD", "name": "zz HKLS Old Door locked", "enabled": True}
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE, old])
    fake.ignore_deletes = {"AU-OLD"}
    lines: list[str] = []
    args = _args(tmp_path, apply=True, delete=True)
    assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lines.append) == 1
    assert '  ! rule "zz HKLS Old Door locked" (AU-OLD) was deleted but is still there' in lines
    assert not any(line.startswith("Checked:") for line in lines)


def test_dry_run_names_delete_only_when_something_is_unwanted(tmp_path) -> None:
    old = {"id": "AU-OLD", "name": "zz HKLS Old Door locked", "enabled": True}
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE, old])
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert lines[-1] == (
        "Dry run: nothing changed. Run again with --apply to make the changes, and with "
        "--apply --delete to also remove what is no longer wanted."
    )
    assert fake.writes() == []


def test_left_in_place_counts_in_the_singular_and_plural(tmp_path) -> None:
    old_rule = {"id": "AU-OLD", "name": "zz HKLS Old Door locked", "enabled": True}
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE, old_rule])
    lines: list[str] = []
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert lines[-1] == (
        "Left in place: 1 rule no longer wanted. Run again with --apply --delete to remove it."
    )

    old_scenes = [
        {"id": "SC-OLD-1", "name": "zz HKLS Old Door lock"},
        {"id": "SC-OLD-2", "name": "zz HKLS Old Door unlock"},
    ]
    fake = FakeHomeClaw([OTHER_SCENE, *old_scenes], [OTHER_RULE])
    lines.clear()
    assert hkls_apply.run(_args(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert lines[-1] == (
        "Left in place: 2 scenes no longer wanted. Run again with --apply --delete to remove them."
    )
    assert {"SC-OLD-1", "SC-OLD-2"} <= {s["id"] for s in fake.scenes}


def test_home_option_is_passed(tmp_path) -> None:
    seen: list[list[str]] = []
    fake = FakeHomeClaw([], [])

    def runner(command: list[str], **kwargs: Any):
        seen.append(command)
        return fake([c for c in command if c not in ("--home", "Test Home")], **kwargs)

    hkls_apply.run(_args(tmp_path), HomeClaw(CLI, home="Test Home", runner=runner), lambda _: None)
    assert seen and all(c[-2:] == ["--home", "Test Home"] for c in seen)


def test_delete_needs_apply() -> None:
    import pytest

    with pytest.raises(SystemExit):
        hkls_apply.parse_args(["--wanted", "x.json", "--delete"])


# --- --remove-all --------------------------------------------------------------------------

OURS_SCENES = [
    {"id": "SC-A", "name": "zz HKLS locked", "action_count": 1},
    {"id": "SC-B", "name": "zz HKLS Old Door lock", "action_count": 1},
]
OURS_RULES = [{"id": "AU-A", "name": "zz HKLS Old Door locked", "enabled": True}]


def _uninstall_home() -> FakeHomeClaw:
    return FakeHomeClaw([OTHER_SCENE, *OURS_SCENES], [OTHER_RULE, LOOKALIKE, *OURS_RULES])


def _no_home_assistant(monkeypatch) -> None:
    """Home Assistant's URL set in the environment, no token, and no network."""

    def no_network(*_: Any, **__: Any):
        raise AssertionError("Home Assistant may not be contacted")

    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", no_network)
    monkeypatch.setenv("HKLS_HA_URL", "http://ha.test:8123/")
    monkeypatch.delenv("HKLS_HA_TOKEN", raising=False)


def test_remove_all_prefix_is_the_integrations() -> None:
    from custom_components.homekit_lock_sync.const import APPLE_PREFIX

    assert hkls_apply.APPLE_PREFIX == APPLE_PREFIX


def test_remove_all_dry_run_lists_everything_ours(monkeypatch, capsys) -> None:
    _no_home_assistant(monkeypatch)
    fake = _uninstall_home()
    code, out, _ = _main(monkeypatch, capsys, ["--remove-all"], fake)
    assert code == 0
    lines = out.splitlines()
    assert "Scenes: 0 to create, 0 to change, 0 unchanged, 2 no longer wanted" in lines
    assert "Rules: 0 to create, 0 to change, 0 unchanged, 1 no longer wanted" in lines
    assert "  - zz HKLS locked (SC-A)" in lines
    assert "  - zz HKLS Old Door locked (AU-A)" in lines
    assert not any("LOOK" in line or "OTHER" in line for line in lines)
    assert lines[-1] == (
        "Dry run: nothing changed. Run again with --remove-all --apply --delete to delete them."
    )
    assert fake.writes() == []
    # No locks are read to be sent.
    assert ["list", "--category", "lock"] not in fake.commands


def test_remove_all_deletes_only_with_delete(monkeypatch, capsys) -> None:
    _no_home_assistant(monkeypatch)
    fake = _uninstall_home()
    code, out, _ = _main(monkeypatch, capsys, ["--remove-all", "--apply"], fake)
    assert code == 0
    assert out.splitlines()[-1] == (
        "Nothing to change. Add --delete to remove what is no longer wanted."
    )
    assert fake.writes() == []

    code, out, _ = _main(monkeypatch, capsys, ["--remove-all", "--apply", "--delete"], fake)
    assert code == 0
    # Rules first, then scenes, each by name; only ours.
    assert fake.writes() == [
        ["automations", "delete", "AU-A"],
        ["delete-scene", "SC-B"],
        ["delete-scene", "SC-A"],
    ]
    assert [s["id"] for s in fake.scenes] == ["SC-OTHER"]
    assert [a["id"] for a in fake.automations] == ["AU-OTHER", "AU-LOOK"]
    assert out.splitlines()[-1] == (
        'Checked: no scene or rule starting with "zz HKLS " is left; '
        "nothing without the prefix changed."
    )

    code, out, _ = _main(monkeypatch, capsys, ["--remove-all"], fake)
    assert code == 0
    assert out.splitlines()[-1] == 'Nothing to delete: no scene or rule starts with "zz HKLS ".'


def test_remove_all_check_finds_what_is_left(monkeypatch, capsys) -> None:
    _no_home_assistant(monkeypatch)
    fake = _uninstall_home()
    fake.ignore_deletes = {"SC-B"}
    code, out, _ = _main(monkeypatch, capsys, ["--remove-all", "--apply", "--delete"], fake)
    assert code == 1
    assert '  ! scene "zz HKLS Old Door lock" (SC-B) was deleted but is still there' in out
    assert "Checked:" not in out

    # One that turns up during the run, not in the plan.
    fake = _uninstall_home()

    def runner(command: list[str], **kwargs: Any):
        result = fake(command, **kwargs)
        if command[1:3] == ["automations", "delete"]:
            fake.scenes.append({"id": "SC-LATE", "name": "zz HKLS late", "action_count": 1})
        return result

    monkeypatch.setattr(hkls_apply, "HomeClaw", lambda cli, home: HomeClaw(CLI, home, runner=runner))
    code = hkls_apply.main(["--remove-all", "--apply", "--delete", "--homekit-store", NO_STORE])
    out = capsys.readouterr().out
    assert code == 1
    assert '  ! scene "zz HKLS late" (SC-LATE) starts with "zz HKLS " and is still there' in out


def test_remove_all_takes_no_other_source() -> None:
    import pytest

    for argv in (
        ["--remove-all", "--wanted", "x.json"],
        ["--remove-all", "--locks-only"],
        ["--remove-all", "--show-locks"],
        ["--remove-all", "--delete"],
    ):
        with pytest.raises(SystemExit):
            hkls_apply.parse_args(argv)
    assert hkls_apply.parse_args(["--remove-all", "--apply", "--delete"]).remove_all


# --- Sending the locks to Home Assistant -------------------------------------------------


class FakeHomeAssistant:
    """Stands in for urllib.request.urlopen: answers the two actions the script calls."""

    def __init__(
        self,
        set_locks_status: int = 200,
        rules_status: int = 200,
        rules_answer: bytes | None = None,
    ) -> None:
        self.requests: list[tuple[str, dict[str, str], Any]] = []
        self.set_locks_status = set_locks_status
        self.rules_status = rules_status
        self.rules_answer = rules_answer

    def __call__(self, request, timeout: float):
        import io
        import urllib.error

        body = json.loads(request.data)
        self.requests.append((request.full_url, dict(request.header_items()), body))
        if request.full_url.endswith("/set_apple_locks"):
            if self.set_locks_status != 200:
                raise urllib.error.HTTPError(
                    request.full_url, self.set_locks_status, "Bad Request", {},
                    io.BytesIO(b"Service homekit_lock_sync.set_apple_locks not found."),
                )
            return io.BytesIO(b"[]")
        assert request.full_url.endswith("/apple_rules?return_response")
        if self.rules_status != 200:
            raise urllib.error.HTTPError(
                request.full_url, self.rules_status, "Error", {},
                io.BytesIO(f"{self.rules_status}: Bad Request".encode()),
            )
        if self.rules_answer is not None:
            return io.BytesIO(self.rules_answer)
        return io.BytesIO(json.dumps({"service_response": wanted()}).encode())


# A store path that does not exist, so no test reads this Mac's own HomeKit store.
NO_STORE = "/nonexistent/hkls-test/core.sqlite"


def _ha_args(**kwargs: Any) -> argparse.Namespace:
    defaults = {
        "wanted": None, "ha_url": "http://ha.test:8123/", "token_file": None,
        "apply": False, "delete": False, "locks_only": False, "show_locks": False,
        "remove_all": False, "homekit_store": NO_STORE,
    }
    return argparse.Namespace(**{**defaults, **kwargs})


def test_locks_are_sent_before_planning(monkeypatch) -> None:
    ha = FakeHomeAssistant()
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    fake = FakeHomeClaw([], [])
    lines: list[str] = []
    assert hkls_apply.run(_ha_args(), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert fake.commands[0] == ["list", "--category", "lock"]
    (url, headers, body), (rules_url, _, _) = ha.requests
    assert url == "http://ha.test:8123/api/services/homekit_lock_sync/set_apple_locks"
    assert headers["Authorization"] == "Bearer secret"
    # The lock shared by a Home Assistant bridge is left out.
    assert body == {
        "locks": [
            {"id": "L-FRONT", "name": "Front Door", "room": "Hall"},
            {"id": "L-GARAGE", "name": "Garage Door", "room": "Garage"},
        ]
    }
    assert rules_url.endswith("/apple_rules?return_response")
    # No store here, so a warning, and the locks go without model and device id.
    assert lines[0].startswith("Warning: Apple's HomeKit store could not be read (cannot copy")
    assert lines[1] == (
        'Sent 2 locks in Apple Home to Home Assistant for "Add lock": Front Door, Garage Door '
        "(0 with a device id)."
    )
    assert fake.writes() == []


def test_locks_only_sends_and_stops(monkeypatch) -> None:
    ha = FakeHomeAssistant()
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    fake = FakeHomeClaw([], [])
    lines: list[str] = []
    assert hkls_apply.run(_ha_args(locks_only=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert fake.commands == [["list", "--category", "lock"]]
    assert len(ha.requests) == 1


def test_older_home_assistant_without_the_action(monkeypatch) -> None:
    """A warning, and the run goes on; with --locks-only it fails."""
    ha = FakeHomeAssistant(set_locks_status=400)
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    lines: list[str] = []
    fake = FakeHomeClaw([], [])
    assert hkls_apply.run(_ha_args(), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert lines[1].startswith("Home Assistant did not take the list of locks (400: Service")
    assert "Dry run: nothing changed. Run again with --apply to make the changes." in lines
    lines.clear()
    assert hkls_apply.run(_ha_args(locks_only=True), HomeClaw(CLI, runner=fake), lines.append) == 1


def test_locks_only_takes_no_wanted_or_apply() -> None:
    import pytest

    for argv in (["--locks-only", "--wanted", "x.json"], ["--locks-only", "--apply"]):
        with pytest.raises(SystemExit):
            hkls_apply.parse_args(argv)
    assert hkls_apply.parse_args(["--locks-only", "--ha-url", "http://ha.test"]).locks_only


# --- Bringing existing scenes and rules up to date -------------------------------------


def old_wanted() -> dict[str, Any]:
    """The list for one lock with its own switches as the integration built it before
    jammed and unknown were carried: twelve shared scenes, status scenes that write the
    status only, the unlocked rule on "!= locked", and the jammed and unknown reports
    linked to "status off"."""
    result = wanted(lock_spec(adopted=False))
    p = "zz HKLS Front Door"
    gone = {"zz HKLS jammed", "zz HKLS unknown", f"{p} status jammed", f"{p} status unknown"}
    result["scenes"] = [s for s in result["scenes"] if s["name"] not in gone]
    for scene in result["scenes"]:
        if scene["name"] in (f"{p} status on", f"{p} status off"):
            scene["actions"] = scene["actions"][:1]
    result["rules"] = [r for r in result["rules"] if r["name"] not in (f"{p} jammed", f"{p} unknown")]
    for rule in result["rules"]:
        if rule["name"] == f"{p} unlocked":
            rule["conditions"][0].update(operator="!=", value="locked")
        if rule["name"] in (f"{p} reports jammed", f"{p} reports unknown"):
            rule["scene"] = f"{p} status off"
    return result


def _old_home(tmp_path) -> FakeHomeClaw:
    """A home where the old list was applied, beside a scene and a rule not ours."""
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    args = _args(tmp_path, apply=True, wanted_list=old_wanted())
    assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lambda _: None) == 0
    assert len(fake.scenes) == 1 + 12 + 4 and len(fake.automations) == 1 + 18
    fake.commands.clear()
    return fake


def _new(tmp_path, apply: bool = False) -> argparse.Namespace:
    return _args(tmp_path, apply=apply, specs=[lock_spec(adopted=False)])


def test_values_in_either_form() -> None:
    """Both sides are compared in HomeKit's numbers."""
    number = hkls_apply.homekit_number
    assert number("power", "true") == number("power", "1") == "1"
    assert number("power", "false") == number("power", "0") == "0"
    assert number("power", True) == "1"
    for word, value in (("unlocked", "0"), ("locked", "1"), ("jammed", "2"), ("unknown", "3")):
        assert number("lock_current_state", word) == number("lock_current_state", value) == value
    assert number("lock_target_state", "secured") == number("lock_target_state", "1") == "1"
    assert number("brightness", "100.0") == number("brightness", 100) == "100"
    assert number("battery_level", "50") == "50"


def test_content_read_back_in_homeclaw_forms_is_unchanged(tmp_path) -> None:
    """After applying, a second run reads every scene and rule, finds the content the
    same (although HomeClaw gives the values in other forms) and changes nothing."""
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lambda _: None) == 0
    status_on = fake._scene("zz HKLS Front Door status on")
    assert [a["value"] for a in status_on["actions"]] == ["1", "0", "0"]
    fake.commands.clear()
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "Scenes: 0 to create, 0 to change, 20 unchanged, 0 no longer wanted" in lines[0]
    assert "Nothing to change." in lines
    assert fake.writes() == []
    # Every wanted scene and rule was read, and nothing that is not ours.
    read = {c[1] for c in fake.commands if c[0] == "get-scene"} | {
        c[2] for c in fake.commands if c[:2] == ["automations", "get"]
    }
    assert len(read) == 20 + 20
    assert "SC-OTHER" not in read and "AU-OTHER" not in read


def test_dry_run_of_updates(tmp_path) -> None:
    """The plan lists each change with its old and new content, and every change is
    checked with HomeClaw's dry run, except a rewire to a scene this run creates, which
    cannot be checked until the scene exists."""
    fake = _old_home(tmp_path)
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path), HomeClaw(CLI, runner=fake), lines.append) == 0
    text = "\n".join(lines)
    assert "Scenes: 4 to create, 2 to change, 14 unchanged, 0 no longer wanted" in text
    assert "Rules: 2 to create, 3 to change, 15 unchanged, 0 no longer wanted" in text
    assert (
        "  ~ zz HKLS Front Door status on: was Front Door Lock status power = 1; now "
        "Front Door Lock status power = 1; Front Door Lock jammed power = 0; "
        "Front Door Lock unknown power = 0"
    ) in text
    assert (
        "  ~ zz HKLS Front Door unlocked: conditions were Front Door lock_current_state != 1; "
        "now Front Door lock_current_state == 0"
    ) in text
    assert (
        "  ~ zz HKLS Front Door reports jammed: scene was zz HKLS Front Door status off; "
        "now zz HKLS Front Door status jammed"
    ) in text
    assert fake.writes() == []
    dry = [c for c in fake.commands if "--dry-run" in c]
    assert sum(c[0] == "update-scene" for c in dry) == 2
    assert sum(c[:2] == ["automations", "edit"] for c in dry) == 1
    assert sum(c[:2] == ["automations", "rewire"] for c in dry) == 0
    assert (
        "HomeClaw accepted all 6 creates and 3 changes in its dry run. "
        "2 scene links to scenes this run creates are checked only when they are made."
    ) in lines


def test_dry_run_checks_a_rewire_to_an_existing_scene(tmp_path) -> None:
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lambda _: None) == 0
    rule = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door reports jammed")
    wrong = fake._scene("zz HKLS Front Door status off")
    right = fake._scene("zz HKLS Front Door status jammed")
    rule["action_sets"] = [{"id": wrong["id"], "name": wrong["name"]}]
    fake.commands.clear()
    assert hkls_apply.run(_new(tmp_path), HomeClaw(CLI, runner=fake), lambda _: None) == 0
    assert [
        "automations", "rewire", rule["id"], "--add-scene", right["id"],
        "--remove-scene", wrong["id"], "--dry-run",
    ] in fake.commands


def test_apply_updates_in_order_and_keeps_ids(tmp_path) -> None:
    """Missing scenes are created, then scenes updated, conditions edited and rules
    rewired, all by id, and only then the missing rules created. Ids stay the same,
    whether a rule is enabled is left alone, and nothing that is not ours is touched."""
    fake = _old_home(tmp_path)
    ids_before = {x["name"]: x["id"] for x in fake.scenes + fake.automations}
    disabled = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door battery 50")
    disabled["enabled"] = False
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    writes = fake.writes()
    assert [c[0] if c[0] != "automations" else " ".join(c[:2]) for c in writes] == [
        *["import-scene"] * 4,
        *["update-scene"] * 2,
        "automations edit",
        *["automations rewire"] * 2,
        *["automations create"] * 2,
    ]
    ours = {x["id"] for x in fake.scenes + fake.automations if x["name"].startswith("zz HKLS ")}
    assert all(c[2] in ours for c in writes if c[:2] in (["automations", "edit"], ["automations", "rewire"]))
    assert {b["id"] for b in fake.stdin if "id" in b} <= ours
    for name, id_ in ids_before.items():
        assert next(x["id"] for x in fake.scenes + fake.automations if x["name"] == name) == id_
    assert disabled["enabled"] is False
    assert lines[-1].startswith("Checked: every wanted scene and rule exists once")

    # The rules now say what is wanted.
    unlocked = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door unlocked")
    assert [(c["operator"], c["value"]) for c in unlocked["conditions"]] == [("==", "0")]
    reports = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door reports unknown")
    assert [x["name"] for x in reports["action_sets"]] == ["zz HKLS Front Door status unknown"]
    assert [a["value"] for a in fake._scene("zz HKLS Front Door status off")["actions"]] == ["0"] * 3

    lines.clear()
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "Nothing to change." in lines


def test_update_from_0_1_0_adds_the_key_conditions_in_place(tmp_path) -> None:
    """In a home with the rules of 0.1.0 the two command rules have no condition. The
    new list gives each its two key conditions in place, by id, and changes nothing
    else."""
    before = wanted(lock_spec(adopted=False))
    p = "zz HKLS Front Door"
    for rule in before["rules"]:
        if rule["name"] in (f"{p} lock command", f"{p} unlock command"):
            rule["conditions"] = []
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    args = _args(tmp_path, apply=True, wanted_list=before)
    assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lambda _: None) == 0
    ids_before = {x["name"]: x["id"] for x in fake.scenes + fake.automations}
    fake.commands.clear()

    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path), HomeClaw(CLI, runner=fake), lines.append) == 0
    text = "\n".join(lines)
    assert "Scenes: 0 to create, 0 to change, 20 unchanged, 0 no longer wanted" in text
    assert "Rules: 0 to create, 2 to change, 18 unchanged, 0 no longer wanted" in text
    assert (
        f"  ~ {p} unlock command: conditions were none; now "
        "Front Door Lock command key power == 1 and "
        "Front Door Lock command key brightness == 73"
    ) in text
    assert fake.writes() == []

    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    writes = fake.writes()
    assert [c[:2] for c in writes] == [["automations", "edit"]] * 2
    rules = {a["name"]: a for a in fake.automations}
    assert {c[2] for c in writes} == {
        rules[f"{p} lock command"]["id"],
        rules[f"{p} unlock command"]["id"],
    }
    for command, value in (("lock", "37"), ("unlock", "73")):
        conditions = rules[f"{p} {command} command"]["conditions"]
        assert [(c["accessory_id"], c["property"], c["operator"]) for c in conditions] == [
            ("LT-KEY", "power", "=="),
            ("LT-KEY", "brightness", "=="),
        ]
        assert hkls_apply.homekit_number("power", conditions[0]["value"]) == "1"
        assert conditions[1]["value"] == value
    assert {x["name"]: x["id"] for x in fake.scenes + fake.automations} == ids_before

    lines.clear()
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert "Nothing to change." in lines


def test_key_not_shared_stops_the_script(tmp_path) -> None:
    """A bridge that does not share the key yet (a UI bridge where it was not picked):
    the script names the missing accessory and changes nothing."""
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    fake.accessories = [a for a in fake.accessories if a["id"] != "LT-KEY"]
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) != 0
    assert any(
        'no lightbulb accessory with serial number "light.hkls_front_door_command_key"' in line
        for line in lines
    )
    assert fake.writes() == []


def test_changed_trigger_is_refused(tmp_path) -> None:
    """HomeClaw cannot change a trigger in place, so nothing is changed and the rule is
    named, with its id, for deleting by hand."""
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lambda _: None) == 0
    rule = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door reports jammed")
    rule["events"][0]["trigger_value"] = "unknown"
    # Something else to change too, which must not be changed either.
    fake._scene("zz HKLS Front Door status off")["actions"].pop()
    fake.commands.clear()
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 2
    assert fake.writes() == []
    assert not any("--dry-run" in c for c in fake.commands)
    assert (
        f'  ! rule "zz HKLS Front Door reports jammed" ({rule["id"]}) has the trigger Front Door '
        "lock_current_state = 3, and Front Door lock_current_state = 2 is wanted; HomeClaw "
        f"cannot change a trigger: delete the rule by hand (automations delete {rule['id']}) "
        "and run this again"
    ) in "\n".join(lines)


def test_check_after_finds_content_not_changed(tmp_path) -> None:
    """The check afterwards reads each wanted scene and rule again and compares it."""
    fake = _old_home(tmp_path)
    fake.ignore_updates = True
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 1
    assert "  ! scene \"zz HKLS Front Door status on\" does not have the wanted actions" in lines
    assert "  ! rule \"zz HKLS Front Door unlocked\" does not have the wanted conditions" in lines
    assert "  ! rule \"zz HKLS Front Door reports jammed\" is not linked to the wanted scene" in lines


def _hide_trigger(rule: dict) -> None:
    """As HomeClaw on the Mac reads back a rule whose trigger it cannot see, although the
    home's hub still runs it."""
    rule["events"] = []
    rule.pop("trigger_info", None)
    rule["event_summary"] = (
        "no trigger event (the device it watched was likely removed); this automation never fires"
    )


def test_empty_trigger_is_a_warning(tmp_path) -> None:
    """A rule HomeClaw reads back with no trigger event is named in a warning, and the run
    goes on: its conditions and linked scene are still compared and brought up to date,
    and the check afterwards warns again instead of failing."""
    fake = _old_home(tmp_path)
    p = "zz HKLS Front Door"
    hidden = [a for a in fake.automations if a["name"] in (f"{p} unlocked", f"{p} battery 50")]
    for rule in hidden:
        _hide_trigger(rule)
    unlocked, battery = sorted(hidden, key=lambda a: a["name"] != f"{p} unlocked")
    # Linked to another scene too, so it needs a rewire as well as new conditions.
    wrong = fake._scene("zz HKLS locked")
    unlocked["action_sets"].append({"id": wrong["id"], "name": wrong["name"]})
    warnings = [
        f'  ? HomeClaw on this Mac shows no trigger for rule "{a["name"]}" ({a["id"]}); '
        "its trigger was not checked"
        for a in (unlocked, battery)
    ]

    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path), HomeClaw(CLI, runner=fake), lines.append) == 0
    text = "\n".join(lines)
    assert "Problems" not in text
    assert "Warnings (the run goes on):\n" + "\n".join(warnings) in text
    assert "Rules: 2 to create, 3 to change, 15 unchanged, 0 no longer wanted" in text
    assert f"  ~ {p} unlocked: scene was zz HKLS unlocked, zz HKLS locked; now zz HKLS unlocked" in text
    dry = [c for c in fake.commands if "--dry-run" in c]
    assert ["automations", "edit", unlocked["id"]] == next(
        c[:3] for c in dry if c[:2] == ["automations", "edit"]
    )
    assert any(c[:3] == ["automations", "rewire", unlocked["id"]] for c in dry)
    assert fake.writes() == []

    lines.clear()
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 0
    assert [(c["operator"], c["value"]) for c in unlocked["conditions"]] == [("==", "0")]
    assert [x["name"] for x in unlocked["action_sets"]] == ["zz HKLS unlocked"]
    # The triggers are left alone.
    assert unlocked["events"] == [] and battery["events"] == []
    after = lines[lines.index("Check after applying, warnings:") :]
    assert after[1:3] == warnings
    assert after[-1] == (
        "Checked: every wanted scene and rule exists once with the wanted content, except "
        "the triggers of 2 rules that HomeClaw does not show (warnings above); nothing "
        "without the prefix changed."
    )


def test_empty_trigger_does_not_hide_other_problems(tmp_path) -> None:
    """Only an empty trigger is a warning: a trigger that is there and differs still
    stops the run, beside the warning."""
    fake = FakeHomeClaw([OTHER_SCENE], [OTHER_RULE])
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lambda _: None) == 0
    _hide_trigger(next(a for a in fake.automations if a["name"] == "zz HKLS Front Door locked"))
    changed = next(a for a in fake.automations if a["name"] == "zz HKLS Front Door reports jammed")
    changed["events"][0]["trigger_value"] = "unknown"
    fake.commands.clear()
    lines: list[str] = []
    assert hkls_apply.run(_new(tmp_path, apply=True), HomeClaw(CLI, runner=fake), lines.append) == 2
    text = "\n".join(lines)
    assert 'shows no trigger for rule "zz HKLS Front Door locked"' in text
    assert f'  ! rule "zz HKLS Front Door reports jammed" ({changed["id"]}) has the trigger' in text
    assert fake.writes() == []


# --- Apple's HomeKit store: model and device id for each lock ---------------------------

FRONT_ID = "AA:00:00:00:00:01"
GARAGE_ID = "BB:00:00:00:00:02"


def store_row(
    name: str, home: int, category: int, device_id: str, model: str = "Lock 1",
    serial: str | None = None, provided: str = "Lock 00001",
) -> tuple:
    """ZCONFIGUREDNAME, ZPROVIDEDNAME, ZMODEL, ZSERIALNUMBER, ZPAIRINGUSERNAME,
    ZIDENTIFIER, ZACCESSORYCATEGORY, ZHOME."""
    return (name, provided, model, serial, device_id, device_id, category, home)


HOME_ROWS = [
    store_row("Front Door", 1, 6, FRONT_ID, serial="SER-FRONT"),
    # A contact sensor with the lock's name.
    store_row("Front Door", 1, 10, "aa:bb:cc:dd:ee:ff", model="Sensor 1"),
    store_row("Garage Door", 1, 6, GARAGE_ID, model="Lock 2"),
    # Another home with a lock of the same name.
    store_row("Front Door", 2, 6, "CC:00:00:00:00:03"),
]


class Store:
    """A HomeKit store like Apple's, in WAL mode with its rows still in the -wal file,
    held open as homed holds it."""

    def __init__(self, tmp_path: Path, rows: list[tuple], homes=("Test Home", "Other Home")):
        self.path = tmp_path / "HomeKit" / "core.sqlite"
        self.path.parent.mkdir()
        self.connection = sqlite3.connect(str(self.path))
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA wal_autocheckpoint=0")
        self.connection.execute("CREATE TABLE ZMKFHOME (Z_PK INTEGER PRIMARY KEY, ZNAME VARCHAR)")
        self.connection.execute(
            "CREATE TABLE ZMKFACCESSORY (Z_PK INTEGER PRIMARY KEY, ZCONFIGUREDNAME VARCHAR, "
            "ZPROVIDEDNAME VARCHAR, ZMODEL VARCHAR, ZSERIALNUMBER VARCHAR, "
            "ZPAIRINGUSERNAME VARCHAR, ZIDENTIFIER VARCHAR, ZACCESSORYCATEGORY INTEGER, "
            "ZHOME INTEGER)"
        )
        self.connection.executemany(
            "INSERT INTO ZMKFHOME (Z_PK, ZNAME) VALUES (?, ?)", list(enumerate(homes, 1))
        )
        self.connection.executemany(
            "INSERT INTO ZMKFACCESSORY (ZCONFIGUREDNAME, ZPROVIDEDNAME, ZMODEL, ZSERIALNUMBER, "
            "ZPAIRINGUSERNAME, ZIDENTIFIER, ZACCESSORYCATEGORY, ZHOME) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        self.connection.commit()
        assert self.path.with_name("core.sqlite-wal").stat().st_size > 0

    def close(self) -> None:
        self.connection.close()


def _locks_sent(ha: FakeHomeAssistant) -> list[dict]:
    return next(body["locks"] for url, _, body in ha.requests if url.endswith("/set_apple_locks"))


def _store_run(
    monkeypatch, tmp_path, rows: list[tuple], fake: FakeHomeClaw | None = None,
    home: str | None = None, **kwargs: Any,
) -> tuple[int, list[str], FakeHomeAssistant, list[str]]:
    """Run --locks-only against a store, recording every database sqlite opens."""
    store = Store(tmp_path, rows)
    opened: list[str] = []
    real_connect = sqlite3.connect

    def connect(database: str, *args: Any, **kw: Any):
        opened.append(str(database))
        return real_connect(database, *args, **kw)

    monkeypatch.setattr(hkls_apply.sqlite3, "connect", connect)
    ha = FakeHomeAssistant()
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    fake = fake or FakeHomeClaw([], [])
    # HomeClaw has the Front Door's serial number cached, not the Garage Door's.
    fake.serials.update({"L-FRONT": "SER-FRONT", "L-GARAGE": "SER-GARAGE"})
    fake.cached |= {"L-FRONT"}
    lines: list[str] = []
    args = _ha_args(locks_only=True, homekit_store=str(store.path), **kwargs)
    runner = fake
    if home:
        def runner(command: list[str], **kw: Any):
            return fake([c for c in command if c not in ("--home", home)], **kw)
    code = hkls_apply.run(args, HomeClaw(CLI, home=home, runner=runner), lines.append)
    store.close()
    assert str(store.path) not in opened
    assert all(not path.startswith(str(store.path.parent)) for path in opened)
    return code, lines, ha, opened


def test_store_read_from_a_copy_and_joined(monkeypatch, tmp_path) -> None:
    """Each lock gets the model and device id of the one door lock of its name in
    HomeClaw's home, checked by serial number where HomeClaw has it cached; the contact
    sensor of the same name and the other home's lock are not taken. Only a copy is
    opened, and the rows still in the -wal file are read."""
    code, lines, ha, opened = _store_run(monkeypatch, tmp_path, HOME_ROWS)
    assert code == 0
    assert len(opened) == 1 and opened[0].endswith("core.sqlite")
    assert _locks_sent(ha) == [
        {"id": "L-FRONT", "name": "Front Door", "room": "Hall", "model": "Lock 1",
         "device_id": FRONT_ID},
        {"id": "L-GARAGE", "name": "Garage Door", "room": "Garage", "model": "Lock 2",
         "device_id": GARAGE_ID},
    ]
    assert lines == [
        (
            'Sent 2 locks in Apple Home to Home Assistant for "Add lock": Front Door, Garage Door '
            "(2 with a device id)."
        )
    ]


def test_store_other_home_by_option(monkeypatch, tmp_path) -> None:
    """With --home, the store's home of that name; the serial number HomeClaw has
    cached then rules out the lock of the same name (another serial)."""
    rows = [*HOME_ROWS, store_row("Garage Door", 2, 6, "DD:00:00:00:00:04", model="Lock 3")]
    code, lines, ha, _ = _store_run(monkeypatch, tmp_path, rows, home="HC-OTHER")
    assert code == 0
    sent = {lock["name"]: lock for lock in _locks_sent(ha)}
    assert sent["Garage Door"]["device_id"] == "DD:00:00:00:00:04"
    assert "device_id" not in sent["Front Door"]
    assert lines[0] == (
        "Warning: Front Door: no lock of that name with serial number SER-FRONT in "
        "'Other Home' in Apple's HomeKit store; sent without model and device id."
    )


def test_store_two_locks_of_one_name(monkeypatch, tmp_path) -> None:
    """Without a cached serial number, two door locks of the lock's name in the home
    leave it without the fields, with a warning."""
    rows = [*HOME_ROWS, store_row("Garage Door", 1, 6, "EE:00:00:00:00:05")]
    code, lines, ha, _ = _store_run(monkeypatch, tmp_path, rows)
    assert code == 0
    sent = {lock["name"]: lock for lock in _locks_sent(ha)}
    assert "device_id" not in sent["Garage Door"] and "model" not in sent["Garage Door"]
    assert sent["Front Door"]["device_id"] == FRONT_ID
    assert lines[0] == (
        "Warning: Garage Door: 2 locks of that name in 'Test Home' in Apple's HomeKit "
        "store; sent without model and device id."
    )


def test_store_one_device_id_for_two_locks(monkeypatch, tmp_path) -> None:
    rows = [
        store_row("Front Door", 1, 6, FRONT_ID, serial="SER-FRONT"),
        store_row("Garage Door", 1, 6, FRONT_ID),
    ]
    code, lines, ha, _ = _store_run(monkeypatch, tmp_path, rows)
    assert code == 0
    assert all("device_id" not in lock for lock in _locks_sent(ha))
    assert len([line for line in lines if "matched more than one lock" in line]) == 2


def test_store_home_not_known(monkeypatch, tmp_path) -> None:
    fake = FakeHomeClaw([], [])
    for home in fake.homes:
        home["is_selected"] = home["is_primary"] = False
    code, lines, ha, _ = _store_run(monkeypatch, tmp_path, HOME_ROWS, fake=fake)
    assert code == 0
    assert all("device_id" not in lock for lock in _locks_sent(ha))
    assert lines[0] == (
        "Warning: HomeClaw's home is not known; the locks are sent without model and device id."
    )


def test_store_unreadable(monkeypatch, tmp_path) -> None:
    """A store that cannot be copied or read gives a warning, and the list is sent
    without the new fields."""
    ha = FakeHomeAssistant()
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    bad = tmp_path / "core.sqlite"
    bad.write_text("not a database")
    for store in (str(bad), NO_STORE):
        ha.requests.clear()
        lines: list[str] = []
        fake = FakeHomeClaw([], [])
        args = _ha_args(locks_only=True, homekit_store=store)
        assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lines.append) == 0
        assert lines[0].startswith("Warning: Apple's HomeKit store could not be read (")
        assert "Full Disk Access" in lines[0]
        assert _locks_sent(ha) == [
            {"id": "L-FRONT", "name": "Front Door", "room": "Hall"},
            {"id": "L-GARAGE", "name": "Garage Door", "room": "Garage"},
        ]
        # Without a store, HomeClaw is not asked for the home or serial numbers.
        assert fake.commands == [["list", "--category", "lock"]]


def test_show_locks_sends_nothing(monkeypatch, tmp_path) -> None:
    """--show-locks prints what would be sent and needs no Home Assistant."""

    def no_network(*_: Any, **__: Any):
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", no_network)
    monkeypatch.delenv("HKLS_HA_TOKEN", raising=False)
    store = Store(tmp_path, HOME_ROWS)
    fake = FakeHomeClaw([], [])
    lines: list[str] = []
    args = _ha_args(show_locks=True, ha_url=None, homekit_store=str(store.path))
    assert hkls_apply.run(args, HomeClaw(CLI, runner=fake), lines.append) == 0
    store.close()
    assert lines[:3] == [
        "Would send 2 locks to Home Assistant (nothing sent):",
        f"  Front Door (Hall): model Lock 1, device id {FRONT_ID}",
        f"  Garage Door (Garage): model Lock 2, device id {GARAGE_ID}",
    ]
    assert json.loads(lines[3])["locks"][1]["device_id"] == GARAGE_ID
    assert fake.writes() == []


def test_show_locks_takes_no_other_mode() -> None:
    import pytest

    for argv in (["--show-locks", "--apply"], ["--show-locks", "--locks-only"],
                 ["--show-locks", "--wanted", "x.json"]):
        with pytest.raises(SystemExit):
            hkls_apply.parse_args(argv)
    args = hkls_apply.parse_args(["--show-locks"])
    assert args.show_locks and args.homekit_store == "~/Library/HomeKit/core.sqlite"


# --- Ordinary failures: one line each, no traceback -------------------------------------


def _main(monkeypatch, capsys, argv: list[str], fake: FakeHomeClaw | None = None):
    """Run main() with homeclaw-cli replaced by fake (if given); return the exit code,
    stdout and stderr."""
    if fake is not None:
        monkeypatch.setattr(hkls_apply, "HomeClaw", lambda cli, home: HomeClaw(CLI, home, runner=fake))
    code = hkls_apply.main([*argv, "--homekit-store", NO_STORE])
    out, err = capsys.readouterr()
    return code, out, err


def _with_ha(monkeypatch, ha: FakeHomeAssistant | Any) -> list[str]:
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    return ["--ha-url", "http://ha.test:8123/"]


def test_homeclaw_not_found(monkeypatch, capsys, tmp_path) -> None:
    cli = str(tmp_path / "homeclaw-cli")
    code, _, err = _main(monkeypatch, capsys, ["--cli", cli, "--wanted", str(_args(tmp_path).wanted)])
    assert code == 1
    assert err == (
        f"error: homeclaw-cli not found at {cli}. Install HomeClaw (see the README), or give "
        "the path of its homeclaw-cli with --cli.\n"
    )


def test_homeclaw_cannot_be_run(monkeypatch, capsys, tmp_path) -> None:
    cli = tmp_path / "homeclaw-cli"
    cli.write_text("#!/bin/sh\necho '[]'\n")  # not executable
    code, _, err = _main(monkeypatch, capsys, ["--cli", str(cli), "--wanted", str(_args(tmp_path).wanted)])
    assert code == 1
    assert err == (
        f"error: cannot run homeclaw-cli at {cli}: Permission denied. Give the path of "
        "HomeClaw's homeclaw-cli with --cli.\n"
    )


def test_homeclaw_hangs() -> None:
    import pytest

    def hang(command: list[str], **kwargs: Any):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    with pytest.raises(hkls_apply.HomeClawError) as err:
        HomeClaw(CLI, runner=hang).scenes()
    assert str(err.value) == (
        'homeclaw-cli did not answer "scenes" within 15 minutes. Check that HomeClaw is '
        "running and can reach the home, then run again."
    )


def test_homeclaw_prints_no_json() -> None:
    import pytest

    def chatty(command: list[str], **kwargs: Any):
        return subprocess.CompletedProcess(command, 0, "HomeClaw is\n  not running\n", "")

    with pytest.raises(hkls_apply.HomeClawError) as err:
        HomeClaw(CLI, runner=chatty).automations()
    assert str(err.value) == (
        'homeclaw-cli automations list did not print JSON: "HomeClaw is not running". '
        "Check that HomeClaw is running and up to date."
    )


def test_wanted_file_cannot_be_read(monkeypatch, capsys, tmp_path) -> None:
    fake = FakeHomeClaw([], [])
    missing = str(tmp_path / "missing.json")
    code, _, err = _main(monkeypatch, capsys, ["--wanted", missing], fake)
    assert (code, err) == (2, f"error: cannot read --wanted {missing}: No such file or directory.\n")
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    code, _, err = _main(monkeypatch, capsys, ["--wanted", str(broken)], fake)
    assert code == 2
    assert err.startswith(f"error: cannot read --wanted {broken}: Expecting property name")
    assert fake.commands == []


def test_token_file_cannot_be_read(monkeypatch, capsys, tmp_path) -> None:
    ha = FakeHomeAssistant()
    argv = _with_ha(monkeypatch, ha)
    missing = str(tmp_path / "token")
    code, _, err = _main(monkeypatch, capsys, [*argv, "--token-file", missing], FakeHomeClaw([], []))
    assert (code, err) == (
        2, f"error: cannot read --token-file {missing}: No such file or directory.\n"
    )
    assert ha.requests == []


def test_ha_url_is_not_a_url(monkeypatch, capsys) -> None:
    ha = FakeHomeAssistant()
    _with_ha(monkeypatch, ha)
    for url in ("homeassistant.local:8123", "homeassistant.local", "ftp://ha.test"):
        code, _, err = _main(monkeypatch, capsys, ["--ha-url", url], FakeHomeClaw([], []))
        assert (code, err) == (
            2,
            (f'error: --ha-url "{url}" is not a URL; give it with http:// or https://, for '
             "example http://homeassistant.local:8123.\n"),
        )
    assert ha.requests == []


def test_home_assistant_cannot_be_reached(monkeypatch, capsys) -> None:
    import urllib.error

    def refused(request, timeout: float):
        raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

    def times_out(request, timeout: float):
        raise TimeoutError("timed out")

    for urlopen, reason in ((refused, "[Errno 61] Connection refused"), (times_out, "timed out")):
        argv = _with_ha(monkeypatch, urlopen)
        code, _, err = _main(monkeypatch, capsys, argv, FakeHomeClaw([], []))
        assert (code, err) == (
            1,
            (f"error: cannot reach Home Assistant at http://ha.test:8123/: {reason}. Check "
             "--ha-url (or HKLS_HA_URL) and that Home Assistant is running.\n"),
        )


def test_token_refused_stops_at_once(monkeypatch, capsys) -> None:
    """A wrong token, or one of a user who is not an administrator (also 401): one line,
    and nothing after the first call."""
    for status in (401, 403):
        ha = FakeHomeAssistant(set_locks_status=status)
        argv = _with_ha(monkeypatch, ha)
        fake = FakeHomeClaw([], [])
        code, out, err = _main(monkeypatch, capsys, argv, fake)
        assert (code, err) == (
            1,
            (f"error: Home Assistant refused the token ({status}). Use a long-lived access "
             "token of an administrator, made in your Home Assistant profile under Security.\n"),
        )
        assert "Add lock" not in out
        assert len(ha.requests) == 1
        assert fake.commands == [["list", "--category", "lock"]]


def test_integration_not_added(monkeypatch, capsys) -> None:
    """Neither action is there: a warning for the locks, then one line, and no plan."""
    ha = FakeHomeAssistant(set_locks_status=400, rules_status=400)
    argv = _with_ha(monkeypatch, ha)
    fake = FakeHomeClaw([], [])
    code, out, err = _main(monkeypatch, capsys, argv, fake)
    assert code == 1
    assert (
        "Home Assistant did not take the list of locks (400: Service "
        "homekit_lock_sync.set_apple_locks not found.). HomeKit Lock Sync is not set up "
        'there, or is a version without this action; "Add lock" offers only manual entry.'
    ) in out
    assert err == (
        "error: Home Assistant has no HomeKit Lock Sync set up (400: 400: Bad Request). Add "
        "the integration under Settings → Devices & services, then run again.\n"
    )
    assert fake.commands == [["list", "--category", "lock"]]


def test_other_http_errors(monkeypatch, capsys) -> None:
    for ha, action in (
        (FakeHomeAssistant(set_locks_status=500), "set_apple_locks"),
        (FakeHomeAssistant(rules_status=500), "apple_rules"),
    ):
        argv = _with_ha(monkeypatch, ha)
        code, _, err = _main(monkeypatch, capsys, argv, FakeHomeClaw([], []))
        assert code == 1
        assert err.startswith(f"error: Home Assistant answered 500 to homekit_lock_sync.{action}: ")


def test_answer_is_not_home_assistants(monkeypatch, capsys) -> None:
    for answer, reason in ((b"<html>router</html>", "not JSON"), (b'{"ok": 1}', "no service_response")):
        argv = _with_ha(monkeypatch, FakeHomeAssistant(rules_answer=answer))
        code, _, err = _main(monkeypatch, capsys, argv, FakeHomeClaw([], []))
        assert (code, err) == (
            1,
            (f"error: the answer from http://ha.test:8123/ is not Home Assistant's ({reason}). "
             "Check --ha-url.\n"),
        )
