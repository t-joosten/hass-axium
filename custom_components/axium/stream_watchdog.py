"""Restart an amp's Music Assistant stream that silently died.

Music Assistant streams to each amp's DLNA renderer. When that link breaks (a
network blip, an HA/MA restart, a lost UPnP subscription) MA can keep
reporting its amp player as ``playing`` for hours while the amp has nothing —
the rooms are on the Media Player source but silent, and nothing in HA looks
wrong. Seen on hardware 2026-10-04/05.

Every check, for each amp that has a room listening to its stream and whose MA
player claims to be playing, ask the amp itself (UPnP ``GetTransportInfo`` on
all its renderers — they alias one stream, and which index MA uses varies). If
none is playing for ``DEAD_CHECKS`` checks in a row, restart the stream.

The renderer can also claim PLAYING/TRANSITIONING while no audio comes out: on
2026-11-30 a Spotify Connect start sat silent for 3m45s without the renderer
ever reporting a problem. The amp's own elapsed-time pushes (0x3E, ~1/s, only
while its player outputs audio — ``controller.media_progress_age``) catch that:
MA playing for ``STALL_SECONDS`` with no advancing position on the amp's
listening rooms counts as dead too. To bound a false positive (an amp that never
pushes positions), a stall only triggers another restart once the position has
advanced again since the previous stall-restart.

Restart the way that works: ``media_stop``, wait until MA really stopped (a
``media_play`` sent too early is dropped), then ``media_play``. A live source
(Spotify Connect) is PAUSED instead of stopped — an MA-side stop drops the
Connect session for good (``services.ma_live_source``); pause→play restarts the
amp's stream in ~1.6 s and keeps the session. Rate-limited per player, and quiet
while/just after a notification (which legitimately takes the renderer over).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import dlna
from .const import DATA_NOTIFYING, MEDIA_SOURCE_BYTES, ZONE_KEY
from .controller import AxiumController
from .helpers import get_zones
from .services import _amp_ma_player_for_zone, _renderer_url_for_zone, ma_live_source

_LOGGER = logging.getLogger(__name__)

CHECK_INTERVAL = timedelta(seconds=30)
DEAD_CHECKS = 2  # consecutive "amp has nothing" checks before acting
COOLDOWN = 300.0  # seconds between recoveries of the same player
QUIET_AFTER_NOTIFY = 60.0  # seconds to stay out of the way after a notification
RENDERERS_PER_AMP = 8
STALL_SECONDS = 30.0  # MA "playing" this long with no amp position progress = stalled
_STOP_WAIT = 15.0  # max seconds to wait for MA to leave "playing" after a stop


def amp_renderer_urls(zone_url: str) -> list[str]:
    """All AVTransport control URLs of the amp that ``zone_url`` belongs to."""
    base = zone_url.rsplit("av_transport_ctrl", 1)[0] + "av_transport_ctrl"
    return [f"{base}{i}" for i in range(RENDERERS_PER_AMP)]


def stream_is_dead(states: list[str | None]) -> bool:
    """True when the amp answered and none of its renderers is playing.

    All-unreachable (every state None) is NOT "dead": we can't tell, and a
    restart wouldn't help an amp we can't reach.
    """
    if all(state is None for state in states):
        return False
    return not any(state in dlna.ACTIVE_STATES for state in states)


def stream_is_stalled(
    playing_for: float, progress_age: float | None, progress_since_fix: bool
) -> bool:
    """True when MA has been "playing" a while but the amp outputs nothing.

    ``playing_for``: seconds MA's player has been "playing"; ``progress_age``:
    seconds since the amp's elapsed time last advanced on the listening rooms
    (None = never seen); ``progress_since_fix``: False after a stall-restart
    until the position advances again.
    """
    if playing_for < STALL_SECONDS or not progress_since_fix:
        return False
    return progress_age is None or progress_age > STALL_SECONDS


class StreamWatchdog:
    """Per-entry watchdog; call ``async_check`` periodically."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, controller: AxiumController
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._controller = controller
        self._dead: dict[str, int] = {}  # player -> consecutive dead checks
        self._last_fix: dict[str, float] = {}  # player -> monotonic time
        self._stall_fixed: set[str] = set()  # stall-restarted, no progress since
        self._last_notify = float("-inf")
        self._running = False

    def _listening(self) -> dict[str, tuple[str, list[int]]]:
        """MA player -> (one renderer URL, listening zones), per listened-to amp."""
        out: dict[str, tuple[str, list[int]]] = {}
        for item in get_zones(self._entry):
            zone = item[ZONE_KEY]
            state = self._controller.zone_state(zone)
            if not (state.power and state.source in MEDIA_SOURCE_BYTES):
                continue
            player = _amp_ma_player_for_zone(self._hass, self._entry, zone)
            if not player:
                continue
            if player in out:
                out[player][1].append(zone)
                continue
            url = _renderer_url_for_zone(self._controller, self._entry, zone)
            if url:
                out[player] = (url, [zone])
        return out

    async def async_check(self, _now: datetime | None = None) -> None:
        """One watchdog pass (never raises)."""
        if self._running or not self._controller.available:
            return
        if self._hass.data.get(DATA_NOTIFYING, {}).get(self._entry.entry_id):
            self._last_notify = time.monotonic()
            self._dead.clear()
            return
        if time.monotonic() - self._last_notify < QUIET_AFTER_NOTIFY:
            return
        self._running = True
        try:
            await self._check()
        except Exception:  # noqa: BLE001 - a watchdog must never break the entry
            _LOGGER.exception("Axium stream watchdog check failed")
        finally:
            self._running = False

    async def _check(self) -> None:
        listening = self._listening()
        for player in list(self._dead):
            if player not in listening:
                self._dead.pop(player)
        for player, (url, zones) in listening.items():
            st = self._hass.states.get(player)
            if st is None or st.state != "playing":
                self._dead.pop(player, None)
                continue
            age = self._controller.media_progress_age(zones)
            if age is not None and age < STALL_SECONDS:
                self._stall_fixed.discard(player)  # the amp plays (again)
            playing_for = (dt_util.utcnow() - st.last_changed).total_seconds()
            stalled = stream_is_stalled(
                playing_for, age, player not in self._stall_fixed
            )
            if not stalled:
                states = await asyncio.gather(
                    *(
                        dlna.async_transport_state(self._hass, u)
                        for u in amp_renderer_urls(url)
                    )
                )
                if not stream_is_dead(list(states)):
                    self._dead.pop(player, None)
                    continue
            self._dead[player] = self._dead.get(player, 0) + 1
            if self._dead[player] < DEAD_CHECKS:
                continue
            now = time.monotonic()
            if now - self._last_fix.get(player, float("-inf")) < COOLDOWN:
                continue
            self._dead.pop(player, None)
            self._last_fix[player] = now
            if stalled:
                self._stall_fixed.add(player)
            self._hass.async_create_task(self._recover(player, stalled))

    async def _recover(self, player: str, stalled: bool = False) -> None:
        """Stop (pause a live source), wait until MA really stopped, then play."""
        live = ma_live_source(self._hass.states.get(player))
        _LOGGER.warning(
            "Axium: %s reports playing but the amp %s — restarting it%s",
            player,
            "outputs no audio" if stalled else "receives no stream",
            " (pause/play: live source)" if live else "",
        )
        try:
            await self._hass.services.async_call(
                "media_player",
                "media_pause" if live else "media_stop",
                {"entity_id": player},
                blocking=True,
            )
            waited = 0.0
            while waited < _STOP_WAIT:
                st = self._hass.states.get(player)
                if st is None or st.state != "playing":
                    break
                await asyncio.sleep(0.5)
                waited += 0.5
            await asyncio.sleep(1)
            await self._hass.services.async_call(
                "media_player", "media_play", {"entity_id": player}, blocking=True
            )
        except Exception as err:  # noqa: BLE001 - a recovery must never raise
            _LOGGER.warning("Axium: restarting the stream on %s failed: %s", player, err)


def async_setup_stream_watchdog(
    hass: HomeAssistant, entry: ConfigEntry, controller: AxiumController
) -> Callable[[], None]:
    """Start the watchdog; returns the unsubscribe callback."""
    watchdog = StreamWatchdog(hass, entry, controller)
    return async_track_time_interval(hass, watchdog.async_check, CHECK_INTERVAL)
