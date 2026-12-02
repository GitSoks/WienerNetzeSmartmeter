import asyncio
import logging
from asyncio import Future
from datetime import datetime

from homeassistant.core import HomeAssistant

from .api import Smartmeter
from .api.constants import ValueType
from .const import ATTRS_METERREADINGS_CALL, ATTRS_BASEINFORMATION_CALL, ATTRS_CONSUMPTIONS_CALL, ATTRS_BEWEGUNGSDATEN, ATTRS_ZAEHLPUNKTE_CALL, ATTRS_HISTORIC_DATA, ATTRS_VERBRAUCH_CALL
from .utils import translate_dict

_LOGGER = logging.getLogger(__name__)

class AsyncSmartmeter:

    def __init__(self, hass: HomeAssistant, smartmeter: Smartmeter = None):
        self.hass = hass
        self.smartmeter = smartmeter
        self.login_lock = asyncio.Lock()

    async def login(self) -> Future:
        async with self.login_lock:
            return await self.hass.async_add_executor_job(self.smartmeter.login)

    async def get_meter_readings(self) -> dict[str, any]:
        """
        asynchronously get and parse /meterReadings response
        Returns response already sanitized of the specified zaehlpunkt in ctor
        """
        response = await self.hass.async_add_executor_job(
            self.smartmeter.historical_data,
        )
        if "Exception" in response:
            raise RuntimeError("Cannot access /meterReadings: ", response)
        return translate_dict(response, ATTRS_METERREADINGS_CALL)


    async def get_base_information(self) -> dict[str, str]:
        """
        asynchronously get and parse /baseInformation response
        Returns response already sanitized of the specified zaehlpunkt in ctor
        """
        response = await self.hass.async_add_executor_job(self.smartmeter.base_information)
        if "Exception" in response:
            raise RuntimeError("Cannot access /baseInformation: ", response)
        return translate_dict(response, ATTRS_BASEINFORMATION_CALL)

    def contracts2zaehlpunkte(self, contracts: dict, zaehlpunkt: str) -> list[dict]:
        zaehlpunkte = []
        if contracts is not None and isinstance(contracts, list) and len(contracts) > 0:
            for contract in contracts:
                for z in contract.get("zaehlpunkte") or []:
                    if z.get("zaehlpunktnummer") == zaehlpunkt:
                        zaehlpunkte.append(
                            {**z, "geschaeftspartner": contract.get("geschaeftspartner")}
                        )
        else:
            raise RuntimeError(f"Cannot access Zaehlpunkt {zaehlpunkt}")
        return zaehlpunkte

    async def get_contracts(self) -> list[dict]:
        """Asynchronously fetch all contracts/zaehlpunkte once."""
        return await self.hass.async_add_executor_job(self.smartmeter.zaehlpunkte)

    def select_zaehlpunkt(self, contracts: list[dict] | None, zaehlpunkt: str) -> dict[str, str]:
        """Extract and sanitize the best matching zaehlpunkt from a contracts payload."""
        zaehlpunkte = self.contracts2zaehlpunkte(contracts, zaehlpunkt)
        zp = [z for z in zaehlpunkte if z.get("zaehlpunktnummer") == zaehlpunkt]
        if len(zp) == 0:
            raise RuntimeError(f"Zaehlpunkt {zaehlpunkt} not found")

        active_zp = [z for z in zp if z.get("isActive")]
        selected = active_zp[0] if active_zp else zp[-1]
        return translate_dict(selected, ATTRS_ZAEHLPUNKTE_CALL)

    async def get_zaehlpunkt(self, zaehlpunkt: str) -> dict[str, str]:
        """
        asynchronously get and parse /zaehlpunkt response
        Returns response already sanitized of the specified zaehlpunkt in ctor
        """
        contracts = await self.get_contracts()
        return self.select_zaehlpunkt(contracts, zaehlpunkt)

    async def get_consumption(self, customer_id: str, zaehlpunkt: str, start_date: datetime):
        """Return 24h of hourly consumption starting from a date"""
        response = await self.hass.async_add_executor_job(
            self.smartmeter.verbrauch, customer_id, zaehlpunkt, start_date
        )
        if "Exception" in response:
            raise RuntimeError(f"Cannot access daily consumption: {response}")

        return translate_dict(response, ATTRS_VERBRAUCH_CALL)

    async def get_consumption_raw(self, customer_id: str, zaehlpunkt: str, start_date: datetime):
        """Return daily consumptions from the given start date until today"""
        response = await self.hass.async_add_executor_job(
            self.smartmeter.verbrauchRaw, customer_id, zaehlpunkt, start_date
        )
        if "Exception" in response:
            raise RuntimeError(f"Cannot access daily consumption: {response}")

        return translate_dict(response, ATTRS_VERBRAUCH_CALL)

    async def get_historic_data(self, zaehlpunkt: str, date_from: datetime = None, date_to: datetime = None, granularity: ValueType = ValueType.QUARTER_HOUR):
        """Return three years of historic quarter-hourly data"""
        response = await self.hass.async_add_executor_job(
            self.smartmeter.historical_data,
            zaehlpunkt,
            date_from,
            date_to,
            granularity
        )
        if "Exception" in response:
            raise RuntimeError(f"Cannot access historic data: {response}")
        _LOGGER.debug(f"Raw historical data: {response}")
        return translate_dict(response, ATTRS_HISTORIC_DATA)

    async def get_latest_meter_reading_details(
        self, zaehlpunkt: str, start_date: datetime, end_date: datetime
    ) -> dict[str, any]:
        """Return latest meter reading value, timestamp, OBIS code, and estimated flag."""
        response = await self.hass.async_add_executor_job(
            self.smartmeter.historical_data,
            zaehlpunkt,
            start_date,
            end_date,
            ValueType.METER_READ
        )
        if "Exception" in response:
            raise RuntimeError(f"Cannot access historic data: {response}")
        _LOGGER.debug(f"Raw historical data: {response}")
        meter_readings = translate_dict(response, ATTRS_HISTORIC_DATA)
        values = meter_readings.get("values") or []
        valid_values = [
            v for v in values
            if isinstance(v, dict) and v.get("messwert") is not None
        ]
        if not valid_values:
            return {"value": None, "reading_at": None, "obis_code": meter_readings.get("obisCode"), "estimated": None}
        latest = max(valid_values, key=lambda v: (v.get("zeitVon") or "", v.get("zeitBis") or ""))
        unit = meter_readings.get("unitOfMeasurement")
        value = latest["messwert"] if unit == "KWH" else latest["messwert"] / 1000
        reading_ts = latest.get("zeitBis") or latest.get("zeitVon")
        estimated = latest.get("geschaetzt")
        if estimated is None and "validiert" in latest:
            estimated = not bool(latest["validiert"])
        return {
            "value": value,
            "reading_at": reading_ts,
            "obis_code": meter_readings.get("obisCode"),
            "estimated": estimated,
        }

    async def get_latest_meter_reading_from_historic_data(
        self, zaehlpunkt: str, start_date: datetime, end_date: datetime
    ) -> tuple[float | None, str | None]:
        """Return latest (meter_reading_kwh, reading_timestamp) in [start_date, end_date]."""
        details = await self.get_latest_meter_reading_details(zaehlpunkt, start_date, end_date)
        return details["value"], details["reading_at"]

    async def get_meter_reading_from_historic_data(self, zaehlpunkt: str, start_date: datetime, end_date: datetime) -> float | None:
        """Return latest meter reading in kWh from the given start date until end date."""
        value, _ = await self.get_latest_meter_reading_from_historic_data(
            zaehlpunkt, start_date, end_date
        )
        return value

    @staticmethod
    def is_active(zaehlpunkt_response: dict) -> bool:
        """
        returns active status of smartmeter, according to zaehlpunkt response
        """
        if not zaehlpunkt_response:
            return False
        active = zaehlpunkt_response.get("active", True) is not False
        smart_meter_ready = zaehlpunkt_response.get("smartMeterReady", True) is not False
        return active and smart_meter_ready

    async def get_energiegemeinschaften(self, customer_id: str | None, zaehlpunkt: str) -> list[dict]:
        """Return energy community / GEA participations for a Zaehlpunkt."""
        response = await self.hass.async_add_executor_job(
            self.smartmeter.energiegemeinschaften,
            customer_id,
            zaehlpunkt,
        )
        if isinstance(response, list):
            return [item for item in response if isinstance(item, dict)]
        return []

    async def get_bewegungsdaten(
        self,
        zaehlpunkt: str,
        start: datetime = None,
        end: datetime = None,
        granularity: ValueType = ValueType.QUARTER_HOUR,
        rolle: str | None = None,
        eg_id: str | None = None,
    ):
        """Return historic quarter-hourly or daily bewegungsdaten (optionally for a GEA role)."""
        kwargs = {}
        if rolle is not None:
            kwargs["rolle"] = rolle
        if eg_id is not None:
            kwargs["eg_id"] = eg_id
        response = await self.hass.async_add_executor_job(
            lambda: self.smartmeter.bewegungsdaten(
                zaehlpunkt,
                start,
                end,
                granularity,
                **kwargs,
            )
        )
        if "Exception" in response:
            raise RuntimeError(f"Cannot access bewegungsdaten: {response}")
        _LOGGER.debug(f"Raw bewegungsdaten: {response}")
        return translate_dict(response, ATTRS_BEWEGUNGSDATEN)

    async def get_consumptions(self) -> dict[str, str]:
        """
        asynchronously get and parse /consumptions response
        Returns response already sanitized of the specified zaehlpunkt in ctor
        """
        response = await self.hass.async_add_executor_job(self.smartmeter.consumptions)
        if "Exception" in response:
            raise RuntimeError("Cannot access /consumptions: ", response)
        return translate_dict(response, ATTRS_CONSUMPTIONS_CALL)