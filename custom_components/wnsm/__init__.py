"""Set up the Wiener Netze SmartMeter Integration component."""
from __future__ import annotations

from homeassistant import config_entries, core

from .const import DOMAIN, PLATFORMS
from .coordinator import WNSMDataUpdateCoordinator


async def _async_update_listener(
    hass: core.HomeAssistant,
    entry: config_entries.ConfigEntry,
) -> None:
    """Reload entry when options or reauth credentials change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(
    hass: core.HomeAssistant,
    entry: config_entries.ConfigEntry,
) -> bool:
    """Set up platform from a ConfigEntry."""
    hass.data.setdefault(DOMAIN, {})
    coordinator = WNSMDataUpdateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    hass.data[DOMAIN][entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(
    hass: core.HomeAssistant,
    entry: config_entries.ConfigEntry,
) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok
