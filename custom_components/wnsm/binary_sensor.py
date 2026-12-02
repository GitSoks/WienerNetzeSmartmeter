"""Binary sensor platform for Wiener Netze Smartmeter stale-data monitoring."""
from __future__ import annotations

from datetime import timezone
from typing import Any

from homeassistant import config_entries, core
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .AsyncSmartmeter import AsyncSmartmeter
from .const import DEFAULT_STALE_THRESHOLD_HOURS, DOMAIN
from .coordinator import WNSMDataUpdateCoordinator, build_device_info


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities,
) -> None:
    """Set up binary sensors from a config entry."""
    coordinator: WNSMDataUpdateCoordinator = (
        getattr(config_entry, "runtime_data", None) or hass.data[DOMAIN][config_entry.entry_id]
    )
    entities = [
        WNSMDataStaleBinarySensor(coordinator, zp["zaehlpunktnummer"])
        for zp in coordinator.zaehlpunkte_config
    ]
    async_add_entities(entities)


class WNSMDataStaleBinarySensor(CoordinatorEntity[WNSMDataUpdateCoordinator], BinarySensorEntity):
    """Diagnostic binary sensor flagging missing or stale meter readings (>72h)."""

    _attr_has_entity_name = True
    _attr_translation_key = "data_stale"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator)
        self.zaehlpunkt = zaehlpunkt
        self._attr_unique_id = f"{zaehlpunkt}_data_stale"

    def _entry(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return self.coordinator.data.get(self.zaehlpunkt, {})

    def _entry_attrs(self) -> dict[str, Any]:
        return dict(self._entry().get("attributes") or {})

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.zaehlpunkt, self._entry_attrs())

    @property
    def available(self) -> bool:
        return super().available and self.zaehlpunkt in (self.coordinator.data or {})

    def _hours_since_last_reading(self) -> float | None:
        raw_ts = self._entry_attrs().get("last_reading_at")
        if not raw_ts:
            return None
        parsed = dt_util.parse_datetime(str(raw_ts))
        if parsed is None:
            return None
        utc_ts = parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        delta_seconds = (dt_util.utcnow() - utc_ts).total_seconds()
        return max(0.0, delta_seconds / 3600.0)

    @property
    def is_on(self) -> bool:
        if self.zaehlpunkt not in (self.coordinator.data or {}):
            return False
        attrs = self._entry_attrs()
        if not AsyncSmartmeter.is_active(attrs):
            return False
        age_hours = self._hours_since_last_reading()
        if age_hours is None:
            return True
        return age_hours > DEFAULT_STALE_THRESHOLD_HOURS

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._entry_attrs()
        result: dict[str, Any] = {
            "stale_threshold_hours": DEFAULT_STALE_THRESHOLD_HOURS,
        }
        if "last_reading_at" in attrs:
            result["last_reading_at"] = attrs["last_reading_at"]
        age_hours = self._hours_since_last_reading()
        if age_hours is not None:
            result["hours_since_last_reading"] = round(age_hours, 1)
        return result
