# ha-homekit-lock-sync

A Home Assistant custom integration for HomeKit locks that stay paired to Apple Home, tested with the Schlage Encode Plus (which needs Apple Home for Home Key). Home Assistant reaches them through entities shared over HomeKit Bridge, and rules on the Apple side copy state across. The integration (`homekit_lock_sync`) creates those entities and polls the Apple side one lock at a time for state and battery; a script on the Mac creates the Apple Home scenes and rules through [HomeClaw](https://github.com/omarshahine/HomeClaw).

What you get for each lock in Home Assistant: a lock entity that locks and unlocks the door and shows locked, unlocked, jammed and unknown; a battery sensor in ten-point bands; a reachability sensor over Thread; a sensor that turns on when the lock's changes keep reaching Home Assistant late (see [Troubleshooting](#troubleshooting)); and, shared by all locks, a link sensor that shows whether the Apple side is answering.

Status: version 0.2.7. In daily use on three Schlage Encode Plus locks since November 2026. Not tested with other locks. This integration locks and unlocks doors: use it at your own risk, and read [Security](#security) and [Limitations](#limitations) first. How it works inside is in [docs/how-it-works.md](docs/how-it-works.md).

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

- Home Assistant 2026.11.3 or later, with HomeKit Bridge, and Apple Home with a home hub (Apple TV or HomePod) that runs the rules.
- A Mac with macOS 26 or later, signed in to an Apple account that is a member of the home, with HomeClaw (below). The Mac is needed only to create and update the Apple Home rules; the rules run on the home hub, and the integration works with the Mac off.
- For the reachability check: a route from Home Assistant into the locks' Thread network (see [Reachability over Thread](#reachability-over-thread)).

## Installing HomeClaw on the Mac

[HomeClaw](https://github.com/omarshahine/HomeClaw) is a free Mac app with a command line that can list and create Apple Home scenes and automations through Apple's HomeKit API. The Mac script drives that command line.

1. Install HomeClaw from the [Mac App Store](https://apps.apple.com/us/app/homeclaw/id6759682551?mt=12). It needs macOS 26 or later. There is no Homebrew package: Apple allows HomeKit access only to App Store, TestFlight and development builds.
2. Open HomeClaw and allow it access to Home data when macOS asks. It stays in the menu bar, and its command line only works while the app is running.
3. The command line is inside the app, at `/Applications/HomeClaw.app/Contents/MacOS/homeclaw-cli`. That is the script's default; `--cli` points it elsewhere.
4. Check it: `/Applications/HomeClaw.app/Contents/MacOS/homeclaw-cli status` should print `"ready" : true` and at least one home.
5. Leave HomeClaw's webhook and HTTP server off (the default). Nothing here uses them.

## Getting the Mac script

The Marketplace installs the integration on Home Assistant and nothing on the Mac. The Mac script, `apple/hkls_apply.py`, comes from this repository. Use the version that matches the integration in Home Assistant: the two change together.

1. On the Mac, open the repository's [releases](https://github.com/jharris4/ha-homekit-lock-sync/releases), find the release of the version you installed, and under Assets download "Source code (zip)". Double-click the zip in Finder if your browser has not unzipped it. That gives a folder `ha-homekit-lock-sync-<version>`, for example `ha-homekit-lock-sync-0.2.2`.
2. In Terminal, go to that folder, for example `cd ~/Downloads/ha-homekit-lock-sync-0.2.2`. The commands below run from there.
3. Check it: `python3 apple/hkls_apply.py --help` prints the script's options. The script needs only Python's standard library and runs on the Python 3.9 in Apple's command line tools. If they are not installed, macOS offers to install them the first time `python3` runs; accept, then run the command again.

With git instead: `git clone https://github.com/jharris4/ha-homekit-lock-sync.git`, then `git checkout <version>` inside it.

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
> - **Bridge set up in the UI:** its options cannot take globs. In the bridge's options, with the mode set to include, pick each `switch.hkls_…` and `light.hkls_…` entity by hand, and do it again whenever you add a lock.
>
> The Apple-facing entities are hidden in Home Assistant, and HomeKit Bridge shares a hidden entity only when its filter names it, by entity id or by glob. A bridge that shares whole domains (`include_domains` in YAML; in the UI, exclude mode, or include mode with no switch or light picked) does not share them.
>
> Keep the lock entity itself, `lock.<door>_lock`, out of HomeKit Bridge. Unlike the Apple-facing entities it is not hidden. Shared with Apple Home, it shows up there as a second lock for the door, which moves the real one through Home Assistant: one more way to unlock the door. A bridge in YAML shares it when its filter includes the `lock` domain or when it has no filter; leave `lock` out of its `include_domains`, or add each `lock.<door>_lock` to its `exclude_entities`. A bridge set up in the UI does not share locks itself, but setting one up with the lock domain picked adds a separate HomeKit Bridge entry for each lock that exists then. Do not pair the one for this integration's lock with Apple Home; delete it under Settings → Devices & services → HomeKit Bridge.
>
> Put them on the same bridge as the lock's existing helpers, if you adopt any. HomeKit Bridge picks up new entities only when it starts, so restart Home Assistant (or reload the bridge) after adding a lock.

1. Install the integration, in one of two ways:
   - **Through the Marketplace** (built into Home Assistant from 2026.11): Settings → Marketplace → "Add from link" (upper right), enter `jharris4/ha-homekit-lock-sync` under "GitHub link", then Add. Select it in the list, select Install, then Install again in the dialog. Adding from a link needs the Marketplace's GitHub sign-in, which it asks for the first time.
   - **By hand:** copy `custom_components/homekit_lock_sync/` to Home Assistant's `custom_components/`.

   The Marketplace can add the repository only while it is public on GitHub.
2. Do the required HomeKit Bridge step above (for a YAML bridge, now; for a UI bridge, after step 6, once the entities exist).
3. Restart Home Assistant.
4. Add HomeKit Lock Sync (Settings → Devices & services).
5. On the Mac, with HomeClaw installed and running and the script downloaded (see above), make a long-lived access token in Home Assistant and send Home Assistant the locks in Apple Home, so "Add lock" can offer them. The token must be made by a user who is an administrator, in your Home Assistant profile under Security. Home Assistant refuses any other user's token for the action the script calls, and the script then stops with "Home Assistant refused the token". Sending the locks reads Apple Home and changes nothing there:

   ```sh
   export HKLS_HA_URL=http://homeassistant.local:8123
   export HKLS_HA_TOKEN=...   # or --token-file
   python3 apple/hkls_apply.py --locks-only
   ```

   With each lock the script sends its model and HomeKit device id, read from a copy of Apple's own HomeKit store on the Mac (`~/Library/HomeKit/core.sqlite`; the script copies it, with its `-wal` and `-shm` files, to a temporary folder, opens only the copy as a database and never writes to `~/Library/HomeKit`). They let "Add lock" match the lock to its record on the Thread network for the reachability check. The Mac must be signed in to an Apple account that is a member of the home. macOS may refuse the app the script runs in access to `~/Library/HomeKit`; the script then warns and sends the locks without them. To see what it would send without sending anything (no Home Assistant needed):

   ```sh
   python3 apple/hkls_apply.py --show-locks
   ```

   If it warns that the store could not be read, give Terminal (or the app it runs in) Full Disk Access in System Settings → Privacy & Security.

6. Add each lock with "Add lock": pick it from the list, or choose "Enter manually" (or skip step 5) and type its name in Apple Home. Then check its name in Home Assistant, which makes the entity ids, and optionally pick existing helpers to keep using. The last step, "Reachability check", asks which lock on the Thread network it is (see below); the match is chosen for you when the script sent the lock's device id, or when its model is the only one among the records no other lock uses. A record another lock uses is not offered, and "No reachability check" always is.

   The Apple-facing entities (`switch.hkls_…` and `light.hkls_…`) are exposed to no voice assistant: the integration sets that when it creates them. Otherwise, with "Expose new entities" on (Settings → Voice assistants), Home Assistant would expose them, and a voice command could write them: a status switch turned on shows an unlocked door as locked (see [Security](#security)). Keep them that way; Settings → Voice assistants → Expose shows what is exposed. Home Assistant does not expose a lock by default, as a security device; whether to expose the lock entity itself is up to you.

   The integration also creates them hidden. That keeps them off automatic dashboards and out of actions aimed at an area, a device or a label. A card or an action that names a hidden entity still works.

7. Restart Home Assistant (or reload the bridge) so HomeKit Bridge shares the new entities. Check that they appear in Apple Home. They land in the bridge's default room. Move them all into a room of their own, with nothing else in it (see [Security](#security)); that keeps the scenes in that room too.
8. On the Mac, run the script. It is a dry run unless given `--apply`, and every run sends the list of locks again:

   ```sh
   python3 apple/hkls_apply.py            # prints the plan and checks it with HomeClaw's dry run
   python3 apple/hkls_apply.py --apply    # creates what is missing and updates what differs
   ```

   It only ever touches scenes and rules whose name starts with `zz HKLS `. Those no longer wanted, after a lock is changed or removed, are listed with `-` and deleted only with `--apply --delete`. If HomeClaw shows a rule with no trigger, the script warns and carries on; HomeClaw on one Mac can miss the trigger of a rule the home hub still runs.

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

   **Updating from 0.1.0:** check your bridge first. The update hides the Apple-facing entities of an existing install, once (step 6). A bridge that includes them by glob or by entity id keeps sharing them. A bridge that shares whole domains stops sharing them at the restart: the accessories leave Apple Home and every lock goes unavailable. Add them to that bridge's filter (see the top of [Setting up](#setting-up)) before you update.

   The update also adds one Apple-facing dimmer for each lock that has its own command switches, `light.hkls_<door>_command_key` (see [Security](#security)). The globs cover it; with a bridge set up in the UI, pick it by hand and restart again. Move it to the room of the others.
2. On the Mac, download the script of the new version (see [Getting the Mac script](#getting-the-mac-script)), then run its dry run, then `--apply` (step 8). An update can change what the Apple side needs, and the script brings existing scenes and rules up to date in place, keeping their ids, as well as creating what is new. A scene updated in place keeps its "Show in Home View" setting.

   **Updating from 0.1.0:** this run gives each command rule its key conditions (two rules changed for each lock). Until then locking and unlocking from Home Assistant work as before, and the command switches are not yet protected by the key.
3. Reload the Home Assistant page with a hard refresh (Cmd-Shift-R or Ctrl-Shift-R), or restart the companion app. The browser keeps the integration's form text from before the update, so until then a new form step shows raw field names (such as `apple_lock`) and no title or description.

Adding a lock later is steps 5 to 9 again, plus picking its new entities in the bridge's options if the bridge was set up in the UI.

Changing a lock's name in Apple Home, or the helpers it adopts, in its "Reconfigure" step (on HomeKit Lock Sync's page under Settings → Devices & services) changes what the Apple side needs. Run the script afterwards. Rule and scene names hold the lock's name in Apple Home, so after a change of that name the script creates a new set and lists the old one as no longer wanted. The old rules keep running, and answer requests beside the new ones, until you delete them with `python3 apple/hkls_apply.py --apply --delete`. Then hide the new scenes (step 9). If you rename a lock in the Home app, change its name in "Reconfigure" too. The script finds a lock by its HomeClaw id when the integration has one, so until then it carries on with a note. A lock picked in "Add lock" has its id, and so does a lock entered by hand when the list of locks the script last sent has exactly one lock with exactly its name in Apple Home. Any other lock, including one added before 0.2.5, is found by name, and the script stops. Saving such a lock's "Reconfigure" step, after the script has sent the locks, stores its id.

A lock added before the reachability check existed gets it through its "Reconfigure" step: run the script once (step 5) so the device ids are sent, then reconfigure the lock and confirm the preselected lock on the Thread network. Each change reloads the entry.

## Removing a lock

1. In Home Assistant, delete the lock on HomeKit Lock Sync's page under Settings → Devices & services. Its entities go with it. Existing helpers it adopted are left as they are.
2. On the Mac, run the script's dry run: it lists the lock's scenes and rules as no longer wanted. Then delete them:

   ```sh
   python3 apple/hkls_apply.py --apply --delete
   ```

   Do this soon: until then the scenes `zz HKLS <lock> lock` and `… unlock` still lock and unlock the door when run.
3. Restart Home Assistant (or reload the bridge), so HomeKit Bridge drops the lock's accessories from Apple Home. With a bridge set up in the UI, also take the lock's `switch.hkls_…` and `light.hkls_…` entities out of its options.

## Uninstalling

Remove the Apple side first, while you still have the script at hand.

1. On the Mac, delete every `zz HKLS` scene and rule. This needs no Home Assistant and no token:

   ```sh
   python3 apple/hkls_apply.py --remove-all                    # lists what it would delete
   python3 apple/hkls_apply.py --remove-all --apply --delete   # deletes it
   ```

2. In Home Assistant, delete HomeKit Lock Sync on its page under Settings → Devices & services. Its entities go with it; adopted helpers are left as they are.
3. Take `switch.hkls_*` and `light.hkls_*` out of the bridge's filter (or the entities out of a UI bridge's options), and restart Home Assistant. The accessories leave Apple Home.
4. Uninstall it from its page in the Marketplace, then restart Home Assistant. Do step 2 first: deleting the entry also deletes what the integration keeps in Home Assistant's storage, and that takes its code. Installed by hand: delete `custom_components/homekit_lock_sync/` and restart.
5. Delete the long-lived access token in your Home Assistant profile under Security. On the Mac, delete the script's folder, and HomeClaw if nothing else uses it.

## Security

This integration adds ways to lock and unlock a door that Apple Home does not have on its own. Know them before you install it.

**How a door is moved.** For each lock, Home Assistant shares two ordinary switches with Apple Home, `switch.hkls_<door>_lock` and `switch.hkls_<door>_unlock`, shown there as "<Name> Lock action lock" and "<Name> Lock action unlock", and one dimmer, `light.hkls_<door>_command_key` ("<Name> Lock command key"). An Apple Home rule locks or unlocks the door when one of the switches turns on, but only while the key dimmer is on at one exact brightness, a different one for each command. Apple Home treats a lock as a secured accessory and a switch as an ordinary one, so the checks it applies to a lock do not apply to these switches; the key stands in for them.

**The key.** Only the lock entity in Home Assistant sets it: just before it turns a command switch on, until the command ends. A key written by anything else is put back at once, and a command switch turned on by anything else is turned off again with a warning in the log. So a tap on a switch's tile, a voice command or a scene that turns the switch on moves no door. The key does not cover:

- The scenes `zz HKLS <lock> lock` and `… unlock` (step 9). Running either moves the door.
- A scene or automation built to set the key's brightness and turn the switch on together. Apple Home's copy of the key is corrected within about half a second, so this does not happen by accident, and whoever can build it there is a resident who can unlock the lock itself.
- A lock that uses existing helpers for its commands. It has those helpers and your own automations in place of the switches and the rules, and no key: whatever turns a helper on moves the door.
- An install updated from 0.1.0, until the Mac script has been run again (see [Updating](#updating)).

**What has been tried.** In one home with three locks, with the key conditions in place: every lock and unlock from Home Assistant moved the door (14 of 14, each confirmed in 6 to 9 s). A tap on the unlock switch's tile, the key dragged to a value by hand, and the key set to the unlock value with the switch turned on 0.2 s later through HomeClaw each left the door locked. Not tried: Siri, and a scene built to set the key and the switch together.

**Who can unlock a door, in Home Assistant:**

- Any user, administrator or not, through the lock entity. Home Assistant lets every user control every entity.
- Any automation, script or dashboard that uses the lock entity. Turning the unlock switch on directly moves nothing.
- Whatever the lock entity is shared with outside Home Assistant: a voice assistant it is exposed to (step 6), or a bridge or integration that shares locks.

**Who can unlock a door, in Apple Home:**

- Every resident of the home, through the lock itself, as without this integration.
- Anyone who runs the scene `zz HKLS <lock> unlock` (step 9), and any automation or scene that includes it, also one another resident makes.
- **Siri: assume anyone who can speak to it can run that scene.** Apple says Siri unlocks a door only after the device is unlocked. Whether that holds for a scene that unlocks one has not been tested with this integration. So assume that anyone who can speak to a HomePod, hold an Apple TV remote or pick up a resident's locked iPhone can unlock the door by asking Siri for the scene by its name.
- A resident who builds a scene or automation that sets the key and turns the unlock switch on.
- A guest should not be among them: by Apple's documentation a guest gets only the doors, locks and security accessories chosen for them, not switches. This has not been tested either.
- For a lock with existing command helpers, which have no key: whatever turns the unlock helper on, as your own automations for it allow. Assume Siri turns a switch on from any device with no check.

**False states.** The other Apple-facing entities move no door, but whoever can write them can make Home Assistant show a state that is not true. A status switch turned on shows an unlocked door as locked until the lock next reports or is next asked (every 15 minutes by default). The request switches and the answer dimmers are harder to misuse: a request switch turned on by anything but the integration is turned off again with a warning, a brightness that is no answer value is ignored, and a state answer that differs from what a lock shows counts only once a second answer says the same. Two wrong answers in a row, each written while that lock is being asked, would still be taken.

**What you can do.** The key stops a command switch turned on by accident or by voice. The rest makes other accidents less likely.

- In Apple Home, put every Apple-facing accessory in a room of its own, with nothing else in it and a name nobody says, so a command for a real room does not reach them. Do not add them to scenes or automations of your own.
- Hide the `zz HKLS` scenes (step 9), and do not add the lock and unlock scenes to scenes or automations of your own.
- In Home Assistant, keep the Apple-facing entities hidden, exposed to no voice assistant (step 6), off your dashboards, and on no bridge or integration other than the one HomeKit Bridge that serves the home with the rules.
- In Apple Home, give "Add and Edit Accessories" only to residents you would trust with the door.
- If a HomePod or an Apple TV stands where people you would not hand a key can speak to it, find out what Siri does with the scene `zz HKLS <lock> unlock` in your home before relying on this integration.

## Limitations

- **Battery is banded.** Apple Home rules can only write fixed values, so the battery sensor reports the top of a ten-point band (a fresh battery reads 100), with the range in its `range` attribute.
- **State is polled, not only pushed.** Changes reach Home Assistant at once through Apple Home rules; on top of that, each lock's state is requested every 15 minutes (an option), starting 90 s after Home Assistant starts, to correct anything missed. Battery is requested every 6 hours (an option). A request changes what a lock or its battery sensor shows only once two answers in a row say the same, so such a change takes a second request, a few seconds later (15 s for battery). When a lock's changes keep arriving only through these requests, a repair says so (see [Troubleshooting](#troubleshooting)).
- **Without the reachability check, a dead lock looks alive.** The home hubs answer a state request from the state they hold, even for a lock with its batteries out. Only the ping over Thread notices a lock that has gone silent.
- **The reachability check needs one reply before it watches a lock, and a single lock cannot be told from the route.** A lock that has never answered a ping is never made unavailable by the check; a repair says so. A single lock that has answered and then stops goes unavailable whether the lock went silent or Home Assistant's route into Thread did (see [Reachability over Thread](#reachability-over-thread)).
- **A command starts 0.75 s late.** Home Assistant sets the lock's key first and turns the command switch on 0.75 s later, so that Apple Home has the key before the switch.
- **No retries.** A lock or unlock that is not confirmed within 20 s (an option) logs a warning and asks for the lock's state; it is not sent again, since a door moving late would be a surprise.
- **Locking a door shown locked shows `locking` for about 6 s.** The command is sent all the same, since what Home Assistant shows may be out of date, and the lock's state is requested; an answer that agrees ends it.
- **Jammed and unknown need the integration's own status switch.** A lock that adopts an existing status helper shows only locked and unlocked.
- **Scenes to hide by hand** (Setting up, step 9): 20 for the first lock with its own switches, and 6 for each further one, so 32 for three. HomeKit gives other apps no access to "Show in Home View".
- **Two locks with one name in Apple Home cannot both be added.** Rule and scene names are made from the lock's name in Apple Home, so the second is refused. Rename one of them in the Home app.
- **A changed rule trigger is not updated.** HomeClaw cannot change a rule's trigger in place. If an update ever changes one, the script stops, names the rule and gives the `homeclaw-cli automations delete <id>` command to run before running the script again.
- **Not known yet:** whether the requests cost lock battery (both intervals are options for that reason), and whether a lock or unlock sent by a rule triggers the Home app's lock notifications when nobody is home.
- **One lock model tested**: the Schlage Encode Plus. Other HomeKit locks should work, since everything goes through standard HomeKit characteristics, but none has been tried.

## Troubleshooting

Log lines are quoted as Home Assistant writes them; `<name>` is the lock's name in Home Assistant.

- **Every lock unavailable, and the link sensor (`binary_sensor.homekit_lock_sync_link`) off.** The log says "No lock has answered 2 state requests in a row; link down". Apple Home is not answering: HomeKit Bridge does not share the Apple-facing entities (see the box at the top of [Setting up](#setting-up)), the script has not been run with `--apply`, or no home hub is running rules. Check that the accessories are in Apple Home, run the script's dry run (it lists what is missing), and check in the Home app that a home hub is connected.
- **One lock unavailable, with its reachability sensor off.** The log says "<name>: no reply to a ping in 2 checks in a row; unreachable, so the lock is unavailable". The lock has gone off the Thread network (batteries, range), or, with a single lock, Home Assistant's route into Thread is down (see [Reachability over Thread](#reachability-over-thread)). It comes back at the first reply.
- **One lock unavailable, with its reachability sensor on or not there.** The log says "<name>: 2 state requests in a row not answered; unavailable". That lock's rules are missing or out of date, usually because the script has not been run since the lock was added or changed. Run the dry run, then `--apply`.
- **A repair "<name> Lock's changes are arriving late", and `binary_sensor.<door>_lock_reports_late` on.** The log says "<name>: its last 3 changes reached Home Assistant only through state requests, not as reports from Apple Home; a home hub may have stopped getting the lock's notifications". The Apple Home rules that report each change run on the home hub, and that hub has stopped getting the lock's notifications. The state requests still correct the lock, up to one state interval (15 minutes) late, and the Home app shows an old state while it is open, and the new one only when it is opened again. Restart the home hub shown as Connected in the Home app (Home Settings → Home Hubs & Bridges; it is the preferred hub, if one is set), then lock or unlock the door to check. If that does not help, restart the other home hubs one at a time. Taking the lock's batteries out may not help. The repair goes and the sensor turns off at the next change that arrives as a report ("<name>: a change arrived as a report again"). A change missed while Home Assistant was not running, while the link was down, or while the lock was unavailable or unreachable is not counted. The count is kept across restarts.
- **A repair "<name> Lock has never answered a ping".** Home Assistant has no route into the Thread network, or does not see the lock's record. See [Reachability over Thread](#reachability-over-thread), or choose "No reachability check" in the lock's "Reconfigure" step.
- **A reachability sensor unavailable.** No ping could be sent ("No ping could be sent to …" or "No ICMP socket can be opened …" in the log), no record with the lock's device id has been seen yet, so there is no address to ping, or no lock answered and the route is blamed ("None of the … locks answered a ping; Home Assistant's route to Thread may be down"). See the requirements under [Reachability over Thread](#reachability-over-thread).
- **Lock or unlock ends with "<name>: lock not confirmed within 20 s; asking for its state"** (or `unlock`). The door did not move, or its report did not come back. Usually the command rule is missing (the script not run since the lock was added or the integration updated), or the lock's key dimmer `light.hkls_<door>_command_key` is not shared (with a bridge set up in the UI, it has to be picked by hand).
- **The script stops with `no switch accessory with serial number "switch.hkls_…"`** (or `no lightbulb accessory … "light.hkls_…"`). That entity is not shared through HomeKit Bridge, or the bridge has not been restarted since the lock was added.
- **The script stops with `no lock accessory named "…"`.** The lock's name in Apple Home differs from the one the integration has, for example after a rename in the Home app, and the integration has no HomeClaw id for the lock (it was added before 0.2.5, or entered by hand when the list of locks the script sent did not have exactly one lock of that name). Change the name in the lock's "Reconfigure" step; saving it also stores the id.
- **The script stops with `2 lock accessories named "…"`.** Two locks in Apple Home have that name, and the integration has no HomeClaw id for the lock. Rename one of them in the Home app, or remove the lock and add it again by picking it in "Add lock", which stores its id.
- **The script stops with "Home Assistant refused the token".** The token is wrong, or its user is not an administrator (step 5).
- **"Add lock" offers no list, only the form.** The script has not sent the locks, or every lock it sent is added already. Run step 5.

To be told when a lock's changes start arriving late, an automation like this sends a notification. List each lock's sensor, `<door>` being the key in the lock's entity ids. With `from: "off"` it does not fire again when the integration reloads while a lock is late:

```yaml
automation:
  - alias: "Lock changes arriving late"
    triggers:
      - trigger: state
        entity_id:
          - binary_sensor.<door>_lock_reports_late
          - binary_sensor.<door>_lock_reports_late
        from: "off"
        to: "on"
    actions:
      - action: notify.notify
        data:
          title: "{{ trigger.to_state.name }}"
          message: >-
            Its changes reach Home Assistant only through state requests. Restart the
            home hub shown as Connected in the Home app.
```

To report a problem, open an issue and attach the integration's diagnostics: in Settings → Devices & services → HomeKit Lock Sync, the entry's ⋮ menu, Download diagnostics. The file names no lock, room or home: locks are "lock 1", "lock 2" in the order they were added, and device ids, addresses and rooms are redacted. Home Assistant adds its own version, time zone and the custom integrations installed.

For more detail in the log, add this to `configuration.yaml` (under an existing `logger:` section's `logs:`, if there is one) and restart Home Assistant. `info` adds each missed request and each lock that answers again; `debug` also each request and answer.

```yaml
logger:
  logs:
    custom_components.homekit_lock_sync: debug
```

## Development

For changing the integration or the script. Nothing here is needed to use it.

### Tests

The integration tests run a real Home Assistant core in-process and fail on any logged error. They use the `pytest-homeassistant` package pinned to Home Assistant 2026.11.3, since `pytest-homeassistant-custom-component` had no release for 2026.11 when this was written. No test touches a real home: Apple Home, HomeClaw, zeroconf and the pings are all faked.

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r tests/requirements_test.txt
.venv/bin/python -m pytest tests
.venv/bin/ruff check custom_components tests apple
```

CI runs these on every push and pull request. The Mac script must also run on Python 3.9, the version macOS ships, so CI runs its tests that need nothing from the integration (`tests/test_apple_script.py`) on 3.9 too:

```sh
/usr/bin/python3 -m venv .venv39
.venv39/bin/pip install -r tests/requirements_script.txt
.venv39/bin/python -m pytest --noconftest tests/test_apple_script.py
```

### Releasing

Users get releases: the Marketplace offers the newest GitHub release, not the default branch. The Mac script is not installed by the Marketplace; users download it with the release (see [Getting the Mac script](#getting-the-mac-script)), so a change to the script needs a release too.

1. A commit of its own, "Version x.y.z", that changes only `version` in `custom_components/homekit_lock_sync/manifest.json` and the version in the status line at the top of this README.
2. A plain tag `x.y.z` (no `v`) on that commit, pushed.
3. A GitHub release from that tag, titled `x.y.z`, with notes that say what changed for users and anything they must do, such as running the Mac script again.

## License

MIT. See [LICENSE](LICENSE).
