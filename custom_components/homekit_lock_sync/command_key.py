"""A lock's command key: a dimmer only this integration sets.

The Apple rule that locks or unlocks a door fires when the lock's command switch turns
on, and anything in Apple Home can turn a switch on. So the rule also has conditions on
this dimmer: it must be on, at the brightness that stands for the command. The lock sets
that just before it turns the command switch on and clears it when the command ends. A
value written from outside is put back at once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.core import callback

from .const import KEY_VALUES, RESET_BRIGHTNESS, Command

if TYPE_CHECKING:
    from homeassistant.helpers.entity import Entity


def pct_to_brightness(pct: int) -> int:
    """Percent to Home Assistant brightness (0-255). HomeKit Bridge converts it back with
    round(brightness / 255 * 100), which gives the same percent again."""
    return round(pct * 255 / 100)


class CommandKey:
    """One lock's key dimmer (light.hkls_<door>_command_key)."""

    def __init__(self, *, name: str, object_id: str, unique_id: str) -> None:
        self.name = name
        self.object_id = object_id
        self.unique_id = unique_id
        # The command the key is held for; None at rest.
        self.held: Command | None = None
        self.is_on = False
        self.brightness: int | None = None
        self.entity: Entity | None = None

    @property
    def homekit_serial(self) -> str:
        """The serial number HomeKit Bridge gives the dimmer's accessory: its entity id."""
        if self.entity is not None and self.entity.entity_id:
            return self.entity.entity_id
        return f"light.{self.object_id}"

    @callback
    def _write(self) -> None:
        if self.entity is not None and self.entity.hass is not None:
            self.entity.async_write_ha_state()

    @callback
    def hold(self, command: Command) -> None:
        """Set the key for command."""
        self.held = command
        self.is_on, self.brightness = True, pct_to_brightness(KEY_VALUES[command])
        self._write()

    @callback
    def clear(self) -> None:
        """Put the key at rest."""
        self.held = None
        self.put_back()

    @callback
    def put_back(self) -> None:
        """Write 1 %, then what the key should be now: off at rest, or the held value.

        HomeKit Bridge keeps a value a controller wrote until Home Assistant writes a
        state that differs from it, and it leaves a light's brightness alone while the
        light is off. Going through 1 % makes every write here a change, and leaves
        Apple's copy of the brightness at 1 % when the key is off.
        """
        self.is_on, self.brightness = True, RESET_BRIGHTNESS
        self._write()
        if self.held is None:
            self.is_on = False
        else:
            self.brightness = pct_to_brightness(KEY_VALUES[self.held])
        self._write()
