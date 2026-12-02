"""Sensor entities for Wiener Netze Smartmeter."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Optional

from homeassistant.components.sensor import (
    ENTITY_ID_FORMAT,
    RestoreSensor,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .AsyncSmartmeter import AsyncSmartmeter
from .api import Smartmeter
from .api.constants import ValueType
from .api.errors import SmartmeterError
from .coordinator import (
    _CONSUMPTION_ATTR_KEYS,
    WNSMDataUpdateCoordinator,
    build_device_info,
    extract_recent_consumption_attrs,
    is_feeding_meter,
)
from .importer import Importer
from .utils import before, today

_LOGGER = logging.getLogger(__name__)

_RESTORABLE_ATTR_KEYS = (
    *_CONSUMPTION_ATTR_KEYS,
    "last_reading_at",
    "reading_estimated",
    "obis_code",
    "daily_consumption_kwh",
    "daily_grid_net_kwh",
    "daily_solar_kwh",
    "daily_energy_cost_eur",
    "daily_grid_energy_cost_eur",
    "daily_solar_energy_cost_eur",
    "daily_base_fee_eur",
    "daily_solar_base_fee_eur",
    "daily_total_with_base_fee_eur",
    "effective_price_eur_per_kwh",
    "current_tier",
    "discounted_price_eur_per_kwh",
    "standard_price_eur_per_kwh",
    "discount_threshold_kwh",
    "solar_price_eur_per_kwh",
    "solar_monthly_base_fee_eur",
    "ytd_consumption_kwh",
    "ytd_grid_net_kwh",
    "ytd_solar_kwh",
    "remaining_discount_kwh",
    "discount_used_percent",
    "monthly_base_fee_eur",
    "cost_statistic_id",
    "solar_cost_statistic_id",
    "energy_cost_ytd_eur",
    "grid_energy_cost_ytd_eur",
    "solar_energy_cost_ytd_eur",
    "base_fee_ytd_eur",
    "grid_base_fee_ytd_eur",
    "solar_base_fee_ytd_eur",
    "total_cost_ytd_eur",
    "solar_savings_ytd_eur",
    "discounted_kwh_used",
    "standard_kwh_used",
    "year",
    "last_30d_kwh",
    "last_30d_grid_net_kwh",
    "last_30d_solar_kwh",
    "last_30d_energy_cost_eur",
    "current_month_kwh",
    "current_month_grid_net_kwh",
    "current_month_solar_kwh",
    "current_month_energy_cost_eur",
    "current_month_solar_cost_eur",
    "current_month_total_with_base_fee_eur",
    "projected_monthly_kwh",
    "projected_energy_cost_eur",
    "eg_id",
    "eg_name",
    "participation_from",
    "daily_date",
    "daily_allocated_kwh",
    "daily_total_kwh",
    "daily_solar_share_pct",
    "daily_solar_pending",
    "latest_nonzero_solar_date",
    "latest_nonzero_solar_kwh",
    "current_month_solar_share_pct",
    "ytd_allocated_kwh",
    "ytd_total_kwh",
    "ytd_solar_share_pct",
    "ytd_solar_utilization_pct",
    "solar_statistic_id",
    "solar_allocated_statistic_id",
    "grid_net_statistic_id",
)


class _WNSMCoordinatorEntity(CoordinatorEntity[WNSMDataUpdateCoordinator], RestoreSensor):
    """Shared coordinator and state-restoration helpers for WNSM sensor entities."""

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator)
        self.zaehlpunkt = zaehlpunkt
        self._restored_native_value: Any = None
        self._restored_attributes: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator updates and restore last persisted state as fallback."""
        await super().async_added_to_hass()
        last_data = await self.async_get_last_sensor_data()
        if last_data is not None and last_data.native_value is not None:
            self._restored_native_value = last_data.native_value
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.attributes:
            self._restored_attributes = {
                key: last_state.attributes[key]
                for key in _RESTORABLE_ATTR_KEYS
                if key in last_state.attributes
            }

    def _entry(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        return self.coordinator.data.get(self.zaehlpunkt, {})

    def _entry_attrs(self) -> dict[str, Any]:
        return dict(self._entry().get("attributes") or {})

    def _cost_summary(self) -> dict[str, Any]:
        return dict(self._entry().get("cost_summary") or {})

    def _gea_summary(self) -> dict[str, Any]:
        return dict(self._entry().get("gea_summary") or {})

    def _attr_or_restored(self, key: str) -> Any:
        attrs = self._entry_attrs()
        if key in attrs and attrs[key] is not None:
            return attrs[key]
        return self._restored_attributes.get(key)

    def _cost_or_restored(self, key: str) -> Any:
        summary = self._cost_summary()
        if key in summary and summary[key] is not None:
            return summary[key]
        return self._restored_attributes.get(key)

    def _gea_or_restored(self, key: str) -> Any:
        summary = self._gea_summary()
        if key in summary and summary[key] is not None:
            return summary[key]
        return self._restored_attributes.get(key)

    @property
    def device_info(self) -> DeviceInfo:
        return build_device_info(self.zaehlpunkt, self._entry_attrs())


class WNSMSensor(RestoreSensor):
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
        self._attr_suggested_display_precision = 2

        self.attrs: dict[str, Any] = {}
        self._name: str = zaehlpunkt
        self._available: bool = True
        self._updatets: str | None = None
        self._restored_native_value: int | float | None = None
        self._restored_attributes: dict[str, Any] = {}

    def _coord_entry(self) -> dict[str, Any]:
        if self.coordinator is None or self.coordinator.data is None:
            return {}
        return self.coordinator.data.get(self.zaehlpunkt, {})

    @property
    def native_value(self) -> int | float | None:
        if self.coordinator is not None:
            val = self._coord_entry().get("meter_reading")
            return val if val is not None else self._restored_native_value
        return self._attr_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator is not None:
            attrs = dict(self._coord_entry().get("attributes") or {})
            for key, value in self._restored_attributes.items():
                attrs.setdefault(key, value)
            return attrs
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
        """Restore persisted reading as fallback and subscribe to coordinator updates."""
        await super().async_added_to_hass()
        last_data = await self.async_get_last_sensor_data()
        if last_data is not None and last_data.native_value is not None:
            self._restored_native_value = last_data.native_value
            if self.coordinator is None and self._attr_native_value is None:
                self._attr_native_value = last_data.native_value
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.attributes:
            restored = {
                key: last_state.attributes[key]
                for key in _RESTORABLE_ATTR_KEYS
                if key in last_state.attributes
            }
            self._restored_attributes = restored
            if self.coordinator is None and not self._attr_extra_state_attributes:
                self._attr_extra_state_attributes = dict(restored)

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
            for key in _CONSUMPTION_ATTR_KEYS:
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
    _attr_suggested_display_precision = 3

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
        val = self._entry_attrs().get("daily_consumption")
        if val is not None:
            return val
        return self._restored_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in ("daily_consumption_date", "daily_consumption_complete", "quarter_hour_count"):
            val = self._attr_or_restored(key)
            if val is not None:
                result[key] = val
        return result


class WNSMBaseLoadSensor(_WNSMCoordinatorEntity):
    """Dedicated sensor exposing estimated daily baseload (P10 of 15-min intervals) in W."""

    _attr_has_entity_name = True
    _attr_translation_key = "base_load"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:home-lightning-bolt-outline"

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_base_load"

    @property
    def native_value(self) -> int | float | None:
        val = self._entry_attrs().get("base_load_w")
        if val is not None:
            return val
        return self._restored_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in ("daily_consumption_date", "daily_consumption_complete", "quarter_hour_count"):
            val = self._attr_or_restored(key)
            if val is not None:
                result[key] = val
        return result


class WNSMPeakLoadSensor(_WNSMCoordinatorEntity):
    """Dedicated sensor exposing maximum 15-minute average power demand in W."""

    _attr_has_entity_name = True
    _attr_translation_key = "peak_load"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:flash-alert-outline"

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_peak_load"

    @property
    def native_value(self) -> int | float | None:
        val = self._entry_attrs().get("peak_load_w")
        if val is not None:
            return val
        return self._restored_native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in ("peak_load_at", "daily_consumption_date", "quarter_hour_count"):
            val = self._attr_or_restored(key)
            if val is not None:
                result[key] = val
        return result


def _parse_utc_datetime(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if not raw:
        return None
    parsed = dt_util.parse_datetime(str(raw))
    if parsed is None:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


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
        parsed = _parse_utc_datetime(self._entry_attrs().get("last_reading_at"))
        if parsed is not None:
            return parsed
        return _parse_utc_datetime(self._restored_native_value)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in ("reading_estimated", "obis_code"):
            val = self._attr_or_restored(key)
            if val is not None:
                result[key] = val
        return result


class _WNSMCostSensorBase(_WNSMCoordinatorEntity):
    """Shared attribute helper for cost-tracking sensor entities."""

    _cost_attribute_keys: tuple[str, ...] = ()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in self._cost_attribute_keys:
            val = self._cost_or_restored(key)
            if val is not None:
                result[key] = val
        return result


class WNSMDailyCostSensor(_WNSMCostSensorBase):
    """Dedicated sensor exposing daily electricity cost in EUR."""

    _attr_has_entity_name = True
    _attr_translation_key = "daily_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:cash-clock"
    _cost_attribute_keys = (
        "daily_consumption_date",
        "daily_consumption_kwh",
        "daily_grid_net_kwh",
        "daily_solar_kwh",
        "daily_energy_cost_eur",
        "daily_grid_energy_cost_eur",
        "daily_solar_energy_cost_eur",
        "daily_base_fee_eur",
        "daily_solar_base_fee_eur",
        "daily_total_with_base_fee_eur",
        "effective_price_eur_per_kwh",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_daily_cost"

    @property
    def native_value(self) -> float | None:
        val = self._cost_summary().get("daily_cost_eur")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMCurrentPriceSensor(_WNSMCostSensorBase):
    """Dedicated sensor exposing the active electricity tariff rate in EUR/kWh."""

    _attr_has_entity_name = True
    _attr_translation_key = "current_electricity_price"
    _attr_device_class = None
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "EUR/kWh"
    _attr_suggested_display_precision = 4
    _attr_icon = "mdi:currency-eur"
    _cost_attribute_keys = (
        "current_tier",
        "current_tariff_label",
        "sommer_snap_active",
        "sommer_snap_discount_eur_per_kwh",
        "discounted_price_eur_per_kwh",
        "standard_price_eur_per_kwh",
        "discount_threshold_kwh",
        "solar_price_eur_per_kwh",
        "solar_monthly_base_fee_eur",
        "ytd_consumption_kwh",
        "ytd_grid_net_kwh",
        "ytd_solar_kwh",
        "remaining_discount_kwh",
        "discount_used_percent",
        "monthly_base_fee_eur",
        "next_tariff_change_date",
        "next_tariff_label",
        "next_tariff_price_eur_per_kwh",
        "cost_start_date",
        "solar_start_date",
        "cost_statistic_id",
        "solar_cost_statistic_id",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_current_price"

    @property
    def native_value(self) -> float | None:
        val = self._cost_summary().get("current_price_eur_per_kwh")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMYtdCostSensor(_WNSMCostSensorBase):
    """Dedicated sensor exposing cumulative calendar-year electricity cost incl. base fee."""

    _attr_has_entity_name = True
    _attr_translation_key = "yearly_cost"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:cash-multiple"
    _cost_attribute_keys = (
        "energy_cost_ytd_eur",
        "grid_energy_cost_ytd_eur",
        "solar_energy_cost_ytd_eur",
        "base_fee_ytd_eur",
        "grid_base_fee_ytd_eur",
        "solar_base_fee_ytd_eur",
        "total_cost_ytd_eur",
        "solar_savings_ytd_eur",
        "ytd_consumption_kwh",
        "ytd_grid_net_kwh",
        "ytd_solar_kwh",
        "remaining_discount_kwh",
        "discounted_kwh_used",
        "standard_kwh_used",
        "year",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_yearly_cost"

    @property
    def native_value(self) -> float | None:
        val = self._cost_summary().get("total_cost_ytd_eur")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMMonthlyCostProjectionSensor(_WNSMCostSensorBase):
    """Dedicated sensor estimating monthly electricity cost (30d avg + base fee)."""

    _attr_has_entity_name = True
    _attr_translation_key = "monthly_cost_estimate"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = None
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:chart-line"
    _cost_attribute_keys = (
        "last_30d_kwh",
        "last_30d_grid_net_kwh",
        "last_30d_solar_kwh",
        "last_30d_energy_cost_eur",
        "current_month_kwh",
        "current_month_grid_net_kwh",
        "current_month_solar_kwh",
        "current_month_energy_cost_eur",
        "current_month_solar_cost_eur",
        "current_month_total_with_base_fee_eur",
        "monthly_base_fee_eur",
        "solar_monthly_base_fee_eur",
        "projected_monthly_kwh",
        "projected_energy_cost_eur",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_monthly_cost_estimate"

    @property
    def native_value(self) -> float | None:
        val = self._cost_summary().get("monthly_cost_estimate_eur")
        if val is not None:
            return val
        return self._restored_native_value


class _WNSMGeaSensorBase(_WNSMCoordinatorEntity):
    """Shared attribute helper for community solar / GEA sensor entities."""

    _gea_attribute_keys: tuple[str, ...] = ()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in self._gea_attribute_keys:
            val = self._gea_or_restored(key)
            if val is not None:
                result[key] = val
        return result


class WNSMDailySolarSensor(_WNSMGeaSensorBase):
    """Dedicated sensor exposing daily community solar consumption (G003 Eigendeckung) in kWh."""

    _attr_has_entity_name = True
    _attr_translation_key = "daily_solar"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _attr_icon = "mdi:solar-power-variant"
    _gea_attribute_keys = (
        "daily_date",
        "daily_allocated_kwh",
        "daily_grid_net_kwh",
        "daily_total_kwh",
        "daily_solar_share_pct",
        "daily_solar_pending",
        "latest_nonzero_solar_date",
        "latest_nonzero_solar_kwh",
        "eg_name",
        "participation_from",
        "solar_statistic_id",
        "solar_allocated_statistic_id",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_daily_solar"

    @property
    def native_value(self) -> float | None:
        val = self._gea_summary().get("daily_solar_kwh")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMYtdSolarSensor(_WNSMGeaSensorBase):
    """Dedicated sensor exposing cumulative calendar-year community solar consumption in kWh."""

    _attr_has_entity_name = True
    _attr_translation_key = "yearly_solar"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2
    _attr_icon = "mdi:solar-power"
    _gea_attribute_keys = (
        "ytd_allocated_kwh",
        "ytd_grid_net_kwh",
        "ytd_total_kwh",
        "ytd_solar_share_pct",
        "ytd_solar_utilization_pct",
        "current_month_solar_kwh",
        "current_month_solar_share_pct",
        "latest_nonzero_solar_date",
        "latest_nonzero_solar_kwh",
        "year",
        "eg_name",
        "solar_statistic_id",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_yearly_solar"

    @property
    def native_value(self) -> float | None:
        val = self._gea_summary().get("ytd_solar_kwh")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMSolarShareSensor(_WNSMGeaSensorBase):
    """Dedicated sensor exposing YTD community solar self-sufficiency share in %."""

    _attr_has_entity_name = True
    _attr_translation_key = "solar_share"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "%"
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:solar-panel"
    _gea_attribute_keys = (
        "daily_solar_share_pct",
        "daily_solar_kwh",
        "current_month_solar_share_pct",
        "current_month_solar_kwh",
        "ytd_solar_kwh",
        "ytd_allocated_kwh",
        "ytd_grid_net_kwh",
        "ytd_total_kwh",
        "ytd_solar_utilization_pct",
        "year",
        "eg_name",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_solar_share"

    @property
    def native_value(self) -> float | None:
        val = self._gea_summary().get("ytd_solar_share_pct")
        if val is not None:
            return val
        return self._restored_native_value


class WNSMDailyGridNetSensor(_WNSMGeaSensorBase):
    """Dedicated sensor exposing daily net grid import (Restnetzbezug = V002 - G003) in kWh."""

    _attr_has_entity_name = True
    _attr_translation_key = "daily_grid_net"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    _attr_icon = "mdi:transmission-tower"
    _gea_attribute_keys = (
        "daily_date",
        "daily_total_kwh",
        "daily_solar_kwh",
        "daily_solar_pending",
        "current_month_grid_net_kwh",
        "ytd_grid_net_kwh",
        "grid_net_statistic_id",
    )

    def __init__(self, coordinator: WNSMDataUpdateCoordinator, zaehlpunkt: str) -> None:
        super().__init__(coordinator, zaehlpunkt)
        self._attr_unique_id = f"{zaehlpunkt}_daily_grid_net"

    @property
    def native_value(self) -> float | None:
        val = self._gea_summary().get("daily_grid_net_kwh")
        if val is not None:
            return val
        return self._restored_native_value
