"""Sensor entities for Wiener Netze Smartmeter."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Optional

from homeassistant.components.sensor import (
    ENTITY_ID_FORMAT,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .AsyncSmartmeter import AsyncSmartmeter
from .api import Smartmeter
from .api.constants import ValueType
from .api.errors import SmartmeterError
from .coordinator import (
    WNSMDataUpdateCoordinator,
    build_device_info,
    extract_recent_consumption_attrs,
    is_feeding_meter,
)
from .importer import Importer
from .utils import before, today

_LOGGER = logging.getLogger(__name__)


class _WNSMCoordinatorEntity(CoordinatorEntity[WNSMDataUpdateCoordinator], SensorEntity):
    """Shared coordinator helpers for WNSM sensor entities."""

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator)
        self.zaehlpunkt = zaehlpunkt

    def _entry(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return self.coordinator.data.get(self.zaehlpunkt, {})

    def _entry_attrs(self) -> dict[str, Any]:
        return dict(self._entry().get("attributes") or {})

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.zaehlpunkt, self._entry_attrs())


class WNSMSensor(SensorEntity):
    """Primary Wiener Netze Smartmeter meter-reading sensor for a Zaehlpunkt."""

    _unrecorded_attributes = frozenset({"quarter_hour_values"})

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        zaehlpunkt: str = "",
        coordinator: WNSMDataUpdateCoordinator | None = None,
    ) -> None:
        super().__init__()
        self.coordinator = coordinator
        self.username = username or ""
        self.password = password or ""
        self.zaehlpunkt = zaehlpunkt

        self._attr_has_entity_name = False
        self._attr_native_value: int | float | None = None
        self._attr_extra_state_attributes: dict[str, Any] = {}
        self._attr_name = zaehlpunkt
        self._attr_icon = "mdi:flash"
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

        self.attrs: dict[str, Any] = {}
        self._name: str = zaehlpunkt
        self._available: bool = True
        self._updatets: str | None = None

    def _coord_entry(self) -> dict[str, Any]:
        if self.coordinator is None or self.coordinator.data is None:
            return {}
        return self.coordinator.data.get(self.zaehlpunkt, {})

    @property
    def native_value(self) -> int | float | None:
        if self.coordinator is not None:
            return self._coord_entry().get("meter_reading")
        return self._attr_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator is not None:
            return self._coord_entry().get("attributes", {})
        return self._attr_extra_state_attributes

    @property
    def device_info(self) -> DeviceInfo | None:
        if self.coordinator is None:
            return None
        return build_device_info(self.zaehlpunkt, self.extra_state_attributes)

    @property
    def get_state(self) -> Optional[str]:
        val = self.native_value
        if val is None:
            return None
        return f"{val:.3f}"

    @property
    def _id(self):
        return ENTITY_ID_FORMAT.format(slugify(self._name).lower())

    @property
    def icon(self) -> str:
        if is_feeding_meter(self.extra_state_attributes):
            return "mdi:solar-power"
        return self._attr_icon

    @property
    def name(self) -> str:
        """Return the name of the entity."""
        return self._name

    @property
    def unique_id(self) -> str:
        """Return the unique ID of the sensor."""
        return self.zaehlpunkt

    @property
    def should_poll(self) -> bool:
        """Poll only in standalone YAML mode; coordinator drives updates otherwise."""
        return self.coordinator is None

    @property
    def available(self) -> bool:
        """Return True if entity is available."""
        if self.coordinator is not None:
            return self.coordinator.last_update_success and self.zaehlpunkt in (
                self.coordinator.data or {}
            )
        return self._available

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates when backed by a coordinator."""
        await super().async_added_to_hass()
        if self.coordinator is not None:
            self.async_on_remove(
                self.coordinator.async_add_listener(self.async_write_ha_state)
            )

    def granularity(self) -> ValueType:
        attrs = self.extra_state_attributes or {}
        return ValueType.from_str(attrs.get("granularity") or "QUARTER_HOUR")

    @staticmethod
    def _extract_recent_consumption_attrs(bewegungsdaten: dict) -> dict[str, Any]:
        return extract_recent_consumption_attrs(bewegungsdaten)

    async def _fetch_recent_consumption_attrs(
        self, async_smartmeter: AsyncSmartmeter, granularity: ValueType
    ) -> dict[str, Any]:
        """Best-effort fetch of recent daily and quarter-hour attributes (standalone mode)."""
        end_dt = datetime.now(timezone.utc)
        start_dt = before(today(timezone.utc), 3)
        try:
            data = await async_smartmeter.get_bewegungsdaten(
                self.zaehlpunkt, start_dt, end_dt, granularity
            )
            if granularity != ValueType.DAY and data.get("unitOfMeasurement") is None:
                data = await async_smartmeter.get_bewegungsdaten(
                    self.zaehlpunkt, start_dt, end_dt, ValueType.DAY
                )
            return self._extract_recent_consumption_attrs(data)
        except (TimeoutError, RuntimeError, SmartmeterError) as exc:
            _LOGGER.debug("Skipping optional quarter-hour attribute enrichment: %s", exc)
            return {}

    async def _update_active_meter(
        self,
        async_smartmeter: AsyncSmartmeter,
        zaehlpunkt_response: dict[str, Any],
        attrs: dict[str, Any],
        prev_attrs: dict[str, Any],
    ) -> None:
        """Fetch meter reading, run statistics import, and enrich consumption attributes."""
        lookback_days = 7 if self._attr_native_value is None else 3
        details = await async_smartmeter.get_latest_meter_reading_details(
            self.zaehlpunkt, before(today(), lookback_days), datetime.now()
        )
        if details.get("value") is not None:
            self._attr_native_value = details["value"]
        for src_key, dst_key in (
            ("reading_at", "last_reading_at"),
            ("estimated", "reading_estimated"),
            ("obis_code", "obis_code"),
        ):
            if details.get(src_key) is not None:
                attrs[dst_key] = details[src_key]
            elif dst_key in prev_attrs:
                attrs[dst_key] = prev_attrs[dst_key]

        granularity = ValueType.from_str(attrs.get("granularity") or "QUARTER_HOUR")
        importer = Importer(
            self.hass,
            async_smartmeter,
            self.zaehlpunkt,
            self.unit_of_measurement,
            granularity,
        )
        await importer.async_import(zaehlpunkt_response=zaehlpunkt_response)

        recent_attrs = (
            extract_recent_consumption_attrs(importer.last_bewegungsdaten)
            if isinstance(importer.last_bewegungsdaten, dict)
            else {}
        )
        if not recent_attrs:
            recent_attrs = await self._fetch_recent_consumption_attrs(async_smartmeter, granularity)
        if recent_attrs:
            attrs.update(recent_attrs)
        else:
            for key in (
                "daily_consumption",
                "daily_consumption_date",
                "daily_consumption_complete",
                "quarter_hour_count",
                "quarter_hour_values",
            ):
                if key in prev_attrs:
                    attrs[key] = prev_attrs[key]

    async def async_update(self):
        """Update sensor via coordinator or direct standalone polling."""
        if self.coordinator is not None:
            await self.coordinator.async_request_refresh()
            return
        try:
            smartmeter = Smartmeter(username=self.username, password=self.password)
            async_smartmeter = AsyncSmartmeter(self.hass, smartmeter)
            await async_smartmeter.login()
            zaehlpunkt_response = await async_smartmeter.get_zaehlpunkt(self.zaehlpunkt)
            prev_attrs = dict(self._attr_extra_state_attributes or {})
            attrs: dict[str, Any] = dict(zaehlpunkt_response or {})
            self._attr_extra_state_attributes = attrs

            if async_smartmeter.is_active(zaehlpunkt_response):
                await self._update_active_meter(
                    async_smartmeter, zaehlpunkt_response, attrs, prev_attrs
                )

            self._available = True
            self._updatets = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            attrs["last_updated"] = self._updatets
            self._attr_extra_state_attributes = attrs
        except TimeoutError as exc:
            self._available = False
            _LOGGER.warning("Error retrieving data from smart meter api - Timeout: %s", exc)
        except (RuntimeError, SmartmeterError) as exc:
            self._available = False
            _LOGGER.warning("Error retrieving data from smart meter api - Error: %s", exc)


class WNSMDailyConsumptionSensor(_WNSMCoordinatorEntity):
    """Dedicated sensor exposing the latest complete daily consumption in kWh."""

    _attr_has_entity_name = True
    _attr_translation_key = "daily_consumption"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_daily_consumption"

    @property
    def icon(self) -> str:
        if is_feeding_meter(self._entry_attrs()):
            return "mdi:solar-power"
        return "mdi:calendar-today"

    @property
    def native_value(self) -> float | None:
        return self._entry_attrs().get("daily_consumption")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._entry_attrs()
        result: dict[str, Any] = {}
        for key in ("daily_consumption_date", "daily_consumption_complete", "quarter_hour_count"):
            if key in attrs:
                result[key] = attrs[key]
        return result


class WNSMLastReadingSensor(_WNSMCoordinatorEntity):
    """Dedicated timestamp sensor for the latest Smartmeter reading timestamp."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_reading"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_last_reading"

    @property
    def native_value(self) -> datetime | None:
        raw_ts = self._entry_attrs().get("last_reading_at")
        if not raw_ts:
            return None
        parsed = dt_util.parse_datetime(str(raw_ts))
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = self._entry_attrs()
        result: dict[str, Any] = {}
        for key in ("reading_estimated", "obis_code"):
            if key in attrs:
                result[key] = attrs[key]
        return result
