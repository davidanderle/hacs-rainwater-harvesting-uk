"""The Rain Director integration."""

from __future__ import annotations

import homeassistant.helpers.config_validation as cv
from homeassistant.core import HomeAssistant

from .const import DOMAIN, PLATFORMS
from .coordinator import (
    RainDirectorConfigEntry,
    RainDirectorCoordinator,
    latched_store,
    water_store,
)

# UI/config-entry only -- no YAML configuration is supported. This also
# gives anyone who tries to configure it via YAML a clear repair/error
# message instead of the integration silently doing nothing.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: RainDirectorConfigEntry) -> bool:
    """Set up Rain Director from a config entry."""
    coordinator = RainDirectorCoordinator(hass, entry)
    await coordinator.async_load_totals()
    await coordinator.async_load_latched()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await coordinator.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RainDirectorConfigEntry) -> bool:
    """Unload a config entry."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_stop()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: RainDirectorConfigEntry) -> None:
    """Delete the entry's saved values once the entry itself is deleted."""
    await water_store(hass, entry.entry_id).async_remove()
    await latched_store(hass, entry.entry_id).async_remove()
