"""Data coordinator for the Rain Director RS485 bus.

The EW11A bridge exposes the bus as a raw TCP stream -- the same one
you'd get from `nc <host> <port>` -- pushing every message on the bus
the instant it happens. There's nothing to poll and no request/response
protocol to drive from a timer, so (like the BLE coordinator in this
author's other integration, which faces the same "advertisements just
arrive" shape) this coordinator sets `update_interval=None` and instead
keeps a persistent connection open in the background for as long as the
config entry is loaded, feeding every line through the protocol decoder
and pushing a new snapshot to Home Assistant only when something an
entity cares about actually changed.

Reconnection uses exponential backoff (5s, 10s, 20s, ... capped at 60s)
so a WiFi blip or an EW11A reboot doesn't spin the loop. The backoff starts
over once a connection has delivered data. The bus is never quiet for long,
so a connection that goes silent is treated as lost: a bridge that loses
power doesn't close its TCP connection, and would otherwise look alive forever.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import replace

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import CONF_TANK_LITRES, DEFAULT_TANK_LITRES, DOMAIN
from .protocol import (
    BusFrameDecoder,
    RainDirectorData,
    clear_live,
    latched_values,
    restore_latched,
)
from .water import WaterMeter, WaterTotals

_LOGGER = logging.getLogger(__name__)

_RECONNECT_DELAY_INITIAL = 5
_RECONNECT_DELAY_MAX = 60
_READ_CHUNK = 4096
_CONNECT_TIMEOUT = 10
_READ_TIMEOUT = 30

# Water totals are written to .storage a little after they change rather
# than on every 1% step; HA also flushes pending writes on shutdown.
_STORAGE_VERSION = 1
_SAVE_DELAY = 30

# Latched values (commissioning data, last display/action) change rarely and
# are worth far more than a few seconds of write-avoidance: a hard power cut
# loses anything still pending, and those messages are never re-sent. So
# they are written almost immediately; the short delay just merges a burst.
_LATCH_SAVE_DELAY = 2

# The bridge has been observed to terminate frames with a bare '\r',
# which plain line iteration does not split on (only '\n' does) -- so
# split on either, same as the original sniffer script's iter_lines().
_LINE_SPLIT_RE = re.compile(r"[\r\n]")


type RainDirectorConfigEntry = ConfigEntry[RainDirectorCoordinator]


def water_store(hass: HomeAssistant, entry_id: str) -> Store[dict]:
    """Store holding an entry's running litre totals."""
    return Store(hass, _STORAGE_VERSION, f"{DOMAIN}.{entry_id}.water")


def latched_store(hass: HomeAssistant, entry_id: str) -> Store[dict]:
    """Store holding an entry's last known rarely-sent values."""
    return Store(hass, _STORAGE_VERSION, f"{DOMAIN}.{entry_id}.latched")


class RainDirectorCoordinator(DataUpdateCoordinator[RainDirectorData]):
    """Owns the TCP connection to the EW11A and the decoded bus state."""

    config_entry: RainDirectorConfigEntry

    def __init__(self, hass: HomeAssistant, entry: RainDirectorConfigEntry) -> None:
        """Initialize coordinator."""
        self.host: str = entry.data[CONF_HOST]
        self.port: int = entry.data[CONF_PORT]
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self.host}",
            update_interval=None,
        )
        self.data = RainDirectorData()
        self._decoder = BusFrameDecoder()
        self._task: asyncio.Task | None = None
        self._outage_logged = False

        # Running litre totals, kept in their own store (not entity state)
        # so they survive restarts AND integration reloads -- Reconfigure
        # reloads the entry, and the totals must carry straight through.
        # Entries created before the tank volume option existed have no value.
        self.meter = WaterMeter(entry.data.get(CONF_TANK_LITRES, DEFAULT_TANK_LITRES))
        self._store = water_store(hass, entry.entry_id)

        # Last known value of the rarely-sent messages (see LATCHED_FIELDS),
        # in a separate store from the water totals so neither format has to
        # change when the other does.
        self._latched_store = latched_store(hass, entry.entry_id)

    @property
    def tank_litres(self) -> float:
        """Configured usable tank volume in litres."""
        return self.meter.tank_litres

    async def async_load_totals(self) -> None:
        """Restore the saved water totals. Call before async_start()."""
        self.meter.totals = WaterTotals.from_dict(await self._store.async_load())

    def _water_data(self) -> dict[str, float]:
        return self.meter.totals.to_dict()

    async def async_load_latched(self) -> None:
        """Put back the last known value of the rarely-sent messages.

        Call before async_start() and before the entities are created, so
        they have something to show from the very first moment.
        """
        self.data = restore_latched(self.data, await self._latched_store.async_load())

    def _latched_data(self) -> dict[str, str | None]:
        return latched_values(self.data)

    async def async_start(self) -> None:
        """Start the background connection task."""
        self._task = self.config_entry.async_create_background_task(
            self.hass, self._run(), name=f"{self.name}_reader"
        )

    async def async_stop(self) -> None:
        """Cancel the background task and wait for it to finish."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # Flush any pending delayed write so nothing is lost on unload/reload.
        await self._store.async_save(self._water_data())
        await self._latched_store.async_save(self._latched_data())

    async def _async_update_data(self) -> RainDirectorData:
        # update_interval=None means this is never called on a timer --
        # it only exists to satisfy DataUpdateCoordinator's interface.
        return self.data

    async def _run(self) -> None:
        """Connect, read until the connection drops, then retry with backoff."""
        delay = _RECONNECT_DELAY_INITIAL
        while True:
            try:
                await self._connect_and_read()
            except OSError as err:  # includes TimeoutError
                self._log_outage(err)
            except Exception:  # never let one bad message end the task for good
                _LOGGER.exception("Unexpected error reading from the EW11A; reconnecting")
            if self.data.connected:  # it delivered data, so start the backoff over
                delay = _RECONNECT_DELAY_INITIAL
            self._set_connected(False)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RECONNECT_DELAY_MAX)

    def _log_outage(self, err: OSError) -> None:
        """Warn once per outage; the retries that follow only log at debug level."""
        level = logging.DEBUG if self._outage_logged else logging.WARNING
        self._outage_logged = True
        _LOGGER.log(
            level,
            "Connection to EW11A at %s:%s lost: %s",
            self.host,
            self.port,
            err or type(err).__name__,
        )

    async def _connect_and_read(self) -> None:
        """Read until the connection fails. Never returns normally."""
        _LOGGER.debug("Connecting to EW11A at %s:%s", self.host, self.port)
        async with asyncio.timeout(_CONNECT_TIMEOUT):
            reader, writer = await asyncio.open_connection(self.host, self.port)
        try:
            buffer = ""
            synced = False
            while True:
                try:
                    async with asyncio.timeout(_READ_TIMEOUT):
                        chunk = await reader.read(_READ_CHUNK)
                except TimeoutError as err:
                    raise OSError(f"no bus traffic for {_READ_TIMEOUT}s") from err
                if not chunk:
                    raise OSError("EW11A closed the connection")
                # Only now: an accepted connection alone doesn't prove the bus is alive.
                self._set_connected(True)
                buffer += chunk.decode("ascii", errors="ignore")

                if not synced:
                    # We may have joined mid-line; drop up to the first line break.
                    first_break = _LINE_SPLIT_RE.search(buffer)
                    if first_break is None:
                        continue
                    buffer = buffer[first_break.end():]
                    synced = True

                *lines, buffer = _LINE_SPLIT_RE.split(buffer)
                for line in lines:
                    self._handle_line(line.strip())
        finally:
            writer.close()

    def _handle_line(self, line: str) -> None:
        if not line:
            return
        new_data, notices = self._decoder.process_line(line, self.data)
        for notice in notices:
            _LOGGER.warning("%s", notice)
        if new_data is not None:
            if self.meter.update(new_data.tank_level, new_data.led_flags, new_data.mode_code):
                self._store.async_delay_save(self._water_data, _SAVE_DELAY)
            if latched_values(new_data) != latched_values(self.data):
                self._latched_store.async_delay_save(self._latched_data, _LATCH_SAVE_DELAY)
            self.async_set_updated_data(new_data)

    def _set_connected(self, connected: bool) -> None:
        if self.data.connected == connected:
            return
        if connected:
            _LOGGER.log(
                logging.INFO if self._outage_logged else logging.DEBUG,
                "Receiving bus traffic from EW11A at %s:%s",
                self.host,
                self.port,
            )
            self._outage_logged = False
            self.async_set_updated_data(replace(self.data, connected=True))
            return
        # Whatever happened while we weren't listening is unknown: drop the live
        # values, so the first level after reconnecting is only a new baseline.
        self.meter.reset_baseline()
        self._decoder.reset_connection()
        self.async_set_updated_data(replace(clear_live(self.data), connected=False))
