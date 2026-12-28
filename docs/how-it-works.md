# How HomeKit Lock Sync works

For anyone debugging the integration or changing it. Setting up is in the [README](../README.md).

## The idea

The lock is paired to Apple Home and stays there. Home Assistant cannot talk to it directly, and Apple Home cannot call Home Assistant. What both can do is read and write accessories that Home Assistant shares through HomeKit Bridge. So:

- Home Assistant **asks** by turning on a switch that Apple Home sees.
- An Apple Home rule fires on that switch and **answers** by writing a fixed value back to a Home Assistant entity.
- Apple Home rules also **report** lock changes as they happen, and **carry out** lock and unlock commands.

An Apple Home rule can only write fixed values, so every answer is one of a few known values: switches on or off, or a dimmer set to a fixed brightness.

## Terms

- **Apple-facing entity**: an entity that exists only to be shared through HomeKit Bridge. Its entity id starts with `hkls_`, so one glob in the bridge's filter covers every lock.
- **Request**: Home Assistant turns one lock's request switch on to ask for that lock's state or battery.
- **Answer**: an Apple Home rule writes a fixed brightness to a shared dimmer. Home Assistant knows which lock it asked, so one dimmer serves every lock.
- **Band**: a ten-point battery range, carried as a dimmer brightness.

## Entities

Per lock, with `<door>` the key made from the lock's name when it is added (it cannot be changed later):

| Entity | Purpose |
|---|---|
| `lock.<door>_lock` | The lock. |
| `sensor.<door>_lock_battery` | Battery percent, the top of its band, with the range in the `range` attribute. |
| `binary_sensor.<door>_lock_reachable` | Whether the lock answers pings over Thread. Only with a reachability check. |
| `binary_sensor.<door>_lock_reports_late` | On while the lock's last 3 changes or more reached Home Assistant only through state requests (see [Missed reports](#missed-reports)). |
| `switch.hkls_<door>_status` | Apple-facing. Apple sets it on when locked. |
| `switch.hkls_<door>_jammed`, `switch.hkls_<door>_unknown` | Apple-facing. Apple sets one on when the lock reports jammed or unknown. |
| `switch.hkls_<door>_lock`, `switch.hkls_<door>_unlock` | Apple-facing. Home Assistant turns one on to command the lock. |
| `light.hkls_<door>_command_key` | Apple-facing dimmer. Home Assistant holds it at the command's brightness while it sends a command; the command rules check it. Not for a lock with both commands adopted. |
| `switch.hkls_<door>_state_request`, `switch.hkls_<door>_battery_request` | Apple-facing. Home Assistant turns one on to ask. |

Shared by all locks:

| Entity | Purpose |
|---|---|
| `light.hkls_state_answer` | Apple-facing dimmer. Apple writes the lock state as a brightness. |
| `light.hkls_battery_answer` | Apple-facing dimmer. Apple writes the battery band. |
| `binary_sensor.homekit_lock_sync_link` | On while requests are being answered. |
| `sensor.homekit_lock_sync_last_sync` | Time of the last answered request. |

The Apple-facing entities have plain friendly names ("Front Door Lock status"), because that is the name Apple Home shows. They have no entity category. They are created hidden, and those of an install from 0.1.0 are hidden once, at the update; a later choice to show one is kept. Hidden keeps them off automatic dashboards and out of area, device and label targets. HomeKit Bridge shares a hidden entity only when its filter includes it by entity id or by glob, not by domain alone. When first created, each is set not exposed to any voice assistant (Assist, and Alexa and Google through Home Assistant Cloud): switches and lights are otherwise exposed by default when an assistant has "Expose new entities" on, and a voice command could then write them (a status switch turned on shows an unlocked door as locked). This is done once, so a later choice to expose one is kept. Each lock is a config subentry of one config entry, which holds the shared options.

### Adopting existing helpers

A lock can adopt existing `input_boolean` or `switch` entities for its status, lock and unlock instead of the integration's own switches (`points.py` hides which kind it is). This exists for setups that already have Home-app automations driving such helpers. A lock with an adopted status cannot show jammed or unknown, since one on/off value cannot carry four states.

When a lock adopts a helper, the integration's own switches it no longer has (and its key dimmer, once both commands are adopted) are removed from the entity registry, so none is left behind as no longer provided. Dropping the helper later makes them again. Home Assistant keeps a removed entity's registry settings and gives them back (a rename, its area and labels, whether it is hidden or disabled); it is set not exposed to any voice assistant again, as a new one is.

## A request

`hub.py` runs one request at a time, for state and battery alike:

1. Reset the answer dimmer: set it to brightness 3 of 255 (1 %), then off. HomeKit Bridge keeps a light's last brightness while it is off, so turning it off alone would leave the previous answer in Apple's copy; at 1 %, which no answer uses, every answer is a change.
2. Start the answer timeout (30 s by default), then turn the lock's request switch on.
3. The first answer value written to the answer dimmer is the answer, credited to the lock that was asked. A brightness that is no answer value is ignored with a warning, and the request keeps waiting.
4. Turn the request switch off, wait 2 s, take the next request. After a battery answer the next battery request waits 15 s; state requests go ahead of it.

With no answer before the timeout, the lock gets a miss, and the poller waits a further 30 s so a late answer is not credited to the next lock. A brightness written while nothing is asked is ignored with a warning.

State requests go to every lock 90 s after Home Assistant starts (the home hubs need time to reconnect to the bridge), then every state interval (15 min by default), for one lock when a command to it starts with its target state already shown, and after a command to it times out without reaching its target. Battery requests follow each lock's first state answer, then every battery interval (6 h by default).

State answers, as dimmer brightness:

| Lock state | Answer | Status, jammed, unknown switches |
|---|---|---|
| locked | 100 | on, off, off |
| unknown | 75 | off, off, on |
| unlocked | 50 | off, off, off |
| jammed | 25 | off, on, off |

Battery answers are the band's top: 10, 20, … 100, where 100 means above 90 and 10 means 10 or below. Brightness is converted between percent and 0–255 on the way (25 % arrives as 64 of 255), and the percent it converts back to must be exactly an answer value.

### Crediting an answer

Nothing in an answer says which lock it is for; it is credited to the lock being asked when it arrives. That can be the wrong lock: an answer that comes after its timeout and the quiet wait, a second answer from a leftover rule set (after a rename, until the script has run with `--delete`), the answer to a request switch that something else turned on, or an answer value written by something else (100 % is "locked" and also the top of the dimmer's slider). An answer can also be right for its lock and stale: read before the door was moved, arriving after the report of the move.

So a state answer changes what a lock shows only when a second one agrees (`synced_lock.py`):

- An answer that says what the lock shows is taken.
- An answer that differs is kept and changes nothing. The lock is asked again after the 2 s pause, ahead of the queue, and the answer is taken when the next one says the same. A state the reports missed is therefore corrected by the second request, a few seconds into the round.
- An answer that arrives while a report is settling is not judged; the lock is asked again.
- A report in between settles what the lock shows, and the kept answer is dropped.
- The lock is asked again at once at most three times in a row. After that a warning is logged and it waits for the next round.
- If the second request is missed, the lock is asked again after the 30 s quiet wait, not at the next round. A second miss makes it unavailable, so a state that one answer has contradicted is shown for about 90 s at most. The kept answer stays: when the lock answers again and says the same, that is taken at once.
- A differing answer counts for the link and the last sync time, but does not end a run of misses until it is taken, so a lock that was unavailable does not come back showing its old state.

A request switch turned on by anything but the poller is turned off again, with a warning, and nothing is asked. Unlike a command rule, a request rule has no key: if the home hub saw the switch on, it answers all the same. That answer is dropped when nothing is asked and otherwise credited to the lock being asked, where the rule above applies.

Battery answers follow the same rule, with these differences:

- A lock can answer twice, a few seconds apart; most likely its level is near the edge of a band and moves between two of its rules being checked. If the next lock were asked 2 s after the first answer, the second one could be credited to that lock and its own answer to the one after, so that two locks show each other's battery. That is what the 15 s wait is for: a second answer then finds nothing asked and is ignored with a warning.
- An answer that differs from what the sensor shows, a new lock's first one included, is taken when the next one, asked for after those 15 s, says the same.
- The lock is asked again at most three times in a row. After that, or when the second request is missed, the kept answer is dropped and the sensor keeps what it showed until the next battery interval.

## Availability

- **The link** is unknown until the first answer, goes off when every lock has missed two state requests in a row, and comes back with one answer.
- **A lock** goes unavailable when the link is down, when it has missed two state requests in a row while another lock answered, or when its reachability check finds it unreachable, which it can only do for a lock that has answered a ping before.
- **A battery sensor** goes unavailable after three battery intervals in which no answer was taken.

A missed request rarely means a dead lock: the home hubs answer from the state they hold, even for a lock with its batteries out, and even after Apple Home has marked it unreachable. The misses catch a home hub that has stopped running rules. The ping catches a lock that has gone off the Thread network.

## Reachability over Thread

`reachability.py`. Each lock advertises a `_hap._udp` mDNS record through the Thread border routers, with its HomeKit device id in `id=` and its category in `ci=` (6 for a door lock). Home Assistant's own zeroconf always browses `_hap._udp`, so its cache holds these records. The address changes (both prefix and host part can change when border routers change), so before each check the integration looks the record up by device id and pings its first address that is not link-local.

The device id is not visible through Apple's HomeKit API. The Mac script reads it from a copy of Apple's own HomeKit store on the Mac (`~/Library/HomeKit/core.sqlite`, table `ZMKFACCESSORY`), joining on the lock's name and category within the home, and sends it to Home Assistant with the list of locks. "Add lock" then preselects the matching record.

The ping uses icmplib, as Home Assistant's own Ping integration does, but with a longer wait: a lock on Thread wakes to poll its parent every 2.5 s or so, and a reply can take that long. Checks run every 5 minutes, up to 3 pings of 5 s each, stopping at the first reply. Two failed checks in a row make the lock unreachable.

A check ends in one of four results, and only two of them say anything about the lock:

| Result | Meaning | Counted |
|---|---|---|
| reply | The lock answered. | Yes: the lock is reachable. |
| no reply | At least one ping was sent and none was answered. | Yes, as a failed check, with the two exceptions below. |
| not sent | No ping could be sent. icmplib does not raise for that; it reports no packet sent. | No. The sensor is unavailable, with one warning. |
| no address | No record with the lock's device id, and no address known from before. | No. The sensor is unavailable. |

The rule behind this: a failed check counts against a lock only when there is reason to think the fault is the lock's, and without that the lock keeps the conclusion it had. The two exceptions for "no reply":

- **A lock that has never answered a ping** is not made unreachable. No route from Home Assistant to it has ever been seen to work, and seeing its record over mDNS does not show one. Its sensor stays unknown and `failed_checks` still counts. After two rounds without a reply the integration logs one warning and raises a repair issue (`never_replied`), which it removes at the first reply and when the entry unloads.
- **The route is blamed** when no lock answers in a round and two or more of the locks that failed were reachable until then. Their failures do not count and every reachability sensor goes unavailable. A lock that has never answered, or that is already unreachable, fails every round anyway and is no witness; without this, one dead lock would keep a second one from ever being caught. A home with one reachable lock therefore has no witness, and its failures count.

What is kept: each lock's instance name, last address, whether it has ever replied and whether it is unreachable, in Home Assistant's storage (`.storage/homekit_lock_sync.reachability`, by subentry id). It is read before the entities are added, so an unreachable lock is unavailable from the first moment after a restart or reload, and a lock whose record has left the network is still pinged at its last address. It is written only when one of those values changes, never in steady running, and it is ignored for a lock whose device id has changed. It is not kept in the subentry's data, because the entry's update listener reloads the entry on any change to it.

## Commands

A lock command reports `locking` (or `unlocking`), sets the lock's key dimmer to the command's brightness (37 % for lock, 73 % for unlock) and starts a 20 s timeout. 0.75 s later it turns the command switch on. An Apple Home rule on that switch, with the conditions that the key is on and at that brightness, runs a scene that sets the lock's target state. When the status report reaches the target, the command ends: the key is cleared (1 %, then off, as an answer dimmer is reset) and the switch goes off. On timeout the same happens; unless the lock then shows the target state, a warning is logged and the lock's state is requested. A jam ends a command at once. A new command replaces a pending one: the key changes to its value and the 0.75 s starts again, so a command replaced in that time never turns its switch on. Commands are never retried.

A command whose target state the lock already shows (locking a door shown locked) changes nothing on the Apple side, so no report comes. It is sent all the same, since what the lock shows may be stale, and the lock's state is requested at once. An answer that agrees ends the command, but not sooner than 6 s after it began: ending clears the key and turns the switch off, and the home hub must have had both first. An answer that differs counts only once a second one says the same; the command then waits for the door's report or the timeout like any other, so a door shown locked that was unlocked and did not move ends in the usual warning. This applies only when no other command is pending: a command that replaces another waits for its report or its timeout, since the first may have moved the door already.

The 0.75 s is there because HomeKit Bridge sends changes to a controller in batches, at most 0.5 s after the first change, with only the last value of each characteristic (HAP-python's `EVENT_COALESCE_TIME_WINDOW`). After 0.75 s the key has gone out in an earlier batch than the switch.

Only `synced_lock.py` sets the key, so a command switch turned on by anything else meets a rule whose conditions fail:

- Whatever is written to the key from outside (on, off or a brightness) is answered by writing 1 % and then what the key should be: off at rest, the held value during a command. HomeKit Bridge keeps a value a controller wrote until Home Assistant writes a state that differs, hence the 1 % in between. Inside Home Assistant this takes about 10 ms; Apple's copy follows with the next batch.
- One of the lock's own command switches turned on by anything but the lock is turned off again, with a warning, and no command starts.
- The key is cleared when the entry loads and before it unloads, so a command pending at a reload leaves nothing set.
- At rest Apple's copy of the brightness is 1 % after a clear and 100 % after a restart (what HomeKit Bridge gives a light it has only seen off). Neither is a key value, and the rule also needs the key on.

Tried in one home (three locks, Home Assistant 2026.11.3): the hub had the key in time for 14 commands of 14, and the status came back 4.7 to 6.7 s after the switch turned on. A write to the key from outside was put back within 2 ms. What the trial could not show is whether a command switch turned on from outside reaches the home hub at all: Home Assistant turns it off about 1 ms later, and the batch then carries only "off". So a door that stays locked after such a tap may mean the rule's conditions failed or the rule never fired.

An adopted command helper has no rule from the script and no key: it is turned on at once, and a helper turned on by something else is followed as a command. A lock with both commands adopted has no key dimmer.

## Reports and settling

When a lock changes, an Apple Home rule on the lock's current state runs a scene that writes the status, jammed and unknown switches together. Apple writes them one at a time, in no promised order, so in between they can say something that is neither the old state nor the new one (jammed to locked can pass through unlocked). A lock with its own status therefore shows a change from Apple only once its three switches have been quiet for 1 s. Changes Home Assistant makes itself (a state answer, a restore at start) set all three before writing the lock once.

At start, the switches are restored from Home Assistant's restore cache before any entity is added, so the lock never shows `unknown` for a moment at a restart or reload.

### Missed reports

The report rules run on the home hub. A hub can stop getting a lock's notifications while it still answers requests: the Home app then shows an old state while it is open, and Home Assistant learns of each change only from the next state request. Nothing else shows it, so `synced_lock.py` counts:

- **A correction** is a state answer the lock takes (after the second answer that agrees) that changes what it shows. The change's report never came. A lock that showed no state (a new one, or an adopted status helper that is unavailable or gone) had no report to miss, so that answer is no correction. A command whose report never arrives ends in a state request at its timeout, and the correction that follows counts too.
- **A report** is Apple writing the switches (or an adopted status helper) so that what the lock shows changes, once they have settled. Switches that settle back to what the lock showed are no report, and neither is an adopted helper that turns unavailable or comes back. For an adopted status helper, the integration notes the value a state answer writes to it, and the helper's change to that value is the integration's own write, not a report; a write that fails drops the note.
- **The run** is the number of corrections since the last report. A report sets it back to 0 and is the lock's last report. An answer that agrees with what the lock shows changes neither.

Reports can also be lost for reasons that are no hub fault, so the next correction after each of these is not counted: the start of the entry (Home Assistant not running, or a reload), the link going down, the lock missing two state requests in a row, and the reachability check finding the lock unreachable. One mark on the lock covers all four; the next answer the lock takes clears it, except while the lock is unreachable, when a home hub answers from the state it holds.

At a run of 3 (`MISSED_REPORTS_WARN`), the integration logs one warning, raises a repair issue (`reports_missed`) and turns `binary_sensor.<door>_lock_reports_late` on. Further corrections add nothing to the log. The next report logs one `info` line, deletes the issue and turns the sensor off. The lock itself stays available and shows what the answers say; the sensor and the repair only report. In nine days of three locks, healthy ones missed at most two reports in a row, and a hub that had stopped would have been caught at its third missed change. A lock that does not change gives no evidence, so the warning comes at the third missed change however long that takes.

Each lock's run and last report are kept in Home Assistant's storage (`.storage/homekit_lock_sync.reports`, by subentry id), apart from the reachability storage, since a lock with no reachability check has no record there. It is read before the entities are added, so the sensor is right from the first moment after a restart or reload, and a lock still at 3 or more raises its repair again then, without a second warning. A restart neither adds to the run nor clears it. It is written only when a run or a last report changes; a removed lock's record goes at the next write, and the storage goes with the entry. Repair issues here are not persistent, so the issue is deleted when the entry unloads and raised again when it loads.

## The Apple side

The integration's `homekit_lock_sync.apple_rules` action returns the scenes and rules the configured locks need, as JSON. It is the single source of that list; the Mac script reads it over Home Assistant's REST API and applies it with HomeClaw. Every name starts with `zz HKLS ` (it sorts last, is easy to find, is meant to keep Siri from matching a scene by accident (not tested), and is how the script knows what it owns).

Every rule made outside the Home app needs a visible scene for its action: the hidden, rule-owned action sets the Home app uses need a private entitlement only Apple's Home app has. So answers go to shared dimmers, and the answer scenes are shared by all locks.

Shared scenes: `zz HKLS locked`, `zz HKLS unlocked`, `zz HKLS battery 10` to `zz HKLS battery 100`, and `zz HKLS jammed` and `zz HKLS unknown` when any lock has its own status.

Per lock with its own status (20 rules, 6 scenes):

- `zz HKLS <lock> locked`, `… unlocked`, `… jammed`, `… unknown`: on the state request, with a condition on the lock's current state, each linked to its shared answer scene. Exactly one matches.
- `zz HKLS <lock> battery 10` to `… battery 100`: on the battery request, with a battery-range condition.
- `zz HKLS <lock> reports locked`, `… unlocked`, `… jammed`, `… unknown`: on the lock's current state, each linked to the lock's scene `zz HKLS <lock> status on`, `… status off`, `… status jammed` or `… status unknown`, which write the three switches.
- `zz HKLS <lock> lock command` and `… unlock command`: on the command switch, with two conditions on the lock's key dimmer (on, and brightness 37 for lock or 73 for unlock; see [Commands](#commands)), linked to the scenes `zz HKLS <lock> lock` and `… unlock`, which set the lock's target state. Running either scene moves the door, with no condition.

A lock with an adopted status has only the two state rules (`== locked` and `!= locked`) and the ten battery rules; its existing Home-app automations do the rest.

Bridged accessories are found by their HomeKit serial number, which HomeKit Bridge sets to the entity id, so a duplicate name or a rename in the Home app does not matter. The lock itself is found by its HomeClaw id when the integration has stored one, and otherwise, or when the id is not in the home, by its name in Apple Home and its category, since a lock and a contact sensor can share a name. Accessories a Home Assistant bridge shares are left out there, since a bridge that includes the `lock` domain shares the integration's own lock entity back to Apple Home under the lock's name.

The script is a dry run unless given `--apply`. It creates what is missing, brings existing scenes and rules up to date in place (keeping their ids), deletes prefixed items no longer wanted only with `--apply --delete`, never touches anything without the prefix, and afterwards checks that everything without the prefix is unchanged.

## HomeClaw notes

Things found while building the script, for anyone changing it:

- Triggers are on one explicit value only; ranges go in conditions (`<`, `<=`, `>`, `>=`, joined with AND).
- When creating, the lock states `jammed` and `unknown` must be given as `2` and `3`; HomeClaw's parser knows only `locked` and `unlocked` by name. Values read back in more than one form (`"0"` for false, words for triggers), so the script compares everything in HomeKit's numbers.
- `automations delete <id>` removes only the rule; the scene stays and needs `delete-scene`.
- `update-scene -`, `automations edit` and `automations rewire` change items in place and keep their ids. `update-scene` keeps a scene's "Show in Home View" setting. A trigger cannot be changed in place.
- `import-scene` returns no id, so the script finds a new scene's id by listing.
- `get <id>` reads live and fails as a whole if one characteristic read fails; `get --no-refresh` returns cached values, and shows the serial number as `--` until the accessory has been read live once.
- HomeClaw on one Mac can show a rule with no trigger (`"events": []`) that the home hub still runs. The script warns about such a rule and carries on. Deleting the rule and running the script again restores it.
- The App Store build is sandboxed, so JSON goes on stdin, not as a file path.
- A condition on a bridged light's `power` and `brightness` (`==`) is accepted, and `automations edit` adds conditions to a rule that had none.

HomeClaw's source: https://github.com/omarshahine/HomeClaw (`HomeKitManager.swift` for automations, `CharacteristicMapper.swift` for property names).
