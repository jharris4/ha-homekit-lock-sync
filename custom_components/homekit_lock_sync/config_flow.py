"""Config flow: one entry with the shared settings, one subentry per lock."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.util import dt as dt_util, slugify

from .apple_locks import AppleLock, AppleLocks, async_get_apple_locks
from .const import (
    CONF_ANSWER_TIMEOUT,
    CONF_APPLE_NAME,
    CONF_BATTERY_INTERVAL,
    CONF_COMMAND_TIMEOUT,
    CONF_DEVICE_ID,
    CONF_HOMECLAW_ID,
    CONF_KEY,
    CONF_LOCK_ENTITY,
    CONF_NAME,
    CONF_PING_COUNT,
    CONF_PING_TIMEOUT,
    CONF_REACH_INTERVAL,
    CONF_STATE_INTERVAL,
    CONF_STATUS_ENTITY,
    CONF_UNLOCK_ENTITY,
    DEFAULT_ANSWER_TIMEOUT,
    DEFAULT_BATTERY_INTERVAL,
    DEFAULT_COMMAND_TIMEOUT,
    DEFAULT_PING_COUNT,
    DEFAULT_PING_TIMEOUT,
    DEFAULT_REACH_INTERVAL,
    DEFAULT_STATE_INTERVAL,
    DOMAIN,
    ENTITY_PREFIX,
    SUBENTRY_LOCK,
)
from .reachability import HapRecord, async_lock_records

DEFAULT_OPTIONS = {
    CONF_STATE_INTERVAL: DEFAULT_STATE_INTERVAL,
    CONF_BATTERY_INTERVAL: DEFAULT_BATTERY_INTERVAL,
    CONF_COMMAND_TIMEOUT: DEFAULT_COMMAND_TIMEOUT,
    CONF_ANSWER_TIMEOUT: DEFAULT_ANSWER_TIMEOUT,
    CONF_REACH_INTERVAL: DEFAULT_REACH_INTERVAL,
    CONF_PING_TIMEOUT: DEFAULT_PING_TIMEOUT,
    CONF_PING_COUNT: DEFAULT_PING_COUNT,
}

ADOPTABLE = EntitySelector(EntitySelectorConfig(domain=["input_boolean", "switch"]))
ADOPTED_KEYS = (CONF_STATUS_ENTITY, CONF_LOCK_ENTITY, CONF_UNLOCK_ENTITY)

# The lock picker's field, and its choice for the empty form.
CONF_APPLE_LOCK = "apple_lock"
MANUAL = "manual"
# The reachability field's choice for a lock without a check.
NO_CHECK = "none"


def _number(minimum: int, maximum: int, unit: str | None = None) -> NumberSelector:
    config = NumberSelectorConfig(min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX)
    if unit is not None:
        config["unit_of_measurement"] = unit
    return NumberSelector(config)


class HomeKitSyncConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the single HomeKit Lock Sync entry."""

    VERSION = 1
    MINOR_VERSION = 2

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="HomeKit Lock Sync", data={}, options=dict(DEFAULT_OPTIONS)
            )
        return self.async_show_form(step_id="user")

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return HomeKitSyncOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_LOCK: LockSubentryFlow}


class HomeKitSyncOptionsFlow(OptionsFlow):
    """Request intervals and timeouts."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={key: int(value) for key, value in user_input.items()}
            )
        options = {**DEFAULT_OPTIONS, **self.config_entry.options}
        schema = vol.Schema(
            {
                vol.Required(CONF_STATE_INTERVAL): _number(1, 1440, "min"),
                vol.Required(CONF_BATTERY_INTERVAL): _number(1, 168, "h"),
                vol.Required(CONF_COMMAND_TIMEOUT): _number(5, 300, "s"),
                vol.Required(CONF_ANSWER_TIMEOUT): _number(5, 300, "s"),
                vol.Required(CONF_REACH_INTERVAL): _number(0, 60, "min"),
                vol.Required(CONF_PING_TIMEOUT): _number(1, 30, "s"),
                vol.Required(CONF_PING_COUNT): _number(1, 10),
            }
        )
        return self.async_show_form(
            step_id="init", data_schema=self.add_suggested_values_to_schema(schema, options)
        )


def _adopted_errors(user_input: dict[str, Any]) -> dict[str, str]:
    """An adopted entity must not be one of this integration's own switches, and the
    three pickers must not name the same entity twice."""
    errors: dict[str, str] = {}
    seen: set[str] = set()
    for key in ADOPTED_KEYS:
        if not (entity_id := user_input.get(key)):
            continue
        if entity_id.split(".", 1)[1].startswith(ENTITY_PREFIX):
            errors[key] = "own_entity"
        elif entity_id in seen:
            errors[key] = "same_entity"
        seen.add(entity_id)
    return errors


def _apple_name_error(apple_name: str, entry: ConfigEntry, own: str | None = None) -> str | None:
    """An Apple name must be given and belong to one lock, compared ignoring case. own
    is the subentry id of the lock being changed, which is not compared with itself."""
    if not apple_name:
        return "apple_name_empty"
    if any(
        subentry_id != own
        and sub.data.get(CONF_APPLE_NAME, "").casefold() == apple_name.casefold()
        for subentry_id, sub in entry.subentries.items()
    ):
        return "apple_name_taken"
    return None


def homeclaw_id_for(
    apple_name: str, apple_locks: AppleLocks, keep: AppleLock | str | None = None
) -> str | None:
    """The HomeClaw id to store for a lock with this Apple name. keep is the lock picked
    in "Add lock", kept while the Apple name is still its name; or the id the lock stored
    before "Reconfigure" with the same Apple name, kept while the Apple list has it or is
    empty. Otherwise the id of the one lock in the Apple list with exactly this name;
    else none."""
    if isinstance(keep, AppleLock):
        if keep.name == apple_name:
            return keep.id
    elif keep and (not apple_locks.locks or apple_locks.by_id(keep) is not None):
        return keep
    found = apple_locks.by_name(apple_name)
    return found.id if found is not None else None


def suggested_name(apple_name: str) -> str:
    """The Home Assistant name for a lock with this Apple name. A trailing "Lock" is
    dropped, since the lock entity adds one ("Front Door" gives "Front Door Lock")."""
    words = apple_name.split()
    if len(words) > 1 and words[-1].casefold() == "lock":
        words = words[:-1]
    return " ".join(words)


def taken_device_ids(entry: ConfigEntry, own: str | None = None) -> dict[str, str]:
    """The device ids the other locks store, with the name of the lock that has each.
    own is the subentry id of the lock being changed, which is not another lock."""
    return {
        device_id: sub.data[CONF_NAME]
        for subentry_id, sub in entry.subentries.items()
        if subentry_id != own and (device_id := sub.data.get(CONF_DEVICE_ID))
    }


def user_of(device_id: str | None, taken: dict[str, str]) -> str | None:
    """The name of the other lock that stores this device id, ignoring case; else none."""
    if not device_id or device_id == NO_CHECK:
        return None
    return next(
        (name for other, name in taken.items() if other.casefold() == device_id.casefold()),
        None,
    )


def free_records(
    records: list[HapRecord], taken: dict[str, str], own: str | None = None
) -> list[HapRecord]:
    """The records no other lock uses. A lock's own stored device id stays, even when
    another lock has it too."""
    return [
        record
        for record in records
        if (own and record.has_id(own)) or not any(record.has_id(other) for other in taken)
    ]


def preselected_device_id(
    records: list[HapRecord],
    apple_lock: AppleLock | None,
    stored: str | None = None,
    taken: dict[str, str] | None = None,
) -> str | None:
    """The record the reachability field starts on, from records no other lock uses:
    the stored device id; else the Apple lock's device id, if a record has it; else the
    only record of the Apple lock's model; else none, and the user chooses. An Apple
    lock's device id that another lock has chooses nothing."""
    if stored:
        for record in records:
            if record.has_id(stored):
                return record.device_id
        return stored
    if apple_lock is None:
        return None
    if apple_lock.device_id:
        if user_of(apple_lock.device_id, taken or {}):
            return None
        for record in records:
            if record.has_id(apple_lock.device_id):
                return record.device_id
    if apple_lock.model:
        same_model = [record for record in records if record.model == apple_lock.model]
        if len(same_model) == 1:
            return same_model[0].device_id
    return None


def reachability_selector(records: list[HapRecord], stored: str | None = None) -> SelectSelector:
    """The door locks' records Home Assistant sees, a stored device id (or in "Add
    lock" the one the Mac script sent) not seen now, and "No reachability check"."""
    options = [SelectOptionDict(value=record.device_id, label=record.label) for record in records]
    if stored and not any(record.has_id(stored) for record in records):
        options.append(SelectOptionDict(value=stored, label=f"{stored} · not seen now"))
    options.append(SelectOptionDict(value=NO_CHECK, label="No reachability check"))
    return SelectSelector(
        SelectSelectorConfig(
            options=options, mode=SelectSelectorMode.LIST, translation_key=CONF_DEVICE_ID
        )
    )


def _with_device_id(data: dict[str, Any], choice: str | None) -> dict[str, Any]:
    if choice and choice != NO_CHECK:
        return {**data, CONF_DEVICE_ID: choice}
    return data


class LockSubentryFlow(ConfigSubentryFlow):
    """Add or change one lock."""

    def __init__(self) -> None:
        self._apple_locks: list[AppleLock] = []
        self._suggested: dict[str, Any] = {}
        # The lock picked from the Apple list, if any.
        self._apple_lock: AppleLock | None = None
        # The details form's result, until the reachability step.
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer the locks the Mac script found in Apple Home, if it has sent any that
        are not added yet; otherwise go straight to the form. A lock is added when a lock
        stores its HomeClaw id, or has its Apple name, ignoring case as the form does."""
        apple_locks = await async_get_apple_locks(self.hass)
        subentries = self._get_entry().subentries.values()
        added_ids = {sub.data.get(CONF_HOMECLAW_ID) for sub in subentries} - {None}
        added_names = {sub.data.get(CONF_APPLE_NAME, "").casefold() for sub in subentries}
        self._apple_locks = [
            lock
            for lock in apple_locks.locks
            if lock.id not in added_ids and lock.name.casefold() not in added_names
        ]
        if self._apple_locks:
            return await self.async_step_pick()
        return await self.async_step_details()

    async def async_step_pick(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Pick a lock in Apple Home, or enter one by hand."""
        if user_input is not None:
            choice = user_input[CONF_APPLE_LOCK]
            lock = next((lock for lock in self._apple_locks if lock.id == choice), None)
            self._apple_lock = lock
            if lock is not None:
                self._suggested = {
                    CONF_NAME: suggested_name(lock.name),
                    CONF_APPLE_NAME: lock.name,
                }
            return await self.async_step_details()

        options = [SelectOptionDict(value=lock.id, label=lock.label) for lock in self._apple_locks]
        options.append(SelectOptionDict(value=MANUAL, label="Enter manually"))
        schema = vol.Schema(
            {
                vol.Required(CONF_APPLE_LOCK): SelectSelector(
                    SelectSelectorConfig(
                        options=options,
                        mode=SelectSelectorMode.LIST,
                        translation_key=CONF_APPLE_LOCK,
                    )
                )
            }
        )
        updated = (await async_get_apple_locks(self.hass)).updated
        return self.async_show_form(
            step_id="pick",
            data_schema=schema,
            description_placeholders={
                "updated": (
                    dt_util.as_local(updated).strftime("%Y-%m-%d %H:%M") if updated else "?"
                )
            },
        )

    async def async_step_details(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The lock's names and any helpers to adopt."""
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            key = slugify(name)
            errors = _adopted_errors(user_input)
            # slugify turns a name with no letters or digits into "unknown".
            if not any(char.isalnum() for char in name):
                errors[CONF_NAME] = "invalid_name"
            elif any(
                sub.data.get(CONF_KEY) == key
                for sub in self._get_entry().subentries.values()
            ):
                errors[CONF_NAME] = "already_configured"
            apple_name = user_input[CONF_APPLE_NAME].strip()
            if error := _apple_name_error(apple_name, self._get_entry()):
                errors[CONF_APPLE_NAME] = error
            if not errors:
                data = {
                    CONF_NAME: name,
                    CONF_KEY: key,
                    CONF_APPLE_NAME: apple_name,
                }
                apple_locks = await async_get_apple_locks(self.hass)
                if homeclaw_id := homeclaw_id_for(apple_name, apple_locks, self._apple_lock):
                    data[CONF_HOMECLAW_ID] = homeclaw_id
                data.update({k: user_input[k] for k in ADOPTED_KEYS if user_input.get(k)})
                self._data = data
                return await self.async_step_reachability()

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(),
                vol.Required(CONF_APPLE_NAME): TextSelector(),
                **{vol.Optional(key): ADOPTABLE for key in ADOPTED_KEYS},
            }
        )
        return self.async_show_form(
            step_id="details",
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or self._suggested
            ),
            errors=errors,
        )

    async def async_step_reachability(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Which `_hap._udp` record is this lock, for the reachability check."""
        taken = taken_device_ids(self._get_entry())
        errors: dict[str, str] = {}
        other = ""
        if user_input is not None:
            choice = user_input.get(CONF_DEVICE_ID)
            if other := user_of(choice, taken) or "":
                errors[CONF_DEVICE_ID] = "device_id_taken"
            else:
                data = _with_device_id(self._data, choice)
                return self.async_create_entry(
                    title=data[CONF_NAME], data=data, unique_id=data[CONF_KEY]
                )

        records = free_records(await async_lock_records(self.hass), taken)
        apple_lock = self._apple_lock
        if apple_lock is None:
            # Entered by hand: the Apple list may still know the lock by its name.
            apple_lock = (await async_get_apple_locks(self.hass)).by_id(
                self._data.get(CONF_HOMECLAW_ID)
            )
        # The device id the Mac script sent is offered even when no record has it now,
        # unless another lock has it.
        sent = apple_lock.device_id if apple_lock is not None else None
        if user_of(sent, taken):
            sent = None
        preselected = preselected_device_id(records, apple_lock, sent, taken)
        if preselected is None and not records and not sent:
            preselected = NO_CHECK
        schema = vol.Schema(
            {vol.Required(CONF_DEVICE_ID): reachability_selector(records, sent)}
        )
        return self.async_show_form(
            step_id="reachability",
            data_schema=self.add_suggested_values_to_schema(
                schema, {CONF_DEVICE_ID: preselected} if preselected else {}
            ),
            errors=errors,
            description_placeholders={"name": self._data[CONF_NAME], "other": other},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change the Apple name or the adopted entities. The name stays, because the
        entity ids and the Apple-facing accessories are made from it."""
        subentry = self._get_reconfigure_subentry()
        taken = taken_device_ids(self._get_entry(), subentry.subentry_id)
        errors: dict[str, str] = {}
        other = ""
        if user_input is not None:
            errors = _adopted_errors(user_input)
            if other := user_of(user_input.get(CONF_DEVICE_ID), taken) or "":
                errors[CONF_DEVICE_ID] = "device_id_taken"
            apple_name = user_input[CONF_APPLE_NAME].strip()
            if error := _apple_name_error(apple_name, self._get_entry(), subentry.subentry_id):
                errors[CONF_APPLE_NAME] = error
            if not errors:
                data = {
                    CONF_NAME: subentry.data[CONF_NAME],
                    CONF_KEY: subentry.data[CONF_KEY],
                    CONF_APPLE_NAME: apple_name,
                }
                stored_id = (
                    subentry.data.get(CONF_HOMECLAW_ID)
                    if apple_name == subentry.data[CONF_APPLE_NAME]
                    else None
                )
                apple_locks = await async_get_apple_locks(self.hass)
                if homeclaw_id := homeclaw_id_for(apple_name, apple_locks, stored_id):
                    data[CONF_HOMECLAW_ID] = homeclaw_id
                data.update({k: user_input[k] for k in ADOPTED_KEYS if user_input.get(k)})
                data = _with_device_id(data, user_input.get(CONF_DEVICE_ID))
                return self.async_update_and_abort(self._get_entry(), subentry, data=data)

        stored = subentry.data.get(CONF_DEVICE_ID)
        records = free_records(await async_lock_records(self.hass), taken, stored)
        apple_locks = await async_get_apple_locks(self.hass)
        apple_lock = apple_locks.by_id(
            subentry.data.get(CONF_HOMECLAW_ID)
        ) or apple_locks.by_name(subentry.data[CONF_APPLE_NAME])
        preselected = preselected_device_id(records, apple_lock, stored, taken)
        if preselected is None and not records:
            preselected = NO_CHECK
        schema = vol.Schema(
            {
                vol.Required(CONF_APPLE_NAME): TextSelector(),
                **{vol.Optional(key): ADOPTABLE for key in ADOPTED_KEYS},
                vol.Required(CONF_DEVICE_ID): reachability_selector(records, stored),
            }
        )
        suggested = dict(subentry.data)
        suggested.pop(CONF_DEVICE_ID, None)
        if preselected:
            suggested[CONF_DEVICE_ID] = preselected
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or suggested),
            errors=errors,
            description_placeholders={"other": other},
        )
