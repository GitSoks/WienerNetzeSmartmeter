"""Button platform for Wiener Netze Smartmeter manual refresh."""
from __future__ import annotations

from homeassistant import config_entries, core
from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import WNSMDataUpdateCoordinator, build_device_info


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities,
) -> None:
    """Set up button entities from a config entry."""
    coordinator: WNSMDataUpdateCoordinator = getattr(config_entry, "runtime_data", None) or hass.data[DOMAIN][config_entry.entry_id]
    entities = [
        WNSMRefreshButton(coordinator, zp["zaehlpunktnummer"])
        for zp in coordinator.zaehlpunkte_config
    ]
    async_add_entities(entities)


class WNSMRefreshButton(CoordinatorEntity[WNSMDataUpdateCoordinator], ButtonEntity):
    """Button triggering an immediate coordinator data refresh."""

    _attr_has_entity_name = True
    _attr_translation_key = "refresh"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:refresh"

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator)
        self.zaehlpunkt = zaehlpunkt
        self._attr_unique_id = f"{zaehlpunkt}_refresh"

    @property
    def device_info(self) -> DeviceInfo:
        attrs = {}
        if self.coordinator.data and self.zaehlpunkt in self.coordinator.data:
            attrs = self.coordinator.data[self.zaehlpunkt].get("attributes") or {}
        return build_device_info(self.zaehlpunkt, attrs)

    async def async_press(self) -> None:
        """Handle button press by refreshing coordinator data."""
        await self.coordinator.async_request_refresh()
