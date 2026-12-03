"""The Mac script's tests that need nothing from the integration.

The script must run on Python 3.9, the version macOS ships, so CI also runs this file on
3.9, with `pytest --noconftest` since conftest.py imports Home Assistant. Keep it to the
standard library, the script and apple_fakes.py.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

from apple import hkls_apply
from apple.hkls_apply import HomeClaw
from tests.apple_fakes import (
    CLI,
    FRONT_ID,
    GARAGE_ID,
    HOME_ROWS,
    NO_STORE,
    FakeHomeClaw,
    Store,
    _ha_args,
    _main,
    _no_home_assistant,
    _uninstall_home,
    _with_ha,
)

# --- Running against a fake homeclaw-cli -----------------------------------------------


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


def test_delete_needs_apply() -> None:
    import pytest

    with pytest.raises(SystemExit):
        hkls_apply.parse_args(["--wanted", "x.json", "--delete"])


# --- --remove-all --------------------------------------------------------------------------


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


def test_locks_only_takes_no_wanted_or_apply() -> None:
    import pytest

    for argv in (["--locks-only", "--wanted", "x.json"], ["--locks-only", "--apply"]):
        with pytest.raises(SystemExit):
            hkls_apply.parse_args(argv)
    assert hkls_apply.parse_args(["--locks-only", "--ha-url", "http://ha.test"]).locks_only


# --- Bringing existing scenes and rules up to date -------------------------------------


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


# --- Apple's HomeKit store: model and device id for each lock ---------------------------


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
