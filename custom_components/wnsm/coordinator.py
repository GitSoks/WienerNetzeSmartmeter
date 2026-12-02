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
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .AsyncSmartmeter import AsyncSmartmeter
from .api import Smartmeter
from .api.constants import AnlagenType, ValueType
from .api.errors import SmartmeterError, SmartmeterLoginError
from .const import (
    CONF_EXPOSE_QUARTER_HOUR_VALUES,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SMART_POLLING,
    CONF_ZAEHLPUNKTE,
    DEFAULT_EXPOSE_QUARTER_HOUR_VALUES,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SMART_POLLING,
    DOMAIN,
)
from .costs import (
    COST_STATE_STORAGE_KEY,
    COST_STATE_STORAGE_VERSION,
    TariffConfig,
    async_sync_cost_statistics,
)
from .gea import async_discover_gea_participations, async_sync_gea_statistics
from .importer import Importer, _unit_factor
from .utils import before, today

_LOGGER = logging.getLogger(__name__)

_CONSUMPTION_ATTR_KEYS = (
    "daily_consumption",
    "daily_consumption_date",
    "daily_consumption_complete",
    "quarter_hour_count",
    "quarter_hour_values",
    "base_load_w",
    "peak_load_w",
    "peak_load_at",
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


def _extract_power_metrics(ordered_slots: list[dict[str, Any]]) -> dict[str, Any]:
    """Derive 15-min baseload (P10) and peak load (W) from ordered quarter-hour slots."""
    if not ordered_slots:
        return {}
    watts_sorted = sorted(float(slot["_raw_kwh"] * Decimal(4000)) for slot in ordered_slots)
    pos = 0.10 * (len(watts_sorted) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(watts_sorted) - 1)
    base_load_w = round(watts_sorted[lo] + (pos - lo) * (watts_sorted[hi] - watts_sorted[lo]))
    peak_slot = max(ordered_slots, key=lambda slot: slot["_raw_kwh"])
    peak_load_w = round(float(peak_slot["_raw_kwh"] * Decimal(4000)))
    return {
        "base_load_w": base_load_w,
        "peak_load_w": peak_load_w,
        "peak_load_at": peak_slot["start"],
    }


def _next_morning_delta(now_local: datetime, days_ahead: int, hour: int, minute: int) -> timedelta:
    """Return DST-safe duration from now_local until target local wall-clock time."""
    target_date = now_local.date() + timedelta(days=days_ahead)
    target_local = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        hour,
        minute,
        tzinfo=now_local.tzinfo,
    )
    delta = target_local.astimezone(timezone.utc) - now_local.astimezone(timezone.utc)
    return max(delta, timedelta(minutes=15))


def compute_smart_update_interval(
    now_local: datetime,
    scan_interval_hours: int,
    yesterday_complete: bool,
) -> timedelta:
    """Compute polling interval aligned with Wiener Netze morning data publication."""
    if now_local.tzinfo is None:
        tz = dt_util.get_default_time_zone() or timezone.utc
        now_local = now_local.replace(tzinfo=tz)

    if yesterday_complete:
        return max(_next_morning_delta(now_local, 1, 9, 30), timedelta(hours=1))
    if 7 <= now_local.hour < 15:
        return timedelta(hours=1)
    if now_local.hour < 7:
        return _next_morning_delta(now_local, 0, 8, 30)
    return min(
        timedelta(hours=max(1, scan_interval_hours)),
        _next_morning_delta(now_local, 1, 8, 30),
    )


def _has_complete_yesterday_data(
    results: dict[str, dict[str, Any]], yesterday_str: str
) -> bool:
    """Return True if all active meters already have complete data for yesterday."""
    active_attrs = [
        entry.get("attributes") or {}
        for entry in results.values()
        if AsyncSmartmeter.is_active(entry.get("attributes"))
    ]
    if not active_attrs:
        return False
    return all(
        attrs.get("daily_consumption_date") == yesterday_str
        and attrs.get("daily_consumption_complete") is True
        for attrs in active_attrs
    )


def extract_recent_consumption_attrs(
    bewegungsdaten: dict[str, Any],
    expose_quarter_hour_values: bool = True,
) -> dict[str, Any]:
    """Extract latest complete-day consumption, baseload/peak load, and optional QH series."""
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
        ordered = sorted(by_day[target_day].values(), key=lambda entry: entry["start"])
        attrs.update(_extract_power_metrics(ordered))
        slots = [{"start": slot["start"], "value": slot["value"]} for slot in ordered]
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
        self.scan_interval_hours = max(
            1,
            int(
                config_entry.options.get(
                    CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS
                )
            ),
        )
        self.smart_polling = bool(
            config_entry.options.get(CONF_SMART_POLLING, DEFAULT_SMART_POLLING)
        )
        self.expose_quarter_hour_values = bool(
            config_entry.options.get(
                CONF_EXPOSE_QUARTER_HOUR_VALUES, DEFAULT_EXPOSE_QUARTER_HOUR_VALUES
            )
        )
        self.zaehlpunkte_config: list[dict[str, Any]] = list(
            config_entry.data.get(CONF_ZAEHLPUNKTE, [])
        )
        self.tariff_config = TariffConfig.from_options(config_entry.options)
        self._cost_store = Store(
            hass, COST_STATE_STORAGE_VERSION, COST_STATE_STORAGE_KEY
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
            update_interval=timedelta(hours=self.scan_interval_hours),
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
            gea_summary, hourly_solar, qh_solar = await self._sync_meter_gea(
                zaehlpunkt,
                zp_response,
                attrs,
                importer.last_imported_hourly_usage,
                prev_entry.get("gea_summary"),
            )
            if isinstance(attrs.get("quarter_hour_values"), list) and qh_solar:
                enriched_qh = []
                for slot in attrs["quarter_hour_values"]:
                    slot_copy = dict(slot)
                    if slot_copy.get("start") in qh_solar and slot_copy.get("value") is not None:
                        sol_val = min(
                            Decimal(str(slot_copy["value"])),
                            max(Decimal("0"), qh_solar[slot_copy["start"]]),
                        )
                        grid_val = max(Decimal("0"), Decimal(str(slot_copy["value"])) - sol_val)
                        slot_copy["solar"] = float(round(sol_val, 4))
                        slot_copy["grid_net"] = float(round(grid_val, 4))
                    enriched_qh.append(slot_copy)
                attrs["quarter_hour_values"] = enriched_qh

            cost_summary = await self._sync_meter_costs(
                zaehlpunkt,
                attrs,
                importer.last_imported_hourly_usage,
                prev_entry.get("cost_summary"),
                hourly_solar_usage=hourly_solar,
            )
        else:
            gea_summary = None
            cost_summary = None

        attrs["last_updated"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        return {
            "meter_reading": meter_value,
            "attributes": attrs,
            "gea_summary": gea_summary,
            "cost_summary": cost_summary,
        }

    async def _sync_meter_gea(
        self,
        zaehlpunkt: str,
        zp_response: dict[str, Any],
        attrs: dict[str, Any],
        recent_hourly_usage: dict[datetime, Decimal],
        prev_gea_summary: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[datetime, Decimal] | None, dict[str, Decimal]]:
        """Sync community solar / GEA statistics and summary for non-feeding meters."""
        if is_feeding_meter(attrs):
            return None, None, {}
        try:
            participations = await async_discover_gea_participations(
                self.async_smartmeter, zp_response, zaehlpunkt
            )
            if not participations:
                return None, None, {}
            summary, hourly_solar, qh_solar = await async_sync_gea_statistics(
                self.hass,
                self.async_smartmeter,
                zaehlpunkt,
                participations,
                recent_total_hourly_usage=recent_hourly_usage,
                target_daily_date=attrs.get("daily_consumption_date"),
            )
            if summary is not None:
                return summary.to_dict(), hourly_solar, qh_solar
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.warning("GEA community solar sync failed for %s: %s", zaehlpunkt, exc)
        return prev_gea_summary, None, {}

    async def _sync_meter_costs(
        self,
        zaehlpunkt: str,
        attrs: dict[str, Any],
        recent_hourly_usage: dict[datetime, Decimal],
        prev_cost_summary: dict[str, Any] | None,
        hourly_solar_usage: dict[datetime, Decimal] | None = None,
    ) -> dict[str, Any] | None:
        """Sync external cost statistics and return CostSummary dict for non-feeding meters."""
        if not self.tariff_config.enabled or is_feeding_meter(attrs):
            return None
        try:
            summary = await async_sync_cost_statistics(
                self.hass,
                zaehlpunkt,
                self.tariff_config,
                recent_hourly_usage=recent_hourly_usage,
                target_daily_date=attrs.get("daily_consumption_date"),
                cost_store=self._cost_store,
                hourly_solar_usage=hourly_solar_usage,
            )
            if summary is not None:
                return summary.to_dict()
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.warning("Cost statistics sync failed for %s: %s", zaehlpunkt, exc)
        return prev_cost_summary

    def _update_polling_schedule(self, results: dict[str, dict[str, Any]]) -> None:
        """Adjust update_interval for morning publish alignment when smart polling is enabled."""
        if not self.smart_polling:
            self.update_interval = timedelta(hours=self.scan_interval_hours)
            return
        now_local = dt_util.now()
        yesterday_str = (now_local.date() - timedelta(days=1)).isoformat()
        yesterday_complete = _has_complete_yesterday_data(results, yesterday_str)
        next_interval = compute_smart_update_interval(
            now_local, self.scan_interval_hours, yesterday_complete
        )
        self.update_interval = next_interval
        _LOGGER.debug(
            "Smart polling scheduled next update in %s (yesterday_complete=%s)",
            next_interval,
            yesterday_complete,
        )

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
            self._update_polling_schedule(results)
            return results
        except SmartmeterLoginError as err:
            self.smartmeter.reset()
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except (TimeoutError, RuntimeError, SmartmeterError) as err:
            if getattr(err, "code", None) == 401:
                self.smartmeter.reset()
            if self.smart_polling:
                self.update_interval = timedelta(hours=min(self.scan_interval_hours, 2))
            raise UpdateFailed(f"Error communicating with Wiener Netze API: {err}") from err
