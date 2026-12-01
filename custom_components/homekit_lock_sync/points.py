"""On/off values shared with Apple Home through HomeKit Bridge.

A point is either one of this integration's own switches or an adopted `input_boolean`
or `switch` that already exists. The rest of the integration only reads it, listens to
it and turns it on or off, so it does not care which kind it has.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING

from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_FRIENDLY_NAME,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    Platform,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, restore_state
from homeassistant.helpers.event import async_track_state_change_event

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.helpers.entity import Entity

_LOGGER = logging.getLogger(__name__)

type Listener = Callable[[], None]


class Point:
    """An on/off value Apple Home can see."""

    def __init__(self) -> None:
        self._listeners: list[Listener] = []

    @property
    def is_on(self) -> bool | None:
        """Return True when on, False when off, None when not known."""
        raise NotImplementedError

    @property
    def apple_name(self) -> str:
        """Return the name Apple Home shows for this point (the friendly name)."""
        raise NotImplementedError

    @property
    def homekit_serial(self) -> str:
        """Return the serial number HomeKit Bridge gives this point's accessory, which is
        its entity id (components/homekit/accessories.py)."""
        raise NotImplementedError

    @property
    def adopted(self) -> bool:
        """Return True for an existing entity this integration drives."""
        return False

    async def async_set(self, on: bool) -> None:
        """Turn the point on or off."""
        raise NotImplementedError

    @callback
    def async_start(self, hass: HomeAssistant) -> None:
        """Start watching the point."""

    @callback
    def async_stop(self) -> None:
        """Stop watching the point."""
        self._listeners.clear()

    @callback
    def async_add_listener(self, listener: Listener) -> Callable[[], None]:
        """Call listener whenever the point changes."""
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    @callback
    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()


class OwnPoint(Point):
    """A point backed by one of this integration's own switches."""

    def __init__(
        self,
        *,
        suffix: str,
        name: str,
        object_id: str,
        unique_id: str,
        restore: bool,
        initial: bool | None = None,
    ) -> None:
        super().__init__()
        self.suffix = suffix
        self.name = name
        self.object_id = object_id
        self.unique_id = unique_id
        # Only the lock's reported values (status, jammed, unknown) keep their value
        # across a restart; a request or command switch must never come back on.
        self.restore = restore
        # With nothing to restore, a restored point starts at initial: the status as not
        # known, jammed and unknown as off.
        self._on: bool | None = initial if restore else False
        self._restored = False
        self.entity: Entity | None = None

    @property
    def is_on(self) -> bool | None:
        return self._on

    @property
    def apple_name(self) -> str:
        """The switch's friendly name as written to the state machine, which is what
        HomeKit Bridge names the accessory after."""
        entity = self.entity
        if (
            entity is not None
            and entity.hass is not None
            and (state := entity.hass.states.get(entity.entity_id))
        ):
            return str(state.attributes.get(ATTR_FRIENDLY_NAME, self.name))
        return self.name

    @property
    def homekit_serial(self) -> str:
        # The entity's actual id, in case Home Assistant had to change the suggested one.
        if self.entity is not None and self.entity.entity_id:
            return self.entity.entity_id
        return f"switch.{self.object_id}"

    async def async_set(self, on: bool) -> None:
        self.set(on)

    @callback
    def set(self, on: bool) -> None:
        """Set the value, write the switch's state and tell the listeners."""
        if self._on == on:
            return
        self._on = on
        if self.entity is not None and self.entity.hass is not None:
            self.entity.async_write_ha_state()
        self._notify()

    @callback
    def restore_value(self, on: bool) -> None:
        """Take a restored value, unless one was already taken."""
        if not self._restored:
            self._restored = True
            self.set(on)

    @callback
    def async_restore_early(self, hass: HomeAssistant) -> None:
        """Take the value from the restore cache before any entity is added.

        The switch entity restores the value too, but the lock entity may be added
        first and would then show unknown for a moment before the restored state.
        """
        if not self.restore:
            return
        entity_id = er.async_get(hass).async_get_entity_id(
            Platform.SWITCH, DOMAIN, self.unique_id
        ) or f"switch.{self.object_id}"
        stored = restore_state.async_get(hass).async_get_stored_state(entity_id)
        if stored is not None and stored.state.state in (STATE_ON, STATE_OFF):
            self.restore_value(stored.state.state == STATE_ON)


class AdoptedPoint(Point):
    """A point backed by an existing input_boolean or switch."""

    def __init__(self, hass: HomeAssistant, entity_id: str) -> None:
        super().__init__()
        self.entity_id = entity_id
        self._hass = hass
        self._unsub: Callable[[], None] | None = None

    @property
    def adopted(self) -> bool:
        return True

    @property
    def is_on(self) -> bool | None:
        if (state := self._hass.states.get(self.entity_id)) is None:
            return None
        if state.state == STATE_ON:
            return True
        if state.state == STATE_OFF:
            return False
        return None

    @property
    def apple_name(self) -> str:
        if state := self._hass.states.get(self.entity_id):
            return str(state.attributes.get(ATTR_FRIENDLY_NAME, self.entity_id))
        return self.entity_id

    @property
    def homekit_serial(self) -> str:
        return self.entity_id

    async def async_set(self, on: bool) -> None:
        if self.is_on == on:
            return
        domain = self.entity_id.split(".", 1)[0]
        await self._hass.services.async_call(
            domain,
            SERVICE_TURN_ON if on else SERVICE_TURN_OFF,
            {ATTR_ENTITY_ID: self.entity_id},
            blocking=True,
        )

    @callback
    def async_start(self, hass: HomeAssistant) -> None:
        @callback
        def changed(event: Event[EventStateChangedData]) -> None:
            old, new = event.data["old_state"], event.data["new_state"]
            if (old and old.state) != (new and new.state):
                self._notify()

        self._unsub = async_track_state_change_event(hass, [self.entity_id], changed)

    @callback
    def async_stop(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        super().async_stop()
