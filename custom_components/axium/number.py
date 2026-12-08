"""Number platform for Axium zone controls.

Exposes per-zone bass, treble and balance (tone), plus a maximum-volume limit,
power-on (startup) volume, audio (lip-sync) delay and a sleep timer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components.number import NumberEntity, NumberMode, RestoreNumber
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    AUDIO_DELAY_MAX,
    AUDIO_DELAY_STEP,
    BALANCE_MAX,
    BALANCE_MIN,
    BASS_MAX,
    BASS_MIN,
    CMD_BALANCE,
    CMD_BASS,
    CMD_MAX_VOLUME,
    CMD_POWER,
    CMD_POWER_ON_VOLUME,
    CMD_SOURCE_GAIN,
    CMD_TREBLE,
    CMD_VOLUME,
    CMD_ZONE_GAIN,
    DATA_NOTIFY_VOLUMES,
    DATA_NOTIFYING,
    DATA_SLEEP_DEADLINES,
    DEFAULT_SOURCE_COUNT,
    DOMAIN,
    ID_KEY,
    MEDIA_SOURCE_BYTES,
    NOTIFY_VOLUME_DEFAULTS,
    POWER_OFF,
    SIGNAL_SLEEP_UPDATE,
    SOURCE_BYTE_TO_NAME,
    SOURCE_GAIN_MAX,
    SOURCE_GAIN_MIN,
    SOURCE_NUMBER_TO_BYTE,
    TREBLE_MAX,
    TREBLE_MIN,
    VOLUME_MAX,
    ZONE_ALL,
    ZONE_GAIN_MAX,
    ZONE_GAIN_MIN,
    ZONE_KEY,
    UNIT_KEY,
)
from .controller import AxiumController, ZoneState
from .protocol import level_to_volume, to_signed_byte
from .helpers import (
    get_advanced,
    get_sources,
    get_units,
    get_zones,
    primary_amp_identifier,
)

# Sleep-timer fade: ramp the volume down over the final part of the countdown
# (capped) before turning the zone off, so it doesn't cut out abruptly.
_SLEEP_MAX_MIN = 180
_SLEEP_FADE_SECONDS = 30
_SLEEP_FADE_STEPS = 6


def _signed_byte(value: float) -> int:
    """Encode a tone value as a signed byte."""
    return to_signed_byte(int(value))


def _percent_to_volume(value: float) -> int:
    """Encode a 0-100 percentage as a 0-160 volume byte."""
    return max(0, min(VOLUME_MAX, round(value / 100 * VOLUME_MAX)))


@dataclass(frozen=True, kw_only=True)
class AxiumNumberDescription:
    """Describes a per-zone number entity."""

    key: str
    name: str
    command: int
    min_value: float
    max_value: float
    step: float
    unit: str | None
    getter: Callable[[ZoneState], int | None]
    to_byte: Callable[[float], int]
    advanced: bool = False


NUMBERS: tuple[AxiumNumberDescription, ...] = (
    AxiumNumberDescription(
        key="bass", name="Bass", command=CMD_BASS, min_value=BASS_MIN,
        max_value=BASS_MAX, step=1, unit="dB", getter=lambda s: s.bass,
        to_byte=_signed_byte,
    ),
    AxiumNumberDescription(
        key="treble", name="Treble", command=CMD_TREBLE, min_value=TREBLE_MIN,
        max_value=TREBLE_MAX, step=1, unit="dB", getter=lambda s: s.treble,
        to_byte=_signed_byte,
    ),
    AxiumNumberDescription(
        key="balance", name="Balance", command=CMD_BALANCE, min_value=BALANCE_MIN,
        max_value=BALANCE_MAX, step=1, unit=None, getter=lambda s: s.balance,
        to_byte=_signed_byte,
    ),
    AxiumNumberDescription(
        key="max_volume", name="Maximum volume", command=CMD_MAX_VOLUME,
        min_value=0, max_value=100, step=1, unit="%",
        getter=lambda s: s.max_volume, to_byte=_percent_to_volume,
    ),
    AxiumNumberDescription(
        key="power_on_volume", name="Power-on volume", command=CMD_POWER_ON_VOLUME,
        min_value=0, max_value=100, step=1, unit="%",
        getter=lambda s: s.power_on_volume, to_byte=_percent_to_volume,
        advanced=True,
    ),
    AxiumNumberDescription(
        key="zone_gain", name="Zone gain", command=CMD_ZONE_GAIN,
        min_value=ZONE_GAIN_MIN, max_value=ZONE_GAIN_MAX, step=1, unit="dB",
        getter=lambda s: s.zone_gain, to_byte=_signed_byte, advanced=True,
    ),
)


# Number unique-id suffixes that the integration no longer creates. Their
# registry entries linger as permanently "unavailable" controls and are pruned
# on setup. `audio_delay` was the single per-zone lip-sync delay replaced in
# v0.0.103 by the per-source `source_<n>_delay` numbers.
_OBSOLETE_NUMBER_SUFFIXES: tuple[str, ...] = ("_audio_delay",)


def _prune_obsolete_numbers(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove registry entries for number controls the integration dropped."""
    registry = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
        if ent.domain == "number" and ent.unique_id.endswith(
            _OBSOLETE_NUMBER_SUFFIXES
        ):
            registry.async_remove(ent.entity_id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the per-zone number controls, source gains and standby timer.

    Risky level/gain controls are only created when advanced settings are on.
    """
    controller: AxiumController = hass.data[DOMAIN][entry.entry_id]
    _prune_obsolete_numbers(hass, entry)
    advanced = get_advanced(entry)
    entities: list[NumberEntity] = [
        AxiumNumber(controller, entry, item[ZONE_KEY], desc)
        for item in get_zones(entry)
        for desc in NUMBERS
        if advanced or not desc.advanced
    ]
    entities.extend(
        AxiumSleepTimer(controller, entry, item[ZONE_KEY]) for item in get_zones(entry)
    )
    # Per-zone, per-source audio (lip-sync) delay — one number per source (S1..).
    entities.extend(
        AxiumSourceDelay(controller, entry, item[ZONE_KEY], n)
        for item in get_zones(entry)
        for n in range(1, DEFAULT_SOURCE_COUNT + 1)
    )
    entities.append(
        AxiumAllZonesSleepTimer(
            controller, entry, [item[ZONE_KEY] for item in get_zones(entry)]
        )
    )
    if advanced:
        entities.extend(
            AxiumSourceGain(controller, entry, item[ID_KEY])
            for item in get_sources(entry)
        )
    entities.append(AxiumStandbyTime(controller, entry))
    entities.extend(_stream_volume_entities(controller, entry))
    # Per-zone announcement levels used by axium.play_notification (type).
    entities.extend(
        AxiumNotifyVolume(entry, item[ZONE_KEY], kind)
        for item in get_zones(entry)
        for kind in NOTIFY_VOLUME_DEFAULTS
    )
    async_add_entities(entities)


def _stream_volume_entities(
    controller: AxiumController, entry: ConfigEntry
) -> list[NumberEntity]:
    """One Stream volume number per amp, covering that amp's zones."""
    units = get_units(entry)
    primary_uid = next((u[UNIT_KEY] for u in units if u.get("primary")), None)
    by_amp: dict[int | None, list[int]] = {}
    for item in get_zones(entry):
        uid = item.get(UNIT_KEY)
        # None = the primary amp (also legacy single-amp configs without units).
        key = None if uid is None or not units or uid == primary_uid else uid
        by_amp.setdefault(key, []).append(item[ZONE_KEY])
    return [
        AxiumStreamVolume(
            controller,
            entry,
            zones,
            uid,
            None if uid is None else (DOMAIN, f"{entry.entry_id}_unit_{uid}"),
        )
        for uid, zones in by_amp.items()
    ]


class AxiumStreamVolume(RestoreNumber):
    """An amp's stream volume — for Music Assistant's per-player volume control.

    The amp ignores the DLNA renderer volume that Music Assistant (and a phone
    on Spotify Connect) changes, so MA's volume slider does nothing by itself.
    This number is the level of the loudest zone listening to the amp's Media
    Player stream; setting it moves every such zone by the same amount (each
    keeps its offset and stays under its max volume). In MA, set this entity as
    the amp player's volume control (Home Assistant plugin → player controls).
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Stream volume"
    _attr_icon = "mdi:speaker-wireless"
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        controller: AxiumController,
        entry: ConfigEntry,
        zones: list[int],
        unit_id: int | None = None,
        device_ident: tuple[str, str] | None = None,
    ) -> None:
        """Initialise the stream volume for one amp (None = primary)."""
        self._controller = controller
        self._entry_id = entry.entry_id
        self._zones = zones
        self._level: int | None = None
        suffix = "" if unit_id is None else f"_unit_{unit_id}"
        self._attr_unique_id = f"{entry.entry_id}_stream_volume{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={device_ident or primary_amp_identifier(entry.entry_id)}
        )

    async def async_added_to_hass(self) -> None:
        """Follow every zone of this amp; start from the level before a restart."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._level = round(last.native_value)
        for zone in self._zones:
            self.async_on_remove(
                self._controller.register_listener(zone, self._handle_update)
            )
        self._recompute()

    def _stream_zones(self) -> list[int]:
        """Zones that are on and listening to the amp's Media Player stream."""
        out = []
        for zone in self._zones:
            state = self._controller.zone_state(zone)
            if (
                state.power
                and state.source in MEDIA_SOURCE_BYTES
                and state.volume is not None
            ):
                out.append(zone)
        return out

    def _recompute(self) -> None:
        # Keep the last level while no zone is on the stream, so MA's slider
        # doesn't drop to 0 just because the rooms are off.
        levels = [
            round(self._controller.zone_state(z).volume * 100)
            for z in self._stream_zones()
        ]
        if levels:
            self._level = max(levels)
        elif self._level is None:
            # Never report "unknown": Music Assistant reads that as volume 0
            # and, with the Spotify Connect plugin syncing volume, pushes 0 %
            # to the Spotify session the moment it starts. Use the loudest level of
            # the amp's rooms, on or off, until a room joins the stream.
            known = [
                round(self._controller.zone_state(z).volume * 100)
                for z in self._zones
                if self._controller.zone_state(z).volume is not None
            ]
            if known:
                self._level = max(known)

    @callback
    def _handle_update(self) -> None:
        """Recompute and write state when a zone changes."""
        self._recompute()
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int | None:
        """Return the loudest stream zone's volume (percent)."""
        return self._level

    async def async_set_native_value(self, value: float) -> None:
        """Move every stream zone by the same amount, clamped to its max volume."""
        if self.hass.data.get(DATA_NOTIFYING, {}).get(self._entry_id):
            # Music Assistant applies (and restores) a temporary announcement
            # volume around a notification; the notification sets the zones'
            # volume itself, so ignore MA's change and keep reporting the truth.
            self.async_write_ha_state()
            return
        zones = self._stream_zones()
        if not zones:
            self.async_write_ha_state()
            return
        current = max(self._controller.zone_state(z).volume * 100 for z in zones)
        delta = value - current
        for zone in zones:
            state = self._controller.zone_state(zone)
            cap = state.max_volume if state.max_volume is not None else 100
            target = min(max(state.volume * 100 + delta, 0), cap)
            await self._controller.async_send(
                CMD_VOLUME, zone, level_to_volume(target / 100)
            )
        # The amp doesn't echo a set — read the volumes back.
        for zone in zones:
            await self._controller.async_send(CMD_VOLUME, zone)


class AxiumNotifyVolume(RestoreNumber):
    """Per-zone announcement level for ``axium.play_notification``.

    ``kind`` "notification" or "alarm" matches the action's ``type``; a call
    without an explicit ``volume`` plays each zone at its own level here. Stored
    HA-side (restored across restarts) — not an amp setting, so it's editable
    while the amp is offline. The amp still caps it at the zone's max volume.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = 100
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "%"
    _attr_mode = NumberMode.SLIDER

    def __init__(self, entry: ConfigEntry, zone: int, kind: str) -> None:
        """Initialise the notification/alarm volume for one zone."""
        self._entry_id = entry.entry_id
        self._zone = zone
        self._kind = kind
        self._value = NOTIFY_VOLUME_DEFAULTS[kind]
        self._attr_name = "Alarm volume" if kind == "alarm" else "Notification volume"
        self._attr_icon = "mdi:alarm-light" if kind == "alarm" else "mdi:bell-ring"
        self._attr_unique_id = f"{entry.entry_id}_zone_{zone}_{kind}_volume"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_zone_{zone}")}
        )

    def _publish(self) -> None:
        """Share the level with the play_notification action."""
        self.hass.data.setdefault(DATA_NOTIFY_VOLUMES, {}).setdefault(
            self._entry_id, {}
        ).setdefault(self._zone, {})[self._kind] = self._value

    async def async_added_to_hass(self) -> None:
        """Restore the last level (default when never set)."""
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if last is not None and last.native_value is not None:
            self._value = int(last.native_value)
        self._publish()

    @property
    def native_value(self) -> int:
        """Return the level (percent)."""
        return self._value

    async def async_set_native_value(self, value: float) -> None:
        """Store the new level."""
        self._value = int(value)
        self._publish()
        self.async_write_ha_state()


class AxiumSleepTimer(NumberEntity):
    """Per-zone sleep timer: after N minutes, fade the zone down and power off."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Sleep timer"
    _attr_native_min_value = 0
    _attr_native_max_value = _SLEEP_MAX_MIN
    _attr_native_step = 5
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-sand"

    def __init__(
        self, controller: AxiumController, entry: ConfigEntry, zone: int
    ) -> None:
        """Initialise the sleep-timer number."""
        self._controller = controller
        self._zone = zone
        self._entry_id = entry.entry_id
        self._minutes = 0
        self._task: asyncio.Task | None = None
        self._attr_unique_id = f"{entry.entry_id}_zone_{zone}_sleep"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_zone_{zone}")}
        )

    def _publish_deadline(self, deadline: datetime | None) -> None:
        """Share the timer's end time so the sensor/card can read it."""
        store = self.hass.data.setdefault(DATA_SLEEP_DEADLINES, {}).setdefault(
            self._entry_id, {}
        )
        store[self._zone] = deadline
        async_dispatcher_send(self.hass, f"{SIGNAL_SLEEP_UPDATE}_{self._entry_id}")

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    _attr_extra_state_attributes = {"axium_kind": "sleep_timer"}

    @property
    def native_value(self) -> int:
        """Return the minutes remaining on the timer (0 = off)."""
        return self._minutes

    async def async_set_native_value(self, value: float) -> None:
        """Start (or cancel, when 0) the sleep timer."""
        self._cancel()
        self._minutes = int(value)
        if self._minutes > 0:
            self._publish_deadline(
                dt_util.utcnow() + timedelta(minutes=self._minutes)
            )
            self._task = self.hass.async_create_task(self._run(self._minutes))
        else:
            self._publish_deadline(None)
        self.async_write_ha_state()

    def _cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _run(self, minutes: int) -> None:
        """Wait out the timer, fade the zone down, then power it off."""
        fade = min(_SLEEP_FADE_SECONDS, minutes * 60 * 0.5)
        await asyncio.sleep(max(0.0, minutes * 60 - fade))

        original = self._controller.zone_state(self._zone).volume
        if original and original > 0 and fade > 0:
            for i in range(1, _SLEEP_FADE_STEPS + 1):
                level = original * (_SLEEP_FADE_STEPS - i) / _SLEEP_FADE_STEPS
                await self._controller.async_send(
                    CMD_VOLUME, self._zone, level_to_volume(level)
                )
                await asyncio.sleep(fade / _SLEEP_FADE_STEPS)

        await self._controller.async_send(CMD_POWER, self._zone, POWER_OFF)
        # Restore the pre-fade volume so the next power-on isn't silent.
        if original and original > 0:
            await self._controller.async_send(
                CMD_VOLUME, self._zone, level_to_volume(original)
            )
        # Read the zone back so HA (and the cards) reflect the power-off — the
        # amp doesn't echo a set.
        await self._controller.async_request_zone_state(self._zone)

        self._minutes = 0
        self._task = None
        self._publish_deadline(None)
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any running timer and clear its deadline when removed."""
        self._cancel()
        self._publish_deadline(None)


class AxiumAllZonesSleepTimer(NumberEntity):
    """Hub-level sleep timer: fade and power off every zone at once.

    After the zones are off the amplifier idles into standby (subject to its
    Auto standby setting), so this effectively sleeps the whole system.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "All-zone sleep timer"
    _attr_native_min_value = 0
    _attr_native_max_value = _SLEEP_MAX_MIN
    _attr_native_step = 5
    _attr_native_unit_of_measurement = "min"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:power-sleep"
    _attr_extra_state_attributes = {"axium_kind": "sleep_timer", "sleep_all": True}

    def __init__(
        self, controller: AxiumController, entry: ConfigEntry, zones: list[int]
    ) -> None:
        """Initialise the all-zone sleep-timer number (on the hub device)."""
        self._controller = controller
        self._entry_id = entry.entry_id
        self._zones = zones
        self._minutes = 0
        self._task: asyncio.Task | None = None
        self._attr_unique_id = f"{entry.entry_id}_sleep_all"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})

    def _publish_deadline(self, deadline: datetime | None) -> None:
        store = self.hass.data.setdefault(DATA_SLEEP_DEADLINES, {}).setdefault(
            self._entry_id, {}
        )
        store["all"] = deadline
        async_dispatcher_send(self.hass, f"{SIGNAL_SLEEP_UPDATE}_{self._entry_id}")

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int:
        """Return the minutes remaining on the timer (0 = off)."""
        return self._minutes

    async def async_set_native_value(self, value: float) -> None:
        """Start (or cancel, when 0) the all-zone sleep timer."""
        self._cancel()
        self._minutes = int(value)
        if self._minutes > 0:
            self._publish_deadline(
                dt_util.utcnow() + timedelta(minutes=self._minutes)
            )
            self._task = self.hass.async_create_task(self._run(self._minutes))
        else:
            self._publish_deadline(None)
        self.async_write_ha_state()

    def _cancel(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    async def _run(self, minutes: int) -> None:
        """Wait out the timer, fade every zone down, then power them all off."""
        fade = min(_SLEEP_FADE_SECONDS, minutes * 60 * 0.5)
        await asyncio.sleep(max(0.0, minutes * 60 - fade))

        originals = {
            zone: self._controller.zone_state(zone).volume for zone in self._zones
        }
        if fade > 0:
            for i in range(1, _SLEEP_FADE_STEPS + 1):
                for zone, original in originals.items():
                    if original and original > 0:
                        level = original * (_SLEEP_FADE_STEPS - i) / _SLEEP_FADE_STEPS
                        await self._controller.async_send(
                            CMD_VOLUME, zone, level_to_volume(level)
                        )
                await asyncio.sleep(fade / _SLEEP_FADE_STEPS)

        # Power off every zone in one command; the amp idles into standby.
        await self._controller.async_send(CMD_POWER, ZONE_ALL, POWER_OFF)
        for zone, original in originals.items():
            if original and original > 0:
                await self._controller.async_send(
                    CMD_VOLUME, zone, level_to_volume(original)
                )
        # Read every zone back so HA (and the matrix) reflect the power-off —
        # a ZONE_ALL set isn't echoed and isn't picked up per zone until a poll.
        for zone in self._zones:
            await self._controller.async_request_zone_state(zone)

        self._minutes = 0
        self._task = None
        self._publish_deadline(None)
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any running timer and clear its deadline when removed."""
        self._cancel()
        self._publish_deadline(None)


class AxiumSourceGain(NumberEntity):
    """Input-gain trim for one source (0..18 dB)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.SLIDER
    _attr_native_min_value = SOURCE_GAIN_MIN
    _attr_native_max_value = SOURCE_GAIN_MAX
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "dB"
    _attr_icon = "mdi:tune-vertical"

    def __init__(
        self, controller: AxiumController, entry: ConfigEntry, source_id: int
    ) -> None:
        """Initialise the source-gain number."""
        self._controller = controller
        self._source_id = source_id
        label = SOURCE_BYTE_TO_NAME.get(source_id, f"Source {source_id}")
        self._attr_name = f"{label} gain"
        self._attr_unique_id = f"{entry.entry_id}_source_{source_id}_gain"
        self._attr_device_info = DeviceInfo(
            identifiers={primary_amp_identifier(entry.entry_id)}
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates and request the current gain."""
        self.async_on_remove(
            self._controller.register_diagnostic_listener(self._handle_update)
        )
        await self._controller.async_send(CMD_SOURCE_GAIN, 0xFF, self._source_id)

    @callback
    def _handle_update(self) -> None:
        """Write state on change."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int | None:
        """Return the current source gain in dB."""
        return self._controller.source_gain(self._source_id)

    async def async_set_native_value(self, value: float) -> None:
        """Set the source gain on the amplifier."""
        await self._controller.async_set_source_gain(self._source_id, int(value))


class AxiumStandbyTime(NumberEntity):
    """Auto-standby timeout for the amplifier (snaps to the nearest 2^n s)."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_name = "Auto standby time"
    _attr_native_min_value = 1
    _attr_native_max_value = 7200
    _attr_native_step = 1
    _attr_native_unit_of_measurement = "s"
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-outline"

    def __init__(self, controller: AxiumController, entry: ConfigEntry) -> None:
        """Initialise the standby-time number."""
        self._controller = controller
        self._attr_unique_id = f"{entry.entry_id}_standby_time"
        self._attr_device_info = DeviceInfo(
            identifiers={primary_amp_identifier(entry.entry_id)}
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to diagnostic updates."""
        self.async_on_remove(
            self._controller.register_diagnostic_listener(self._handle_update)
        )

    @callback
    def _handle_update(self) -> None:
        """Write state on change."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int:
        """Return the current standby timeout in seconds."""
        return self._controller.standby_seconds

    async def async_set_native_value(self, value: float) -> None:
        """Set the standby timeout."""
        await self._controller.async_set_standby_seconds(value)


class AxiumNumber(NumberEntity):
    """A per-zone numeric control."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_mode = NumberMode.SLIDER

    def __init__(
        self,
        controller: AxiumController,
        entry: ConfigEntry,
        zone: int,
        desc: AxiumNumberDescription,
    ) -> None:
        """Initialise the number entity."""
        self._controller = controller
        self._zone = zone
        self._desc = desc
        self._attr_name = desc.name
        self._attr_unique_id = f"{entry.entry_id}_zone_{zone}_{desc.key}"
        self._attr_native_min_value = desc.min_value
        self._attr_native_max_value = desc.max_value
        self._attr_native_step = desc.step
        self._attr_native_unit_of_measurement = desc.unit
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_zone_{zone}")}
        )

    async def async_added_to_hass(self) -> None:
        """Subscribe to updates and request the current value."""
        self.async_on_remove(
            self._controller.register_listener(self._zone, self._handle_update)
        )
        # A command with no data byte is treated as a request by the amplifier.
        await self._controller.async_send(self._desc.command, self._zone)

    @callback
    def _handle_update(self) -> None:
        """Write state when the zone changes."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int | None:
        """Return the current value."""
        return self._desc.getter(self._controller.zone_state(self._zone))

    async def async_set_native_value(self, value: float) -> None:
        """Set the value on the amplifier, then read it back.

        Real amplifiers send no notification after a set, so request the value
        again (a command with no data byte) to refresh our cache.
        """
        await self._controller.async_send(
            self._desc.command, self._zone, self._desc.to_byte(value)
        )
        await self._controller.async_send(self._desc.command, self._zone)


class AxiumSourceDelay(NumberEntity):
    """Per-zone, per-source audio (lip-sync) delay — the amp's Delays (0x31).

    Each zone can delay each analog source independently (e.g. to align a room
    with its TV). One number per source (S1..S8); the media-player source has no
    delay.
    """

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 0
    _attr_native_max_value = AUDIO_DELAY_MAX
    _attr_native_step = AUDIO_DELAY_STEP
    _attr_native_unit_of_measurement = "ms"
    _attr_mode = NumberMode.SLIDER
    _attr_icon = "mdi:timer-outline"

    def __init__(
        self,
        controller: AxiumController,
        entry: ConfigEntry,
        zone: int,
        source_number: int,
    ) -> None:
        """Initialise the delay for one source (1-based) on one zone."""
        self._controller = controller
        self._zone = zone
        self._index = source_number - 1  # S1 -> index 0
        self._source_number = source_number
        # The protocol data byte for this source, used to look up its live name.
        self._source_byte = SOURCE_NUMBER_TO_BYTE.get(source_number)
        self._attr_unique_id = (
            f"{entry.entry_id}_zone_{zone}_source_{source_number}_delay"
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_zone_{zone}")}
        )

    @property
    def name(self) -> str:
        """Label the slider by the source's current (renamed) name."""
        label = None
        if self._source_byte is not None:
            label = self._controller.source_name(self._source_byte) or (
                SOURCE_BYTE_TO_NAME.get(self._source_byte)
            )
        return f"{label or f'Source {self._source_number}'} delay"

    async def async_added_to_hass(self) -> None:
        """Subscribe to zone + source-name updates and request the delays."""
        self.async_on_remove(
            self._controller.register_listener(self._zone, self._handle_update)
        )
        # Source names arrive as diagnostics; refresh the label when they change.
        self.async_on_remove(
            self._controller.register_diagnostic_listener(self._handle_update)
        )
        # One request returns every source's delay for the zone.
        await self._controller.async_request_source_delays(self._zone)

    @callback
    def _handle_update(self) -> None:
        """Write state when the zone changes."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return whether the amplifier connection is up."""
        return self._controller.available

    @property
    def native_value(self) -> int | None:
        """Return this source's delay for this zone (ms), if known."""
        return self._controller.source_delay(self._zone, self._index)

    async def async_set_native_value(self, value: float) -> None:
        """Set this source's delay for this zone (ms), then read it back."""
        await self._controller.async_set_source_delay(
            self._zone, self._index, int(value)
        )
