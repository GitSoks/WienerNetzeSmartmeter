"""Diagnostics support for Wiener Netze Smartmeter."""
from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .coordinator import WNSMDataUpdateCoordinator

TO_REDACT = {
    CONF_USERNAME,
    CONF_PASSWORD,
    "zaehlpunktnummer",
    "zaehlpunkt",
    "customerId",
    "geschaeftspartner",
    "equipmentNumber",
    "deviceId",
    "street",
    "streetNumber",
    "zip",
    "city",
    "address",
    "name",
    "label",
    "longitude",
    "latitude",
    "cost_statistic_id",
    "solar_cost_statistic_id",
    "solar_statistic_id",
    "solar_allocated_statistic_id",
    "grid_net_statistic_id",
    "eg_id",
}


def _summarize_meter_diagnostics(
    index: int, zaehlpunkt: str, entry_data: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    attrs = dict(entry_data.get("attributes") or {})
    redacted_attrs = async_redact_data(
        {k: v for k, v in attrs.items() if k != "quarter_hour_values"},
        TO_REDACT,
    )
    raw_cost = entry_data.get("cost_summary")
    redacted_cost = (
        async_redact_data(dict(raw_cost), TO_REDACT)
        if isinstance(raw_cost, dict)
        else None
    )
    raw_gea = entry_data.get("gea_summary")
    redacted_gea = (
        async_redact_data(dict(raw_gea), TO_REDACT)
        if isinstance(raw_gea, dict)
        else None
    )
    short_suffix = zaehlpunkt[-4:] if len(zaehlpunkt) >= 4 else zaehlpunkt
    summary_payload: dict[str, Any] = {
        "suffix": f"...{short_suffix}",
        "meter_reading": entry_data.get("meter_reading"),
        "attributes": redacted_attrs,
    }
    if redacted_gea is not None:
        summary_payload["gea_summary"] = redacted_gea
    if redacted_cost is not None:
        summary_payload["cost_summary"] = redacted_cost
    return f"meter_{index}", summary_payload


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry with all PII/credentials redacted."""
    coordinator: WNSMDataUpdateCoordinator | None = getattr(
        entry, "runtime_data", None
    ) or hass.data.get(DOMAIN, {}).get(entry.entry_id)

    payload: dict[str, Any] = {
        "entry": {
            "entry_id": entry.entry_id,
            "version": entry.version,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": dict(entry.options),
        },
        "coordinator": None,
        "meters": {},
    }

    if coordinator is not None:
        interval = coordinator.update_interval
        tariff_cfg = getattr(coordinator, "tariff_config", None)
        cost_enabled = (
            tariff_cfg.enabled
            if isinstance(getattr(tariff_cfg, "enabled", None), bool)
            else False
        )
        payload["coordinator"] = {
            "last_update_success": coordinator.last_update_success,
            "smart_polling": coordinator.smart_polling,
            "scan_interval_hours": coordinator.scan_interval_hours,
            "expose_quarter_hour_values": coordinator.expose_quarter_hour_values,
            "cost_tracking_enabled": cost_enabled,
            "update_interval_seconds": interval.total_seconds() if interval else None,
            "configured_meter_count": len(coordinator.zaehlpunkte_config),
        }
        meters: dict[str, Any] = {}
        for idx, (zp_num, meter_data) in enumerate((coordinator.data or {}).items(), start=1):
            key, summary = _summarize_meter_diagnostics(idx, zp_num, meter_data)
            meters[key] = summary
        payload["meters"] = meters

    return payload
