import logging
from datetime import datetime, timezone
from typing import Any, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
    ENTITY_ID_FORMAT
)
from homeassistant.components.sensor import SensorEntity
from homeassistant.const import UnitOfEnergy
from homeassistant.util import slugify

from .AsyncSmartmeter import AsyncSmartmeter
from .api import Smartmeter
from .api.constants import ValueType
from .api.errors import SmartmeterError
from .importer import Importer, _unit_factor
from .utils import before, today
from decimal import Decimal
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)


class WNSMSensor(SensorEntity):
    """
    Representation of a Wiener Smartmeter sensor
    for measuring total increasing energy consumption for a specific zaehlpunkt
    """

    def _icon(self) -> str:
        return "mdi:flash"

    def __init__(self, username: str, password: str, zaehlpunkt: str) -> None:
        super().__init__()
        self.username = username
        self.password = password
        self.zaehlpunkt = zaehlpunkt

        self._attr_native_value: int | float | None = None
        self._attr_extra_state_attributes: dict[str, Any] = {}
        self._attr_name = zaehlpunkt
        self._attr_icon = self._icon()
        self._attr_state_class = SensorStateClass.TOTAL_INCREASING
        self._attr_device_class = SensorDeviceClass.ENERGY
        self._attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

        self.attrs: dict[str, Any] = {}
        self._name: str = zaehlpunkt
        self._available: bool = True
        self._updatets: str | None = None

    @property
    def get_state(self) -> Optional[str]:
        if self._attr_native_value is None:
            return None
        return f"{self._attr_native_value:.3f}"

    @property
    def _id(self):
        return ENTITY_ID_FORMAT.format(slugify(self._name).lower())

    @property
    def icon(self) -> str:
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
    def available(self) -> bool:
        """Return True if entity is available."""
        return self._available

    def granularity(self) -> ValueType:
        return ValueType.from_str(
            self._attr_extra_state_attributes.get("granularity") or "QUARTER_HOUR"
        )

    @staticmethod
    def _extract_recent_consumption_attrs(bewegungsdaten: dict) -> dict[str, Any]:
        """Extract latest complete-day consumption and quarter-hour series from bewegungsdaten."""
        unit = bewegungsdaten.get("unitOfMeasurement")
        values = bewegungsdaten.get("values") or []
        if unit is None or not values:
            return {}
        try:
            factor = Decimal(str(_unit_factor(unit)))
        except NotImplementedError:
            return {}

        by_day: dict[str, list[dict[str, Any]]] = {}
        day_totals: dict[str, Decimal] = {}
        for item in values:
            if not isinstance(item, dict) or item.get("wert") is None or not item.get("zeitpunktVon"):
                continue
            parsed = dt_util.parse_datetime(item["zeitpunktVon"])
            if parsed is None:
                continue
            local_dt = dt_util.as_local(parsed) if parsed.tzinfo is not None else parsed
            day_key = local_dt.date().isoformat()
            val_kwh = Decimal(str(item["wert"])) * factor
            by_day.setdefault(day_key, []).append(
                {
                    "start": item["zeitpunktVon"],
                    "value": float(round(val_kwh, 4)),
                }
            )
            day_totals[day_key] = day_totals.get(day_key, Decimal(0)) + val_kwh

        if not day_totals:
            return {}

        latest_day = max(day_totals.keys())
        attrs: dict[str, Any] = {
            "daily_consumption": float(round(day_totals[latest_day], 4)),
            "daily_consumption_date": latest_day,
        }
        if bewegungsdaten.get("granularity") == "QH":
            attrs["quarter_hour_values"] = by_day[latest_day]
        return attrs

    async def _fetch_recent_consumption_attrs(
        self, async_smartmeter: AsyncSmartmeter, granularity: ValueType
    ) -> dict[str, Any]:
        """Best-effort fetch of recent daily and quarter-hour attributes."""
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
        meter_reading, reading_ts = await async_smartmeter.get_latest_meter_reading_from_historic_data(
            self.zaehlpunkt, before(today(), lookback_days), datetime.now()
        )
        if meter_reading is not None:
            self._attr_native_value = meter_reading
        if reading_ts is not None:
            attrs["last_reading_at"] = reading_ts
        elif "last_reading_at" in prev_attrs:
            attrs["last_reading_at"] = prev_attrs["last_reading_at"]

        granularity = self.granularity()
        importer = Importer(self.hass, async_smartmeter, self.zaehlpunkt, self.unit_of_measurement, granularity)
        await importer.async_import(zaehlpunkt_response=zaehlpunkt_response)

        recent_attrs = await self._fetch_recent_consumption_attrs(async_smartmeter, granularity)
        if recent_attrs:
            attrs.update(recent_attrs)
        else:
            for key in ("daily_consumption", "daily_consumption_date", "quarter_hour_values"):
                if key in prev_attrs:
                    attrs[key] = prev_attrs[key]

    async def async_update(self):
        """
        update sensor
        """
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
        except TimeoutError as e:
            self._available = False
            _LOGGER.warning(
                "Error retrieving data from smart meter api - Timeout: %s" % e)
        except (RuntimeError, SmartmeterError) as e:
            self._available = False
            _LOGGER.exception(
                "Error retrieving data from smart meter api - Error: %s" % e)
