"""DataUpdateCoordinator and shared helpers for Wiener Netze Smartmeter."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .AsyncSmartmeter import AsyncSmartmeter
from .api import Smartmeter
from .api.constants import AnlagenType, ValueType
from .api.errors import SmartmeterError, SmartmeterLoginError
from .const import (
    CONF_EXPOSE_QUARTER_HOUR_VALUES,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_ZAEHLPUNKTE,
    DEFAULT_EXPOSE_QUARTER_HOUR_VALUES,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
)
from .importer import Importer, _unit_factor
from .utils import before, today

_LOGGER = logging.getLogger(__name__)

_CONSUMPTION_ATTR_KEYS = (
    "daily_consumption",
    "daily_consumption_date",
    "daily_consumption_complete",
    "quarter_hour_count",
    "quarter_hour_values",
)


def _expected_qh_slots(day_date: date, tz: tzinfo) -> int:
    """Return expected number of 15-minute intervals on a local calendar date (DST-aware)."""
    start_local = datetime(day_date.year, day_date.month, day_date.day, tzinfo=tz)
    next_day = day_date + timedelta(days=1)
    end_local = datetime(next_day.year, next_day.month, next_day.day, tzinfo=tz)
    delta_seconds = (
        end_local.astimezone(timezone.utc) - start_local.astimezone(timezone.utc)
    ).total_seconds()
    return max(1, round(delta_seconds / 900))


def _group_bewegungsdaten_by_day(
    values: list[Any], factor: Decimal, tz: tzinfo
) -> tuple[dict[str, dict[str, dict[str, Any]]], dict[str, Decimal]]:
    """Group bewegungsdaten readings by local calendar date, deduplicating timestamps."""
    by_day: dict[str, dict[str, dict[str, Any]]] = {}
    day_totals: dict[str, Decimal] = {}

    for item in values:
        if not isinstance(item, dict) or item.get("wert") is None or not item.get("zeitpunktVon"):
            continue
        parsed = dt_util.parse_datetime(item["zeitpunktVon"])
        if parsed is None:
            continue
        local_dt = parsed.astimezone(tz) if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)
        day_key = local_dt.date().isoformat()
        start_key = item["zeitpunktVon"]
        val_kwh = Decimal(str(item["wert"])) * factor

        day_slots = by_day.setdefault(day_key, {})
        if start_key in day_slots:
            day_totals[day_key] -= Decimal(str(day_slots[start_key]["_raw_kwh"]))
        day_slots[start_key] = {
            "start": start_key,
            "value": float(round(val_kwh, 4)),
            "_raw_kwh": val_kwh,
        }
        day_totals[day_key] = day_totals.get(day_key, Decimal(0)) + val_kwh

    return by_day, day_totals


def _select_target_day(
    by_day: dict[str, dict[str, dict[str, Any]]], is_qh: bool, tz: tzinfo
) -> tuple[str, bool]:
    """Prefer the newest DST-complete local day; fall back to newest available day."""
    days_sorted = sorted(by_day.keys())
    if not is_qh:
        return days_sorted[-1], True

    complete_days = [
        day_key
        for day_key in days_sorted
        if len(by_day[day_key]) >= _expected_qh_slots(date.fromisoformat(day_key), tz)
    ]
    if complete_days:
        return complete_days[-1], True
    return days_sorted[-1], False


def extract_recent_consumption_attrs(
    bewegungsdaten: dict[str, Any],
    expose_quarter_hour_values: bool = True,
) -> dict[str, Any]:
    """Extract latest complete-day consumption and optional quarter-hour series."""
    unit = bewegungsdaten.get("unitOfMeasurement")
    values = bewegungsdaten.get("values") or []
    if unit is None or not values:
        return {}
    try:
        factor = Decimal(str(_unit_factor(unit)))
    except NotImplementedError:
        return {}

    tz = dt_util.get_default_time_zone() or timezone.utc
    by_day, day_totals = _group_bewegungsdaten_by_day(values, factor, tz)
    if not day_totals:
        return {}

    is_qh = bewegungsdaten.get("granularity") == "QH"
    target_day, is_complete = _select_target_day(by_day, is_qh, tz)
    attrs: dict[str, Any] = {
        "daily_consumption": float(round(day_totals[target_day], 4)),
        "daily_consumption_date": target_day,
        "daily_consumption_complete": is_complete,
    }
    if is_qh:
        slots = [
            {"start": slot["start"], "value": slot["value"]}
            for slot in sorted(by_day[target_day].values(), key=lambda entry: entry["start"])
        ]
        attrs["quarter_hour_count"] = len(slots)
        if expose_quarter_hour_values:
            attrs["quarter_hour_values"] = slots
    return attrs


def is_feeding_meter(attrs: dict[str, Any] | None) -> bool:
    """Return True if the Zaehlpunkt or OBIS code represents feed-in energy."""
    if not attrs:
        return False
    obis = attrs.get("obis_code") or ""
    if isinstance(obis, str) and obis.startswith("1-1:2."):
        return True
    meter_type = attrs.get("type")
    if not meter_type:
        return False
    try:
        return AnlagenType.from_str(meter_type) == AnlagenType.FEEDING
    except NotImplementedError:
        return False


def build_device_info(zaehlpunkt: str, attrs: dict[str, Any] | None = None) -> DeviceInfo:
    """Build Home Assistant DeviceInfo for a single Zaehlpunkt."""
    info = attrs or {}
    label = info.get("label")
    short_id = zaehlpunkt[-6:] if len(zaehlpunkt) > 6 else zaehlpunkt
    name = f"Smart Meter {label}" if label else f"Smart Meter {short_id}"

    model_parts = ["Smart Meter"]
    if info.get("type"):
        model_parts.append(str(info["type"]))

    return DeviceInfo(
        identifiers={(DOMAIN, zaehlpunkt)},
        manufacturer="Wiener Netze",
        name=name,
        model=" - ".join(model_parts),
        serial_number=info.get("equipmentNumber") or info.get("deviceId"),
    )


class WNSMDataUpdateCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinator managing authentication, statistics import, and polling for WNSM."""

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.config_entry = config_entry
        scan_hours = int(
            config_entry.options.get(CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS)
        )
        self.expose_quarter_hour_values = bool(
            config_entry.options.get(
                CONF_EXPOSE_QUARTER_HOUR_VALUES, DEFAULT_EXPOSE_QUARTER_HOUR_VALUES
            )
        )
        self.zaehlpunkte_config: list[dict[str, Any]] = list(
            config_entry.data.get(CONF_ZAEHLPUNKTE, [])
        )
        self.smartmeter = Smartmeter(
            username=config_entry.data[CONF_USERNAME],
            password=config_entry.data[CONF_PASSWORD],
        )
        self.async_smartmeter = AsyncSmartmeter(hass, self.smartmeter)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(hours=scan_hours),
        )

    def _can_reuse_cached_consumption(
        self, prev_entry: dict[str, Any], import_status: str
    ) -> bool:
        """Check whether cached daily/QH attributes remain valid without a repeat API call."""
        if import_status != "skipped_recent":
            return False
        if not prev_entry.get("daily_consumption_date") or not prev_entry.get(
            "daily_consumption_complete"
        ):
            return False
        yesterday_str = (dt_util.now().date() - timedelta(days=1)).isoformat()
        if prev_entry["daily_consumption_date"] != yesterday_str:
            return False
        if self.expose_quarter_hour_values and "quarter_hour_values" not in prev_entry:
            return False
        return True

    async def _fetch_recent_consumption_attrs(
        self, zaehlpunkt: str, granularity: ValueType
    ) -> dict[str, Any]:
        """Best-effort fetch of recent daily and quarter-hour attributes."""
        end_dt = datetime.now(timezone.utc)
        start_dt = before(today(timezone.utc), 3)
        try:
            data = await self.async_smartmeter.get_bewegungsdaten(
                zaehlpunkt, start_dt, end_dt, granularity
            )
            if granularity != ValueType.DAY and data.get("unitOfMeasurement") is None:
                data = await self.async_smartmeter.get_bewegungsdaten(
                    zaehlpunkt, start_dt, end_dt, ValueType.DAY
                )
            return extract_recent_consumption_attrs(
                data, expose_quarter_hour_values=self.expose_quarter_hour_values
            )
        except (TimeoutError, RuntimeError, SmartmeterError) as exc:
            _LOGGER.debug("Skipping optional quarter-hour attribute enrichment: %s", exc)
            return {}

    def _copy_previous_consumption(
        self, target: dict[str, Any], prev_entry: dict[str, Any]
    ) -> None:
        """Preserve previous consumption attributes when transient fetch returns nothing."""
        for key in _CONSUMPTION_ATTR_KEYS:
            if key == "quarter_hour_values" and not self.expose_quarter_hour_values:
                continue
            if key in prev_entry:
                target[key] = prev_entry[key]

    async def _resolve_consumption_attrs(
        self,
        zaehlpunkt: str,
        granularity: ValueType,
        importer: Importer,
        prev_entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Obtain daily/QH consumption attrs from importer payload, cache, or fallback query."""
        if isinstance(importer.last_bewegungsdaten, dict):
            from_import = extract_recent_consumption_attrs(
                importer.last_bewegungsdaten,
                expose_quarter_hour_values=self.expose_quarter_hour_values,
            )
            if from_import:
                return from_import

        if self._can_reuse_cached_consumption(prev_entry, importer.last_import_status):
            reused: dict[str, Any] = {}
            self._copy_previous_consumption(reused, prev_entry)
            return reused

        fetched = await self._fetch_recent_consumption_attrs(zaehlpunkt, granularity)
        if fetched:
            return fetched

        fallback: dict[str, Any] = {}
        self._copy_previous_consumption(fallback, prev_entry)
        return fallback

    async def _update_single_zaehlpunkt(
        self,
        zp_cfg: dict[str, Any],
        contracts: list[dict[str, Any]],
        prev_entry: dict[str, Any],
    ) -> dict[str, Any]:
        """Fetch latest state, import statistics, and build coordinator snapshot for one meter."""
        zaehlpunkt = zp_cfg["zaehlpunktnummer"]
        zp_response = self.async_smartmeter.select_zaehlpunkt(contracts, zaehlpunkt)
        attrs: dict[str, Any] = dict(zp_response or {})
        meter_value = prev_entry.get("meter_reading")

        if self.async_smartmeter.is_active(zp_response):
            lookback_days = 7 if meter_value is None else 3
            details = await self.async_smartmeter.get_latest_meter_reading_details(
                zaehlpunkt, before(today(), lookback_days), datetime.now()
            )
            if details.get("value") is not None:
                meter_value = details["value"]
            for src_key, dst_key in (
                ("reading_at", "last_reading_at"),
                ("estimated", "reading_estimated"),
                ("obis_code", "obis_code"),
            ):
                val = details.get(src_key)
                if val is not None:
                    attrs[dst_key] = val
                elif dst_key in prev_entry.get("attributes", {}):
                    attrs[dst_key] = prev_entry["attributes"][dst_key]

            granularity = ValueType.from_str(attrs.get("granularity") or "QUARTER_HOUR")
            importer = Importer(
                self.hass,
                self.async_smartmeter,
                zaehlpunkt,
                UnitOfEnergy.KILO_WATT_HOUR,
                granularity,
            )
            await importer.async_import(zaehlpunkt_response=zp_response)
            consumption = await self._resolve_consumption_attrs(
                zaehlpunkt, granularity, importer, prev_entry.get("attributes", {})
            )
            attrs.update(consumption)

        attrs["last_updated"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        return {
            "meter_reading": meter_value,
            "attributes": attrs,
        }

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Authenticate once, fetch contracts once, and update all configured meters."""
        prev_data = self.data or {}
        try:
            await self.async_smartmeter.login()
            contracts = await self.async_smartmeter.get_contracts()
            results: dict[str, dict[str, Any]] = {}
            for zp_cfg in self.zaehlpunkte_config:
                zp_num = zp_cfg["zaehlpunktnummer"]
                results[zp_num] = await self._update_single_zaehlpunkt(
                    zp_cfg, contracts, prev_data.get(zp_num, {})
                )
            return results
        except SmartmeterLoginError as err:
            self.smartmeter.reset()
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except (TimeoutError, RuntimeError, SmartmeterError) as err:
            if getattr(err, "code", None) == 401:
                self.smartmeter.reset()
            raise UpdateFailed(f"Error communicating with Wiener Netze API: {err}") from err
