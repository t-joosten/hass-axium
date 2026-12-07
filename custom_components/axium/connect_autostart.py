"""Turn chosen rooms on when a Spotify Connect session starts playing.

Spotify Connect plays through an amp's Music Assistant player, but the amp only
outputs it in rooms that are powered and on its Media Player source. Picking
the "Axium 1" device in the Spotify app therefore played nothing until someone
also switched a room on. The options flow's "Spotify Connect rooms" step stores
a list of zones (``CONF_CONNECT_ZONES``); when an amp's MA player starts playing
a live source (``services.ma_live_source``) while NONE of that amp's rooms is
on its stream, the configured rooms of that amp are powered on and routed to
the Media Player.

The "no room listening" rule is what keeps this to a real start: a Spotify
pause/resume, the announcement pause→resume and the stream watchdog's restart
all happen with rooms already listening, so they never re-enable a room the
user switched off. Rooms someone turned off mid-session stay off; after the
last room is off, the next Spotify play brings the configured rooms back.
"""

from __future__ import annotations

from collections.abc import Callable
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback

from .const import DATA_NOTIFYING, MEDIA_SOURCE_BYTES, ZONE_KEY
from .controller import AxiumController
from .helpers import get_connect_zones, get_zones
from .services import _amp_ma_player_for_zone, ma_live_source

_LOGGER = logging.getLogger(__name__)

# The amp's internal Media Player source, if the amp hasn't reported its list.
_DEFAULT_MEDIA_SOURCE = 0x12


def is_connect_start(old_state, new_state) -> bool:
    """True when a player goes to playing a live source from anything else."""
    if new_state is None or new_state.state != "playing":
        return False
    if not ma_live_source(new_state):
        return False
    return not (
        old_state is not None
        and old_state.state == "playing"
        and ma_live_source(old_state)
    )


@callback
def async_setup_connect_autostart(
    hass: HomeAssistant, entry: ConfigEntry, controller: AxiumController
) -> Callable[[], None]:
    """Listen for Spotify Connect starts; returns the unsubscribe callback."""

    def _listening(zone: int) -> bool:
        state = controller.zone_state(zone)
        return bool(state.power) and state.source in MEDIA_SOURCE_BYTES

    async def _start(player: str) -> None:
        wanted = set(get_connect_zones(entry))
        if not wanted or not controller.available:
            return
        if hass.data.get(DATA_NOTIFYING, {}).get(entry.entry_id):
            return
        amp_zones = [
            item[ZONE_KEY]
            for item in get_zones(entry)
            if _amp_ma_player_for_zone(hass, entry, item[ZONE_KEY]) == player
        ]
        if not amp_zones or any(_listening(z) for z in amp_zones):
            return
        targets = [
            z for z in amp_zones if controller.zone_entity_id(z) in wanted
        ]
        if not targets:
            return
        sources = controller.media_sources()
        source = sources[0] if sources else _DEFAULT_MEDIA_SOURCE
        _LOGGER.info(
            "Axium: Spotify Connect started on %s — turning on zones %s",
            player,
            targets,
        )
        for zone in targets:
            await controller.async_activate_zone(zone, source)
        # The amp doesn't echo a set: read the rooms back so HA shows them on.
        for zone in targets:
            await controller.async_request_zone_state(zone)

    @callback
    def _event_filter(event_data) -> bool:
        return str(event_data.get("entity_id", "")).startswith("media_player.")

    @callback
    def _handle(event: Event) -> None:
        if not get_connect_zones(entry):
            return
        data = event.data
        if not is_connect_start(data.get("old_state"), data.get("new_state")):
            return
        hass.async_create_background_task(
            _start(data["entity_id"]), "axium_connect_autostart"
        )

    return hass.bus.async_listen(
        EVENT_STATE_CHANGED, _handle, event_filter=_event_filter
    )
