"""Fakes and shared data for the Mac script's tests (test_apple_plan.py, test_apple_script.py).

HomeClaw is replaced by FakeHomeClaw, a runner that answers like homeclaw-cli from an
in-memory home and records each command. FakeHomeAssistant is not here, since it answers
with the integration's wanted list.

Only the standard library and the script, so this runs on Python 3.9 like the script.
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
from apple.hkls_apply import HomeClaw

CLI = "homeclaw-cli"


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


OTHER_SCENE = {"id": "SC-OTHER", "name": "Lock Doors", "action_count": 3}
OTHER_RULE = {
    "id": "AU-OTHER",
    "name": "Front Door Locks",
    "enabled": True,
    "event_summary": "Front Door lock_current_state = locked",
}
# Starts with the letters of the prefix but not "zz HKLS ", so it is not ours.
LOOKALIKE = {"id": "AU-LOOK", "name": "zz HKLSX test", "enabled": True, "event_summary": ""}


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


# --- Sending the locks to Home Assistant -------------------------------------------------


# A store path that does not exist, so no test reads this Mac's own HomeKit store.
NO_STORE = "/nonexistent/hkls-test/core.sqlite"


def _ha_args(**kwargs: Any) -> argparse.Namespace:
    defaults = {
        "wanted": None, "ha_url": "http://ha.test:8123/", "token_file": None,
        "apply": False, "delete": False, "locks_only": False, "show_locks": False,
        "remove_all": False, "homekit_store": NO_STORE,
    }
    return argparse.Namespace(**{**defaults, **kwargs})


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


# --- Ordinary failures: one line each, no traceback -------------------------------------


def _main(monkeypatch, capsys, argv: list[str], fake: FakeHomeClaw | None = None):
    """Run main() with homeclaw-cli replaced by fake (if given); return the exit code,
    stdout and stderr."""
    if fake is not None:
        monkeypatch.setattr(hkls_apply, "HomeClaw", lambda cli, home: HomeClaw(CLI, home, runner=fake))
    code = hkls_apply.main([*argv, "--homekit-store", NO_STORE])
    out, err = capsys.readouterr()
    return code, out, err


def _with_ha(monkeypatch, ha: Any) -> list[str]:
    monkeypatch.setattr(hkls_apply.urllib.request, "urlopen", ha)
    monkeypatch.setenv("HKLS_HA_TOKEN", "secret")
    return ["--ha-url", "http://ha.test:8123/"]
