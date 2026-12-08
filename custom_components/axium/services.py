"""Services for managing Axium alarms from the frontend (or automations).

The alarm cards call these to add, edit, remove and enable/disable alarms
without opening the options dialog. Alarms live in the config entry's options;
these services upsert/remove entries and let the update listener decide whether
a reload is needed (field-only edits refresh in place).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from functools import partial
import logging
import mimetypes
from urllib.parse import urlencode

import voluptuous as vol

from homeassistant.components import media_source
from homeassistant.components.media_player import async_process_play_media_url
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, HomeAssistant, ServiceCall, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.event import async_track_state_change_event

from . import dlna
from .const import (
    CMD_MUTE,
    CMD_POWER,
    CMD_SOURCE,
    CMD_VOLUME,
    CONF_ALARMS,
    CONF_QUICKPLAY,
    DATA_NOTIFY_VOLUMES,
    DATA_NOTIFYING,
    DOMAIN,
    MEDIA_SOURCE_BYTES,
    MUTE_OFF,
    MUTE_ON,
    NOTIFY_VOLUME_DEFAULTS,
    POWER_OFF,
    SOURCE_FLAG_TURN_ON,
    SOURCE_MEDIA_PLAYER_BYTE,
    UNIT_KEY,
    ZONE_KEY,
)
from .helpers import (
    amp_zone_positions,
    get_alarms,
    get_presets,
    get_quickplay,
    get_zones,
    ma_player_by_name,
)
from .protocol import level_to_volume

_LOGGER = logging.getLogger(__name__)

SERVICE_SET_ALARM = "set_alarm"
SERVICE_REMOVE_ALARM = "remove_alarm"
SERVICE_SET_QUICKPLAY = "set_quickplay"
SERVICE_PLAY_NOTIFICATION = "play_notification"
SERVICE_RESTART_SPOTIFY_CONNECT = "restart_spotify_connect"

_SET_ALARM_SCHEMA = vol.Schema(
    {
        vol.Optional("hub"): cv.string,
        vol.Required("name"): cv.string,
        vol.Optional("time"): cv.string,
        vol.Optional("days"): vol.All(cv.ensure_list, [vol.All(int, vol.Range(0, 6))]),
        vol.Optional("zones"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("source"): vol.Coerce(int),
        vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(0, 100)),
        vol.Optional("enabled"): cv.boolean,
        vol.Optional("duration"): vol.All(vol.Coerce(int), vol.Range(0, 1440)),
        vol.Optional("media"): cv.string,
        vol.Optional("media_type"): cv.string,
        vol.Optional("media_title"): cv.string,
        vol.Optional("media_player"): cv.string,
    }
)

_REMOVE_ALARM_SCHEMA = vol.Schema(
    {
        vol.Optional("hub"): cv.string,
        vol.Required("name"): cv.string,
    }
)


def _resolve_entry(hass: HomeAssistant, hub: str | None) -> ConfigEntry:
    """Find the target config entry (by id, or the only one)."""
    entries = hass.config_entries.async_entries(DOMAIN)
    if hub:
        for entry in entries:
            if entry.entry_id == hub:
                return entry
        raise ServiceValidationError(f"Unknown Axium amplifier: {hub}")
    if len(entries) == 1:
        return entries[0]
    raise ServiceValidationError(
        "Multiple Axium amplifiers configured; specify 'hub'."
    )


async def _async_set_alarm(hass: HomeAssistant, call: ServiceCall) -> None:
    """Add or update an alarm by name."""
    entry = _resolve_entry(hass, call.data.get("hub"))
    name = call.data["name"].strip()
    existing = next(
        (a for a in get_alarms(entry) if a["name"] == name), None
    )
    alarm = dict(existing) if existing else {
        "name": name,
        "time": "07:00",
        "days": [],
        "zones": [],
        "source": 0,
        "volume": 30,
        "enabled": True,
        "duration": 0,
        "media": "",
        "media_type": "",
        "media_title": "",
        "media_player": "",
    }
    for key in (
        "time", "days", "zones", "source", "volume", "enabled", "duration",
        "media", "media_type", "media_title", "media_player",
    ):
        if key in call.data:
            alarm[key] = call.data[key]
    if "time" in alarm:
        alarm["time"] = str(alarm["time"])[:5]
    others = [a for a in get_alarms(entry) if a["name"] != name]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ALARMS: [*others, alarm]}
    )


async def _async_remove_alarm(hass: HomeAssistant, call: ServiceCall) -> None:
    """Remove an alarm by name."""
    entry = _resolve_entry(hass, call.data.get("hub"))
    name = call.data["name"].strip()
    remaining = [a for a in get_alarms(entry) if a["name"] != name]
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_ALARMS: remaining}
    )


_QUICKPLAY_ITEM_SCHEMA = vol.Schema(
    {
        vol.Required("media_content_id"): cv.string,
        vol.Optional("title"): cv.string,
        vol.Optional("media_content_type"): cv.string,
        vol.Optional("media_class"): cv.string,
        vol.Optional("thumbnail"): cv.string,
    },
    extra=vol.REMOVE_EXTRA,
)

_SET_QUICKPLAY_SCHEMA = vol.Schema(
    {
        vol.Optional("hub"): cv.string,
        vol.Required("items"): vol.All(cv.ensure_list, [_QUICKPLAY_ITEM_SCHEMA]),
    }
)


async def _async_set_quickplay(hass: HomeAssistant, call: ServiceCall) -> None:
    """Replace the whole ordered Quick Play favourites list (synced storage).

    The card sends the full list on every add/remove/reorder, so ordering is
    whatever the caller passes. Items are normalised to the stored key set and
    any without a ``media_content_id`` are dropped.
    """
    entry = _resolve_entry(hass, call.data.get("hub"))
    items: list[dict] = []
    for raw in call.data["items"]:
        cid = str(raw.get("media_content_id", "") or "").strip()
        if not cid:
            continue
        items.append(
            {
                "title": str(raw.get("title", "") or "Music"),
                "media_content_id": cid,
                "media_content_type": str(raw.get("media_content_type", "") or "playlist"),
                "media_class": str(raw.get("media_class", "") or ""),
                "thumbnail": str(raw.get("thumbnail", "") or ""),
            }
        )
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_QUICKPLAY: items}
    )


_PLAY_NOTIFICATION_SCHEMA = vol.Schema(
    {
        vol.Optional("hub"): cv.string,
        vol.Optional("zones"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("presets"): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional("type", default="notification"): vol.In(
            list(NOTIFY_VOLUME_DEFAULTS)
        ),
        vol.Optional("volume"): vol.All(vol.Coerce(int), vol.Range(0, 100)),
        vol.Optional("source"): vol.Coerce(int),
        vol.Optional("media_player"): cv.entity_id,
        vol.Optional("media_content_id"): cv.string,
        vol.Optional("media_content_type"): cv.string,
        vol.Optional("message"): cv.string,
        vol.Optional("tts_engine"): cv.string,
        vol.Optional("language"): cv.string,
        vol.Optional("duration"): vol.All(vol.Coerce(float), vol.Range(0, 300)),
    }
)


def _tts_content_id(hass: HomeAssistant, call: ServiceCall) -> str | None:
    """Turn a spoken ``message`` into a TTS media-source id, or None if unused.

    The engine defaults to the first available ``tts.*`` entity (overridable via
    ``tts_engine``); an optional ``language`` overrides the engine's default so
    e.g. Google Translate can speak Dutch. The result flows through the same
    ``_resolve_media`` + push path as any other sound.
    """
    message = call.data.get("message")
    if not message:
        return None
    engine = call.data.get("tts_engine") or next(
        iter(hass.states.async_entity_ids("tts")), None
    )
    if not engine:
        raise ServiceValidationError(
            "play_notification: 'message' needs a text-to-speech engine, but "
            "none is set up. Install a TTS integration or pass 'tts_engine'."
        )
    params = {"message": message}
    if call.data.get("language"):
        params["language"] = call.data["language"]
    return f"media-source://tts/{engine}?{urlencode(params)}"

# One notification at a time per hub, so overlapping calls can't corrupt the
# save/restore (module-level: hass is a singleton; the locks survive reloads).
_NOTIFY_LOCKS: dict[str, asyncio.Lock] = {}


# A renderer is "done" only after this many consecutive non-playing samples, so
# a momentary buffering/paused blip between tracks doesn't end the wait early.
_DONE_STATES = frozenset({"idle", "off", "standby", "unavailable", "unknown"})


def _renderer_url_for_zone(controller, entry: ConfigEntry, zone: int) -> str | None:
    """Return a zone's amp DLNA AVTransport control URL, or None if unknown.

    Each amp serves one MediaRenderer per physical channel at
    ``http://<amp-ip>/upnp/av_transport_ctrl<index>`` (index = channel - 1). The
    channel comes from the per-amp zone position; the amp IP is the connected
    host for the primary, else the expansion unit's discovered IP (0xB9).
    """
    zones = get_zones(entry)
    position = amp_zone_positions(zones).get(zone)
    if position is None:
        return None
    unit_id = next((z.get(UNIT_KEY) for z in zones if z[ZONE_KEY] == zone), None)
    if unit_id is None or unit_id == controller.primary_unit_id:
        ip = controller.host
    else:
        unit = controller.unit(unit_id)
        ip = unit.ip if unit else None
    if not ip:
        return None
    return f"http://{ip}/upnp/av_transport_ctrl{position - 1}"


def _amp_ma_player_for_zone(
    hass: HomeAssistant, entry: ConfigEntry, zone: int
) -> str | None:
    """The Music Assistant player feeding a zone's amp stream, matched by name.

    A zone device's ``via_device`` is its amp device; the user renames the amp's
    MA player to that device's name (e.g. "Axium 1"). Returns the MA media_player
    going by the amp device name (``helpers.ma_player_by_name``), or None.
    """
    dev_reg = dr.async_get(hass)
    zone_dev = dev_reg.async_get_device(
        identifiers={(DOMAIN, f"{entry.entry_id}_zone_{zone}")}
    )
    if zone_dev is None or zone_dev.via_device_id is None:
        return None
    amp_dev = dev_reg.async_get(zone_dev.via_device_id)
    if amp_dev is None:
        return None
    return ma_player_by_name(hass, amp_dev.name_by_user or amp_dev.name)


async def _ma_announce(hass: HomeAssistant, player: str, media_url: str) -> None:
    """Play ``media_url`` as a Music Assistant announcement; blocks until done.

    MA stops what the player was streaming, plays the clip, then resumes the
    same track at the same position. NOT for a live source (Spotify Connect):
    MA's stop releases the Connect session and its resume then fails — the
    caller pauses such a source first and resumes it itself (``ma_live_source``),
    so MA finds the player idle here. ``announce_volume`` is pinned
    to the player's current volume so MA doesn't change it — the zones already
    got the notification volume over the control protocol, and with Spotify
    Connect active MA's volume sync times out (~10s) before the clip plays.
    """
    data: dict = {"entity_id": player, "url": media_url, "use_pre_announce": False}
    state = hass.states.get(player)
    level = state.attributes.get("volume_level") if state else None
    if level is not None:
        data["announce_volume"] = max(1, min(100, round(level * 100)))
    await hass.services.async_call(
        "music_assistant", "play_announcement", data, blocking=True
    )


def ma_live_source(state: State | None) -> bool:
    """True when a Music Assistant player is playing a live plugin source.

    Spotify Connect (and MA's other plugin sources) report a content id like
    ``spotify_connect://audio_source/<player>``; queue playback doesn't. Such a
    source must be PAUSED, never stopped, around an announcement or a restart:
    an MA-side stop makes the Spotify Connect plugin release the Connect session
    (``on_source_unselected`` → ``deactivate``), after which MA can't get it back
    (go-librespot ``/player/play`` → 500) and the music stays off. A pause keeps
    the session, and ``media_play`` resumes it (verified on hardware: audio back
    ~1.6 s after the play, MA 2.10.14).
    """
    if state is None:
        return False
    attrs = state.attributes
    return any(
        "://audio_source/" in str(attrs.get(key) or "")
        for key in ("media_content_id", "app_id")
    )


# How long to give a live source to resume before falling back to the queue.
LIVE_RESUME_WAIT = 3.5
MA_QUEUE_SOURCE = "Music Assistant Queue"


def ma_queue_source(state: State | None) -> str | None:
    """The source name that selects a Music Assistant player's own queue."""
    sources = state.attributes.get("source_list") if state else None
    if not isinstance(sources, list) or not sources:
        return None
    return MA_QUEUE_SOURCE if MA_QUEUE_SOURCE in sources else sources[0]


async def async_resume_stream(hass: HomeAssistant, player: str) -> None:
    """Start an amp's Music Assistant stream, like pressing play.

    MA keeps a live plugin source (Spotify Connect) selected after its session
    ended (the phone disconnected), and then ``media_play`` silently does
    nothing — MA hands it to the dead source (seen 2026-12-07: idle for hours,
    every play ignored). So play, and if the player is still not playing on that
    live source after LIVE_RESUME_WAIT, switch it back to its own queue and play
    again. A still-connected (paused) Spotify session resumes on the first play
    and is left alone.
    """
    await hass.services.async_call(
        "media_player", "media_play", {"entity_id": player}, blocking=True
    )
    if not ma_live_source(hass.states.get(player)):
        return
    await asyncio.sleep(LIVE_RESUME_WAIT)
    state = hass.states.get(player)
    if state is None or state.state == "playing" or not ma_live_source(state):
        return
    queue = ma_queue_source(state)
    if queue is None:
        return
    _LOGGER.info(
        "Axium: %s stays idle on a live source (session gone) — "
        "switching it to %s and playing",
        player,
        queue,
    )
    await hass.services.async_call(
        "media_player",
        "select_source",
        {"entity_id": player, "source": queue},
        blocking=True,
    )
    await hass.services.async_call(
        "media_player", "media_play", {"entity_id": player}, blocking=True
    )


async def _wait_player_state(
    states: asyncio.Queue[str],
    task: asyncio.Task | None,
    predicate: Callable[[str], bool],
    timeout: float,
) -> None:
    """Wait for a queued player state matching ``predicate``.

    Returns early when ``task`` (the announcement, if any) has finished or after
    ``timeout`` seconds, so a missed state transition never stalls the caller.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (task is None or not task.done()) and (
        remaining := deadline - loop.time()
    ) > 0:
        try:
            state = await asyncio.wait_for(states.get(), min(remaining, 0.5))
        except TimeoutError:
            continue
        if predicate(state):
            return


async def _resolve_media(
    hass: HomeAssistant, content_id: str, content_type: str | None
) -> tuple[str, str]:
    """Resolve a media_content_id to an absolute (amp-reachable) URL and mime.

    Media-source ids are resolved and the result signed via
    ``async_process_play_media_url`` so the amp can fetch it from HA without a
    session. The mime is taken from the content type if it looks like one, else
    guessed from the URL (the DIDL needs a real mime for picky renderers).
    """
    if media_source.is_media_source_id(content_id):
        item = await media_source.async_resolve_media(hass, content_id, None)
        content_id = item.url
        if not content_type:
            content_type = item.mime_type
    url = async_process_play_media_url(hass, content_id)
    mime = content_type if content_type and "/" in content_type else None
    if not mime:
        mime = mimetypes.guess_type(url.split("?", 1)[0])[0] or "audio/mpeg"
    return url, mime


async def _wait_dlna_done(
    hass: HomeAssistant,
    urls: list[str],
    start_timeout: float = 15.0,
    max_wait: float = 300.0,
) -> None:
    """Wait for pushed renderers to start, then for all of them to finish.

    Polls each renderer's AVTransport state directly (no HA entity exists for
    them). Mirrors ``_wait_media_done``: a grace period to start, then end only
    after a run of samples where none is still active.
    """
    waited = 0.0
    while waited < start_timeout:
        states = [await dlna.async_transport_state(hass, u) for u in urls]
        if any(s in dlna.ACTIVE_STATES for s in states):
            break
        await asyncio.sleep(0.4)
        waited += 0.4
    else:
        return  # never started

    idle_streak = 0
    waited = 0.0
    while waited < max_wait:
        states = [await dlna.async_transport_state(hass, u) for u in urls]
        if any(s in dlna.ACTIVE_STATES for s in states):
            idle_streak = 0
        else:
            idle_streak += 1
            if idle_streak >= 2:
                return
        await asyncio.sleep(0.5)
        waited += 0.5


async def _wait_media_done(
    hass: HomeAssistant,
    renderer: str,
    start_timeout: float = 15.0,
    max_wait: float = 300.0,
) -> None:
    """Wait for a renderer to start, then finish, playing.

    Gives generous time to *start* (network renderers can buffer for several
    seconds) and only treats it as finished after a run of confirmed non-playing
    samples, so a brief buffering/paused blip mid-playback isn't mistaken for the
    end (which would restore the zones and cut the sound off).
    """
    waited = 0.0
    while waited < start_timeout:
        state = hass.states.get(renderer)
        if state and state.state == "playing":
            break
        await asyncio.sleep(0.3)
        waited += 0.3
    else:
        return  # never started — nothing to wait for

    idle_streak = 0
    waited = 0.0
    while waited < max_wait:
        state = hass.states.get(renderer)
        if state is None or state.state in _DONE_STATES:
            idle_streak += 1
            if idle_streak >= 3:
                return
        else:
            idle_streak = 0  # playing / paused / buffering — still going
        await asyncio.sleep(0.4)
        waited += 0.4


async def _async_play_notification(hass: HomeAssistant, call: ServiceCall) -> None:
    """Play a sound on chosen zones, then restore exactly what they were doing.

    Snapshots each target zone's power/source/volume/mute, overrides them to the
    notification source at the notification volume, plays the sound (through a
    given renderer — e.g. the amp's DLNA player or a Music Assistant player), then
    restores every zone as it was. The amplifier can't mix audio, so this
    *overrides* the source for the duration rather than ducking under it; the
    notification's own (louder) volume plus the restore is the closest equivalent.
    """
    entry = _resolve_entry(hass, call.data.get("hub"))
    controller = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if controller is None:
        # The action is registered at integration setup, so it exists even
        # while the amp is unreachable (entry not loaded / setup-retry).
        raise HomeAssistantError(
            f"Axium amplifier '{entry.title}' is not connected; can't play a notification."
        )

    # Target zones = explicit zones + the zones of each named preset.
    entity_ids = list(call.data.get("zones", []))
    if call.data.get("presets"):
        by_name = {p["name"]: p.get("zones", []) for p in get_presets(entry)}
        for name in call.data["presets"]:
            entity_ids.extend(by_name.get(name, []))
    zones: list[int] = []
    for eid in entity_ids:
        zone = controller.zone_for_entity_id(eid)
        if zone is not None and zone not in zones:
            zones.append(zone)
    if not zones:
        raise ServiceValidationError(
            "play_notification: no Axium zones resolved from 'zones'/'presets'."
        )

    # Notification source: explicit, else the detected internal Media Player.
    source = call.data.get("source")
    if source is None:
        detected = controller.media_sources()
        source = detected[0] if detected else SOURCE_MEDIA_PLAYER_BYTE
    # Per-zone level: an explicit 'volume' wins, else each zone's own
    # Notification/Alarm volume number (by 'type'), else the default.
    kind = call.data["type"]
    store = hass.data.get(DATA_NOTIFY_VOLUMES, {}).get(entry.entry_id, {})
    levels = {
        zone: (
            call.data["volume"]
            if "volume" in call.data
            else store.get(zone, {}).get(kind, NOTIFY_VOLUME_DEFAULTS[kind])
        )
        / 100
        for zone in zones
    }

    # A spoken 'message' becomes a TTS media-source id (validated up front so a
    # missing engine fails before any zone is overridden); an explicit
    # media_content_id is used only when no message is given.
    renderer = call.data.get("media_player")
    content_id = _tts_content_id(hass, call) or call.data.get("media_content_id")

    lock = _NOTIFY_LOCKS.setdefault(entry.entry_id, asyncio.Lock())
    async with lock:
        # Snapshot inside the lock so a queued call captures the restored state.
        snapshot = {}
        for zone in zones:
            state = controller.zone_state(zone)
            snapshot[zone] = (state.power, state.source, state.volume, state.muted)

        # Default path: announce through each zone's amp Music Assistant player.
        # MA stops its own stream, plays the clip and resumes the SAME track at
        # the same position. Pushing straight to the amp renderer instead hijacks
        # the stream under MA, which then restarts it, sees "no audio data" and
        # skips tracks. Zones whose amp has no usable MA player (none named after
        # the amp, or unavailable) fall back to the direct push.
        ma_zones: dict[str, list[int]] = {}
        push_zones: list[int] = []
        if renderer is None:
            for zone in zones:
                player = _amp_ma_player_for_zone(hass, entry, zone)
                st = hass.states.get(player) if player else None
                if st is not None and st.state not in ("unavailable", "unknown"):
                    ma_zones.setdefault(player, []).append(zone)
                else:
                    push_zones.append(zone)
        else:
            # An override renderer that doesn't exist falls back to the push.
            push_zones = list(zones)

        # On the MA path, rooms not already listening to their amp's stream
        # ("joiners") are held muted until MA has stopped the music and muted
        # again as soon as the clip ends (before MA resumes), so they hear only
        # the announcement. Rooms already listening ("listeners") keep their
        # music volume until the music stops and get it back before it resumes —
        # never a burst of music at the (louder) announcement level.
        ma_all = {zone for zone_list in ma_zones.values() for zone in zone_list}
        joiners = {
            zone
            for zone in ma_all
            if not (snapshot[zone][0] and snapshot[zone][1] in MEDIA_SOURCE_BYTES)
        }
        listeners = ma_all - joiners

        pushed_urls: list[str] = []
        notifying = hass.data.setdefault(DATA_NOTIFYING, {})
        notifying[entry.entry_id] = True
        try:
            # Override: power on, unmute, select the source, set the volume.
            for zone in zones:
                if zone in joiners:
                    await controller.async_send(CMD_MUTE, zone, MUTE_ON)
                await controller.async_activate_zone(
                    zone,
                    source,
                    None if zone in listeners else levels[zone],
                    unmute=zone not in joiners,
                )
            for zone in zones:
                await controller.async_request_zone_state(zone)

            played_via_ha = False
            if content_id and renderer and hass.states.get(renderer) is not None:
                # Optional override: route through a given HA renderer / MA player.
                await hass.services.async_call(
                    "media_player",
                    "play_media",
                    {
                        "entity_id": renderer,
                        "media_content_id": content_id,
                        "media_content_type": call.data.get(
                            "media_content_type", "music"
                        ),
                    },
                    blocking=True,
                )
                played_via_ha = True
            elif content_id:
                media_url, mime = await _resolve_media(
                    hass, content_id, call.data.get("media_content_type")
                )

                async def _push(push: list[int]) -> None:
                    """Push straight to each zone's amp renderer (no discovery)."""
                    for zone in push:
                        url = _renderer_url_for_zone(controller, entry, zone)
                        if url is None:
                            _LOGGER.warning(
                                "axium.play_notification: renderer URL unknown "
                                "for zone %s (amp IP not discovered) — no audio "
                                "there",
                                zone,
                            )
                            continue
                        try:
                            await dlna.async_push(hass, url, media_url, mime=mime)
                            pushed_urls.append(url)
                        except Exception as err:  # noqa: BLE001 - keep going
                            _LOGGER.warning(
                                "axium.play_notification: push to zone %s (%s) "
                                "failed: %s",
                                zone,
                                url,
                                err,
                            )

                async def _set_muted(group: list[int], muted: bool) -> None:
                    for zone in group:
                        await controller.async_send(
                            CMD_MUTE, zone, MUTE_ON if muted else MUTE_OFF
                        )

                async def _set_levels(group: list[int], restore: bool) -> None:
                    """Apply the announcement level, or restore the music level."""
                    for zone in group:
                        lvl = snapshot[zone][2] if restore else levels[zone]
                        if lvl is not None:
                            await controller.async_send(
                                CMD_VOLUME, zone, level_to_volume(lvl)
                            )

                async def _announce(player: str, player_zones: list[int]) -> None:
                    """Announce via the amp's MA player; push if MA fails."""
                    joining = [z for z in player_zones if z in joiners]
                    listening = [z for z in player_zones if z in listeners]
                    was_playing = (
                        st := hass.states.get(player)
                    ) is not None and st.state == "playing"
                    states: asyncio.Queue[str] = asyncio.Queue()

                    @callback
                    def _on_change(event: Event) -> None:
                        if (new := event.data.get("new_state")) is not None:
                            states.put_nowait(new.state)

                    unsub = async_track_state_change_event(hass, [player], _on_change)
                    # A live source (Spotify Connect) is paused here and resumed
                    # by us after the clip: MA's own stop would drop the Connect
                    # session for good (see ma_live_source).
                    resume_live = False
                    if was_playing and ma_live_source(st):
                        try:
                            await hass.services.async_call(
                                "media_player",
                                "media_pause",
                                {"entity_id": player},
                                blocking=True,
                            )
                            await _wait_player_state(
                                states, None, lambda s: s != "playing", 10
                            )
                            resume_live, was_playing = True, False
                        except Exception as err:  # noqa: BLE001 - announce anyway
                            _LOGGER.warning(
                                "axium.play_notification: pausing the live source "
                                "on %s failed (%s) — it may not resume",
                                player,
                                err,
                            )
                    task = hass.async_create_task(_ma_announce(hass, player, media_url))
                    try:
                        if was_playing:  # MA stops the music first
                            await _wait_player_state(
                                states, task, lambda s: s != "playing", 5
                            )
                        await _set_levels(listening, restore=False)
                        await _set_muted(joining, False)
                        await _wait_player_state(
                            states, task, lambda s: s == "playing", 15
                        )
                        await _wait_player_state(
                            states, task, lambda s: s != "playing", 300
                        )
                        await _set_muted(joining, True)
                        await _set_levels(listening, restore=True)
                        await task
                    except Exception as err:  # noqa: BLE001 - fall back to push
                        _LOGGER.warning(
                            "axium.play_notification: Music Assistant announcement "
                            "on %s failed (%s) — pushing to the amp instead",
                            player,
                            err,
                        )
                        await _set_levels(listening, restore=False)
                        await _set_muted(joining, False)
                        await _push(player_zones)
                        await _wait_pushed()
                    finally:
                        unsub()
                        if resume_live:
                            # Silence our own pushes (fallback path) first, and
                            # forget them, so the restore's stop can't cut the
                            # resumed stream.
                            own = {
                                _renderer_url_for_zone(controller, entry, z)
                                for z in player_zones
                            }
                            for url in [u for u in pushed_urls if u in own]:
                                pushed_urls.remove(url)
                                await dlna.async_stop(hass, url)
                            try:
                                await hass.services.async_call(
                                    "media_player",
                                    "media_play",
                                    {"entity_id": player},
                                    blocking=True,
                                )
                            except Exception as err:  # noqa: BLE001 - restore anyway
                                _LOGGER.warning(
                                    "axium.play_notification: resuming %s failed: %s",
                                    player,
                                    err,
                                )

                async def _wait_pushed() -> None:
                    duration = call.data.get("duration")
                    if duration is not None:
                        await asyncio.sleep(duration)
                    elif pushed_urls:
                        await _wait_dlna_done(hass, list(pushed_urls))

                await _push(push_zones)
                await asyncio.gather(
                    _wait_pushed(),
                    *(_announce(p, z) for p, z in ma_zones.items()),
                )
            else:
                _LOGGER.warning(
                    "axium.play_notification: no media_content_id — overriding "
                    "the zones without audio, then restoring"
                )
                await asyncio.sleep(call.data.get("duration") or 5)

            if played_via_ha:
                duration = call.data.get("duration")
                if duration is not None:
                    await asyncio.sleep(duration)
                else:
                    await _wait_media_done(hass, renderer)
        finally:
            # Silence any renderers we pushed to before switching sources back.
            for url in pushed_urls:
                await dlna.async_stop(hass, url)
            # Always restore each zone, even if playback errored, so a bad or
            # missing renderer can never leave a zone stuck on the notification.
            for zone in zones:
                power, prev_source, prev_level, muted = snapshot[zone]
                # Only an explicitly-off zone (power is False) is powered back
                # off; an unknown power (None) is left on rather than silenced.
                was_off = power is False
                # Restore source/volume/mute for every zone — including an
                # originally-off one — so its cached state is correct at the next
                # power-on. The turn-on bit is applied only when it should stay on.
                if prev_source is not None:
                    byte = (
                        prev_source if was_off
                        else prev_source | SOURCE_FLAG_TURN_ON
                    )
                    await controller.async_send(CMD_SOURCE, zone, byte)
                if prev_level is not None:
                    await controller.async_send(
                        CMD_VOLUME, zone, level_to_volume(prev_level)
                    )
                if muted is not None:
                    await controller.async_send(
                        CMD_MUTE, zone, MUTE_ON if muted else MUTE_OFF
                    )
                if was_off:
                    await controller.async_send(CMD_POWER, zone, POWER_OFF)
            for zone in zones:
                await controller.async_request_zone_state(zone)
            notifying[entry.entry_id] = False


async def _async_restart_spotify_connect(hass: HomeAssistant, call: ServiceCall) -> None:
    """Reload Music Assistant's Spotify Connect plugin (see connect_guard.py)."""
    from .connect_guard import async_reload_spotify_connect

    try:
        await async_reload_spotify_connect(hass)
    except HomeAssistantError:
        raise
    except Exception as err:
        raise HomeAssistantError(
            f"Reloading the Spotify Connect plugin failed: {err}"
        ) from err


def async_register_services(hass: HomeAssistant) -> None:
    """Register the alarm services once."""
    if hass.services.has_service(DOMAIN, SERVICE_SET_ALARM):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESTART_SPOTIFY_CONNECT,
        partial(_async_restart_spotify_connect, hass),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_ALARM,
        partial(_async_set_alarm, hass),
        schema=_SET_ALARM_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_ALARM,
        partial(_async_remove_alarm, hass),
        schema=_REMOVE_ALARM_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_QUICKPLAY,
        partial(_async_set_quickplay, hass),
        schema=_SET_QUICKPLAY_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_PLAY_NOTIFICATION,
        partial(_async_play_notification, hass),
        schema=_PLAY_NOTIFICATION_SCHEMA,
    )
