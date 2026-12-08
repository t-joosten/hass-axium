"""Restart Music Assistant's Spotify Connect plugin when its engine gets stuck.

Seen 2026-12-07/08 (MA 2.10.15, Soloist engine 2.0.0.1): the phone connects
("Spotify Connect session active"), the engine claims to play, but its
position never moves and it never reports the ``playing`` status MA waits
for — so MA never starts the amp stream, and the room stays silent. A reload of
the plugin (fresh engine + audio sink) fixed it at once.

MA's API doesn't expose the engine state, so the guard follows the Music
Assistant add-on log through the Supervisor (only on HA OS / Supervised). With
the plugin's log level on **Debug**, the engine reports
``playing <uri> "<title>" by "<artist>" [m:ss / m:ss]`` every 10 s. Three such
reports in a row with the same position (~20 s) while MA's player is not
playing that live source = stuck → reload the plugin through Home Assistant's
own Music Assistant connection (``config/providers/reload``). If MA *is*
playing the source, a frozen position is the amp stream's problem and the
stream watchdog's job, so the guard leaves it alone.

``axium.restart_spotify_connect`` does the same reload by hand.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
import os
import re
import time

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from .helpers import ma_player_by_name
from .services import ma_live_source

_LOGGER = logging.getLogger(__name__)

# Consecutive "playing" reports with an unchanged position that count as stuck.
FROZEN_REPORTS = 3
# Never reload the plugin more often than this.
COOLDOWN = 300.0
# The follow endpoint first replays the log's tail: skip lines older than this.
MAX_LINE_AGE = 60.0
# Wait before reconnecting to the log after an error / end of stream.
RETRY_DELAY = 30.0
# A plugin reload restarts the engine; MA answers when it's done (~5-20 s).
RELOAD_TIMEOUT = 120.0

EVENT_CONNECT_RESTARTED = "axium_spotify_connect_restarted"
MA_DOMAIN = "music_assistant"
CONNECT_DOMAIN = "spotify_connect"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_TIMESTAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# "[Spotify Connect/Axium 1] 2026-12-08 13:25:43.902: playing spotify:track:x ... [0:59 / 3:01]"
_STATUS = re.compile(
    r"\[Spotify Connect/(?P<name>[^\]]+)\] \S+ \S+: (?P<what>\S+)"
    r"(?: (?P<uri>\S+).*\[(?P<pos>[\d:]+) / [\d:]+\])?"
)


def clean_line(line: str) -> str:
    """Strip the add-on log's colour codes."""
    return _ANSI.sub("", line).rstrip()


def line_age(line: str, now: datetime) -> float | None:
    """Seconds since a log line's (naive, local) timestamp; None if it has none."""
    match = _TIMESTAMP.match(line)
    if not match:
        return None
    try:
        stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return (now - stamp).total_seconds()


class StuckDetector:
    """Spot an engine that keeps reporting "playing" at one frozen position."""

    def __init__(self, frozen_reports: int = FROZEN_REPORTS) -> None:
        """Track the last report per Connect device name."""
        self._frozen_reports = frozen_reports
        self._last: dict[str, tuple[str, str, int]] = {}

    def feed(self, line: str) -> str | None:
        """Process one log line; return the device name once it is stuck."""
        match = _STATUS.search(line)
        if not match:
            return None
        name = match.group("name")
        if match.group("what") == "volume":
            return None  # says nothing about playback
        if match.group("what") != "playing" or not match.group("pos"):
            # any other engine report (paused, became/no longer active device,
            # ...) starts the count over
            self._last.pop(name, None)
            return None
        key = (match.group("uri"), match.group("pos"))
        uri, pos, count = self._last.get(name, ("", "", 0))
        count = count + 1 if (uri, pos) == key else 1
        self._last[name] = (key[0], key[1], count)
        if count >= self._frozen_reports:
            self._last.pop(name, None)
            return name
        return None


def _ma_client(hass: HomeAssistant):
    """Home Assistant's own Music Assistant client, if MA is set up."""
    for entry in hass.config_entries.async_entries(MA_DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            data = getattr(entry, "runtime_data", None)
            if (mass := getattr(data, "mass", None)) is not None:
                return mass
    return None


async def async_reload_spotify_connect(hass: HomeAssistant) -> list[str]:
    """Reload every Spotify Connect plugin instance in Music Assistant."""
    mass = _ma_client(hass)
    if mass is None:
        raise HomeAssistantError("Music Assistant is not set up or not loaded")
    instances = [
        prov.instance_id
        for prov in getattr(mass, "providers", [])
        if getattr(prov, "domain", None) == CONNECT_DOMAIN
    ] or [CONNECT_DOMAIN]
    for instance_id in instances:
        async with asyncio.timeout(RELOAD_TIMEOUT):
            await mass.send_command(
                "config/providers/reload", instance_id=instance_id
            )
    return instances


class ConnectGuard:
    """Follow the MA add-on log and reload a stuck Spotify Connect plugin."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Set up the guard (call ``start`` to run it)."""
        self.hass = hass
        self._detector = StuckDetector()
        self._task: asyncio.Task | None = None
        self._last_reload = 0.0

    def start(self) -> None:
        """Run in the background; only where a Supervisor is available."""
        if "hassio" not in self.hass.config.components and not os.environ.get(
            "SUPERVISOR"
        ):
            _LOGGER.debug("No Supervisor: Spotify Connect guard disabled")
            return
        self._task = self.hass.async_create_background_task(
            self._run(), "axium_spotify_connect_guard"
        )

    @callback
    def stop(self) -> None:
        """Stop following the log."""
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def _supervisor(self) -> tuple[aiohttp.ClientSession, str, dict[str, str]]:
        """Session, base URL and headers to reach the Supervisor API.

        Home Assistant's own transport first: since ~2026-11 Core talks to the
        Supervisor over a Unix socket, and a call with ``SUPERVISOR_TOKEN``
        over TCP raises the "Deprecated use of the Supervisor API token"
        repair (stops working in 2027.6). Older Core without that transport:
        the token is the only way there (and raises no repair).
        """
        try:
            from homeassistant.components.hassio.handler import (  # noqa: PLC0415
                get_supervisor_connection,
            )
        except ImportError:
            get_supervisor_connection = None
        if get_supervisor_connection is not None:
            conn = get_supervisor_connection(self.hass)
            headers = {**conn.auth_headers, "X-Hass-Source": "custom_components.axium"}
            return conn.session, str(conn.base_url).rstrip("/"), headers
        base = f"http://{os.environ['SUPERVISOR']}"
        headers = {"Authorization": f"Bearer {os.environ.get('SUPERVISOR_TOKEN', '')}"}
        return async_get_clientsession(self.hass), base, headers

    async def _addon_slug(self) -> str | None:
        """The running Music Assistant add-on (stable or beta)."""
        session, base, headers = self._supervisor()
        async with session.get(f"{base}/addons", headers=headers) as resp:
            resp.raise_for_status()
            body = await resp.json()
        addons = (body.get("data") or {}).get("addons") or []
        candidates = [
            addon
            for addon in addons
            if re.search(r"(^|_)music_assistant(_beta)?$", addon.get("slug", ""))
        ]
        candidates.sort(key=lambda addon: addon.get("state") != "started")
        return candidates[0]["slug"] if candidates else None

    async def _run(self) -> None:
        while True:
            delay = RETRY_DELAY
            try:
                slug = await self._addon_slug()
                if slug is None:
                    _LOGGER.debug("No Music Assistant add-on: guard idle")
                    delay = 600
                else:
                    await self._follow(slug)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - keep guarding
                _LOGGER.debug("Spotify Connect guard: log follow failed: %s", err)
            await asyncio.sleep(delay)

    async def _follow(self, slug: str) -> None:
        session, base, headers = self._supervisor()
        async with session.get(
            f"{base}/addons/{slug}/logs/follow",
            headers=headers,
            # the shared session's default 5-minute total timeout would cut
            # the endless follow stream
            timeout=aiohttp.ClientTimeout(total=None, sock_read=None),
        ) as resp:
            resp.raise_for_status()
            _LOGGER.debug("Spotify Connect guard: following the %s add-on log", slug)
            buffer = b""
            async for chunk in resp.content.iter_any():
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for raw in lines:
                    await self._handle_line(clean_line(raw.decode("utf-8", "replace")))
                if len(buffer) > 65536:  # a runaway line: drop it
                    buffer = b""

    async def _handle_line(self, line: str) -> None:
        age = line_age(line, dt_util.now().replace(tzinfo=None))
        if age is None or age > MAX_LINE_AGE:
            return
        name = self._detector.feed(line)
        if name is None:
            return
        player = ma_player_by_name(self.hass, name)
        state = self.hass.states.get(player) if player else None
        if state is not None and state.state == "playing" and ma_live_source(state):
            # MA streams the session: a frozen engine there is the amp
            # stream's problem (stream watchdog), not a stuck start
            return
        if time.monotonic() - self._last_reload < COOLDOWN:
            return
        self._last_reload = time.monotonic()
        _LOGGER.warning(
            "Spotify Connect on %s is stuck (the engine reports playing but its "
            "position doesn't move and Music Assistant never starts the stream) "
            "— reloading the Spotify Connect plugin",
            name,
        )
        try:
            await async_reload_spotify_connect(self.hass)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Reloading the Spotify Connect plugin failed: %s", err)
            return
        self.hass.bus.async_fire(EVENT_CONNECT_RESTARTED, {"device": name})


@callback
def async_setup_connect_guard(hass: HomeAssistant) -> Callable[[], None]:
    """Start the guard; returns its stop callback."""
    guard = ConnectGuard(hass)
    guard.start()
    return guard.stop
