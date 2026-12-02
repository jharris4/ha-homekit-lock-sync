# ha-homekit-lock-sync

A Home Assistant custom integration for HomeKit locks that stay paired to Apple Home, tested with the Schlage Encode Plus (which needs Apple Home for Home Key). Home Assistant reaches them through entities shared over HomeKit Bridge, and rules on the Apple side copy state across. The integration (`homekit_lock_sync`) creates those entities and polls the Apple side one lock at a time for state and battery; a script on the Mac creates the Apple Home scenes and rules through [HomeClaw](https://github.com/omarshahine/HomeClaw).

What you get for each lock in Home Assistant: a lock entity that locks and unlocks the door and shows locked, unlocked, jammed and unknown; a battery sensor in ten-point bands; a reachability sensor over Thread; and, shared by all locks, a link sensor that shows whether the Apple side is answering.

Status: version 0.1.0. In daily use on three Schlage Encode Plus locks since November 2026, on Home Assistant 2026.11. Not tested with other locks or other Home Assistant versions. This integration locks and unlocks doors: use it at your own risk, and read [Limitations](#limitations) first. How it works inside is in [docs/how-it-works.md](docs/how-it-works.md).

## Why not something simpler

- **Pair the lock to Home Assistant directly** (the HomeKit Device integration): a HomeKit lock accepts one controller. If Home Assistant takes it, Apple Home loses the lock and Home Key stops working.
- **Matter**: the Encode Plus is HomeKit only.
- **The Schlage cloud integration**: works beside Apple Home, but it polls the cloud and needs the lock's Wi-Fi on, which users report drains the battery quickly with Thread also on.
- **Apple Home automations calling Home Assistant**: an automation on a home hub cannot post to Home Assistant, and Shortcuts does not offer the lock's battery level.

So the only way across is the one Apple Home already has: accessories that Home Assistant shares through HomeKit Bridge, written by Apple Home rules. A rule can only write fixed values, which is why battery comes in bands.

## Layout

- `custom_components/homekit_lock_sync/`: the integration. The Marketplace installs this folder, or copy it by hand to the Home Assistant config's `custom_components/`.
- `apple/hkls_apply.py`: the Mac script. Standard library only; runs on the Mac's own Python 3.9.
- `tests/`: tests for both.
- `docs/how-it-works.md`: the design.
- `assets/icon.svg`: the icon; `custom_components/homekit_lock_sync/brand/` holds its renders.

## Requirements

- Home Assistant with HomeKit Bridge, and Apple Home with a home hub (Apple TV or HomePod) that runs the rules.
- A Mac signed in to an Apple account that is a member of the home, with HomeClaw (below). The Mac is needed only to create and update the Apple Home rules; the rules run on the home hub, and the integration works with the Mac off.
- For the reachability check: a route from Home Assistant into the locks' Thread network (see [Reachability over Thread](#reachability-over-thread)).

## Installing HomeClaw on the Mac

[HomeClaw](https://github.com/omarshahine/HomeClaw) is a free Mac app with a command line that can list and create Apple Home scenes and automations through Apple's HomeKit API. The Mac script drives that command line.

1. Install HomeClaw from the [Mac App Store](https://apps.apple.com/us/app/homeclaw/id6759682551?mt=12). It needs macOS 26 or later. There is no Homebrew package: Apple allows HomeKit access only to App Store, TestFlight and development builds.
2. Open HomeClaw and allow it access to Home data when macOS asks. It stays in the menu bar, and its command line only works while the app is running.
3. The command line is inside the app, at `/Applications/HomeClaw.app/Contents/MacOS/homeclaw-cli`. That is the script's default; `--cli` points it elsewhere.
4. Check it: `/Applications/HomeClaw.app/Contents/MacOS/homeclaw-cli status` should print `"ready" : true` and at least one home.
5. Leave HomeClaw's webhook and HTTP server off (the default). Nothing here uses them.

## Tests

The integration tests run a real Home Assistant core in-process and fail on any logged error. They use the `pytest-homeassistant` package pinned to Home Assistant 2026.11.3, since `pytest-homeassistant-custom-component` had no release for 2026.11 when this was written. No test touches a real home: Apple Home, HomeClaw, zeroconf and the pings are all faked.

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r tests/requirements_test.txt
.venv/bin/python -m pytest tests
.venv/bin/ruff check custom_components tests apple
```

## Setting up

> **Required manual step: HomeKit Bridge must share the integration's entities.** The integration does not touch your HomeKit Bridge configuration. Unless you add the Apple-facing entities (`switch.hkls_*` and `light.hkls_*`) to a bridge yourself, Apple Home never sees them, no request is ever answered, every lock goes unavailable and the Mac script stops because it cannot find the accessories.
>
> - **Bridge set up in YAML:** add the globs to that bridge's filter, beside anything it already includes. This is done once; locks added later are covered by the globs.
>
>   ```yaml
>   homekit:
>     - name: ...
>       filter:
>         include_entities:
>           - ...                   # what the bridge already shares
>         include_entity_globs:
>           - switch.hkls_*
>           - light.hkls_*
>   ```
>
> - **Bridge set up in the UI:** its options cannot take globs. In the bridge's options, pick each `switch.hkls_…` and `light.hkls_…` entity by hand, and do it again whenever you add a lock.
>
> Put them on the same bridge as the lock's existing helpers, if you adopt any. HomeKit Bridge picks up new entities only when it starts, so restart Home Assistant (or reload the bridge) after adding a lock.

1. Install the integration, in one of two ways:
   - **Through the Marketplace** (built into Home Assistant from 2026.11): Settings → Marketplace → "Add from link" (upper right), enter `jharris4/ha-homekit-lock-sync` under "GitHub link", then Add. Select it in the list, select Install, then Install again in the dialog. Adding from a link needs the Marketplace's GitHub sign-in, which it asks for the first time.
   - **By hand:** copy `custom_components/homekit_lock_sync/` to Home Assistant's `custom_components/`.

   The Marketplace can add the repository only while it is public on GitHub.
2. Do the required HomeKit Bridge step above (for a YAML bridge, now; for a UI bridge, after step 6, once the entities exist).
3. Restart Home Assistant.
4. Add HomeKit Lock Sync (Settings → Devices & services).
5. On the Mac, with HomeClaw installed and running (see above), make a long-lived access token in Home Assistant and send Home Assistant the locks in Apple Home, so "Add lock" can offer them. This reads Apple Home and changes nothing there:

   ```sh
   export HKLS_HA_URL=http://homeassistant.local:8123
   export HKLS_HA_TOKEN=...   # or --token-file
   python3 apple/hkls_apply.py --locks-only
   ```

   With each lock the script sends its model and HomeKit device id, read from a copy of Apple's own HomeKit store on the Mac (`~/Library/HomeKit/core.sqlite`; the script never opens the live file and never writes there). They let "Add lock" match the lock to its record on the Thread network for the reachability check. The Mac must be signed in to an Apple account that is a member of the home. macOS may refuse the app the script runs in access to `~/Library/HomeKit`; the script then warns and sends the locks without them. To see what it would send without sending anything (no Home Assistant needed):

   ```sh
   python3 apple/hkls_apply.py --show-locks
   ```

   If it warns that the store could not be read, give Terminal (or the app it runs in) Full Disk Access in System Settings → Privacy & Security.

6. Add each lock with "Add lock": pick it from the list, or choose "Enter manually" (or skip step 5) and type its name in Apple Home. Then check its name in Home Assistant, which makes the entity ids, and optionally pick existing helpers to keep using. The last step, "Reachability check", asks which lock on the Thread network it is (see below); the match is chosen for you when the script sent the lock's device id, or when its model is the only one of its kind, and "No reachability check" is always offered.

   The Apple-facing entities (`switch.hkls_…` and `light.hkls_…`) are exposed to no voice assistant: the integration sets that when it creates them. Otherwise, with "Expose new entities" on (Settings → Voice assistants), Home Assistant would expose them, and `switch.hkls_<door>_unlock` would let a voice command unlock the door. Keep them that way; Settings → Voice assistants → Expose shows what is exposed. Home Assistant does not expose a lock by default, as a security device; whether to expose the lock entity itself is up to you.

7. Restart Home Assistant (or reload the bridge) so HomeKit Bridge shares the new entities. Check that they appear in Apple Home. They land in the bridge's default room; moving them all into one room (a "Locks" room, say) keeps the scenes in that room too.
8. On the Mac, run the script. It is a dry run unless given `--apply`, and every run sends the list of locks again:

   ```sh
   python3 apple/hkls_apply.py            # prints the plan and checks it with HomeClaw's dry run
   python3 apple/hkls_apply.py --apply    # creates what is missing and updates what differs
   ```

   It only ever touches scenes and rules whose name starts with `zz HKLS `. If HomeClaw shows a rule with no trigger, the script warns and carries on; HomeClaw on one Mac can miss the trigger of a rule the home hub still runs.

9. In the Home app, turn off "Show in Home View" for every `zz HKLS` scene: twelve shared ones, plus `zz HKLS jammed` and `zz HKLS unknown` when any lock does not use an existing status helper, plus six for each lock that does not use existing helpers. Two of those six, `zz HKLS <lock> lock` and `… unlock`, lock and unlock the door when run, and tapping a scene's tile runs it, so do not tap those. This cannot be scripted: HomeKit gives other apps no access to that setting. It is done once for the whole home: a scene hidden by one person is hidden for everyone who shares the home. To check, look at the Home tab's main view; the Home app's Scenes page still lists hidden scenes.

## Reachability over Thread

Apple Home answers a state request from the state the home hub holds, also for a lock whose batteries are out, so the requests alone cannot tell a dead lock from a live one. For each lock with a reachability check, the integration pings the lock itself over Thread: every 5 minutes (an option; 0 turns it off for every lock), up to 3 pings one at a time (an option), each waiting 5 s for the reply (an option; a lock can take 2.5 s), stopping at the first reply. Two checks in a row without a reply make the lock unreachable: `binary_sensor.<door>_lock_reachable` turns off and the lock goes unavailable, so Home Assistant sends it no lock or unlock. One reply brings both back. State and battery requests go on meanwhile.

A failed check counts against a lock only when the fault is likely the lock's. Otherwise the lock keeps the state it had:

- **A lock is watched only once it has answered a ping.** Until then, failed checks leave it available and its sensor unknown, because nothing has shown that Home Assistant can reach the lock at all. After two rounds without a reply, one warning is logged and a repair appears under Settings → System → Repairs; both name the lock. The repair goes away at the first reply. While it is there, the check does nothing for that lock: give Home Assistant a route to it (see the requirements below), or choose "No reachability check" in the lock's "Reconfigure" step.
- **A ping that could not be sent is not a missing reply.** When Home Assistant cannot send the ping at all (it has no route), or knows no address for the lock, nothing is counted and the lock's reachability sensor goes unavailable.
- **Locks failing together are blamed on the route.** If no lock answers in a round, and two or more of those that failed were reachable until then, the integration blames its own route into Thread rather than the locks: only the reachability sensors go unavailable, with one warning.
- **A single lock has no such witness.** Once the lock has answered a ping, the integration cannot tell the lock going silent from its own route into Thread going down (a border router restarting, say). Either makes the lock unavailable until a ping is answered again. The same holds for the last reachable lock of several.

What the checks found is kept across restarts and reloads: each lock's last address, whether it has ever answered, and whether it is unreachable. A lock that went silent therefore stays unavailable through a restart, and is still pinged at its last address after its record has left the network.

Requirements:

- Home Assistant needs a route into the Thread network the locks are on, through a Thread border router (an Apple TV or HomePod, or Home Assistant's own OpenThread Border Router on the same Thread network), and it must see the locks' `_hap._udp` records over mDNS. Home Assistant's own zeroconf browses those records; the integration reads its cache before each check, by the lock's HomeKit device id, since the addresses can change. Seeing a lock's record does not prove the route: the records travel over mDNS on the local network, while the ping needs a route to the Thread network's own prefix, which Home Assistant in a container, in a virtual machine or on another VLAN may not have.
- An ICMP socket. Home Assistant's core runs as root on Home Assistant OS, so it can open one, as its Ping integration does. If none can be opened, the reachability sensors are unavailable and one warning is logged.

## Updating

1. Install the update from Settings → Updates when the Marketplace offers one, or copy the new `custom_components/homekit_lock_sync/` over the old one by hand. Then restart Home Assistant (a reload does not load new code; after a Marketplace update, a repair under Settings → System → Repairs offers the restart). If the update adds Apple-facing entities, HomeKit Bridge shares them at that restart; move them to the room of the others in Apple Home.
2. On the Mac, run the script's dry run, then `--apply` (step 8). An update can change what the Apple side needs, and the script brings existing scenes and rules up to date in place, keeping their ids, as well as creating what is new. A scene updated in place keeps its "Show in Home View" setting.
3. Reload the Home Assistant page with a hard refresh (Cmd-Shift-R or Ctrl-Shift-R), or restart the companion app. The browser keeps the integration's form text from before the update, so until then a new form step shows raw field names (such as `apple_lock`) and no title or description.

Adding a lock later is steps 5 to 9 again, plus picking its new entities in the bridge's options if the bridge was set up in the UI.

A lock added before the reachability check existed gets it through its "Reconfigure" step: run the script once (step 5) so the device ids are sent, then reconfigure the lock and confirm the preselected lock on the Thread network. Each change reloads the entry.

## Limitations

- **Battery is banded.** Apple Home rules can only write fixed values, so the battery sensor reports the top of a ten-point band (a fresh battery reads 100), with the range in its `range` attribute.
- **State is polled, not only pushed.** Changes reach Home Assistant at once through Apple Home rules; on top of that, each lock's state is requested every 15 minutes (an option), starting 90 s after Home Assistant starts, to correct anything missed. Battery is requested every 6 hours (an option).
- **Without the reachability check, a dead lock looks alive.** The home hubs answer a state request from the state they hold, even for a lock with its batteries out. Only the ping over Thread notices a lock that has gone silent.
- **The reachability check needs one reply before it watches a lock, and a single lock cannot be told from the route.** A lock that has never answered a ping is never made unavailable by the check; a repair says so. A single lock that has answered and then stops goes unavailable whether the lock went silent or Home Assistant's route into Thread did (see [Reachability over Thread](#reachability-over-thread)).
- **No retries.** A lock or unlock that is not confirmed within 20 s (an option) logs a warning and asks for the lock's state; it is not sent again, since a door moving late would be a surprise.
- **Jammed and unknown need the integration's own status switch.** A lock that adopts an existing status helper shows only locked and unlocked.
- **About 20 scenes to hide by hand** (Setting up, step 9). HomeKit gives other apps no access to "Show in Home View".
- **A changed rule trigger is not updated.** HomeClaw cannot change a rule's trigger in place. If an update ever changes one, the script stops, names the rule and gives the `homeclaw-cli automations delete <id>` command to run before running the script again.
- **Not known yet:** whether the requests cost lock battery (both intervals are options for that reason), and whether a lock or unlock sent by a rule triggers the Home app's lock notifications when nobody is home.
- **One lock model tested**: the Schlage Encode Plus. Other HomeKit locks should work, since everything goes through standard HomeKit characteristics, but none has been tried.

## License

MIT. See [LICENSE](LICENSE).
