"""WienerNetze Smartmeter sensor platform."""
from __future__ import annotations

import collections.abc
from datetime import timedelta
from typing import Optional

from homeassistant import config_entries, core
from homeassistant.components.sensor import PLATFORM_SCHEMA
from homeassistant.const import CONF_DEVICE_ID, CONF_PASSWORD, CONF_USERNAME
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
import voluptuous as vol

from .const import DOMAIN
from .coordinator import WNSMDataUpdateCoordinator, is_feeding_meter
from .wnsm_sensor import (
    WNSMBaseLoadSensor,
    WNSMCurrentPriceSensor,
    WNSMDailyConsumptionSensor,
    WNSMDailyCostSensor,
    WNSMDailyGridNetSensor,
    WNSMDailySolarSensor,
    WNSMLastReadingSensor,
    WNSMMonthlyCostProjectionSensor,
    WNSMPeakLoadSensor,
    WNSMSensor,
    WNSMSolarShareSensor,
    WNSMYtdCostSensor,
    WNSMYtdSolarSensor,
)

# Time between updating data from Wiener Netze (used by legacy YAML platform)
SCAN_INTERVAL = timedelta(minutes=60 * 6)
PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        vol.Required(CONF_DEVICE_ID): cv.string,
    }
)


async def async_setup_entry(
    hass: core.HomeAssistant,
    config_entry: config_entries.ConfigEntry,
    async_add_entities,
):
    """Set up sensors from a config entry created in the integrations UI."""
    coordinator: WNSMDataUpdateCoordinator = (
        getattr(config_entry, "runtime_data", None) or hass.data[DOMAIN][config_entry.entry_id]
    )
    entities = []
    for zp in coordinator.zaehlpunkte_config:
        zp_num = zp["zaehlpunktnummer"]
        zp_entry = (coordinator.data or {}).get(zp_num, {})
        zp_attrs = dict(zp_entry.get("attributes") or {})
        entities.extend(
            [
                WNSMSensor(coordinator=coordinator, zaehlpunkt=zp_num),
                WNSMDailyConsumptionSensor(coordinator, zp_num),
                WNSMBaseLoadSensor(coordinator, zp_num),
                WNSMPeakLoadSensor(coordinator, zp_num),
                WNSMLastReadingSensor(coordinator, zp_num),
            ]
        )
        if not is_feeding_meter(zp_attrs or zp):
            eg_raw = zp_attrs.get("energiegemeinschaft") or zp.get("energiegemeinschaft")
            has_gea = isinstance(zp_entry.get("gea_summary"), dict) or (
                isinstance(eg_raw, str)
                and eg_raw.upper() in {"TEILNEHMEND", "PARTICIPATING", "ACTIVE", "TRUE"}
            )
            if has_gea:
                entities.extend(
                    [
                        WNSMDailySolarSensor(coordinator, zp_num),
                        WNSMYtdSolarSensor(coordinator, zp_num),
                        WNSMSolarShareSensor(coordinator, zp_num),
                        WNSMDailyGridNetSensor(coordinator, zp_num),
                    ]
                )
            tariff_cfg = getattr(coordinator, "tariff_config", None)
            cost_enabled = getattr(tariff_cfg, "enabled", False) is True
            if cost_enabled:
                entities.extend(
                    [
                        WNSMDailyCostSensor(coordinator, zp_num),
                        WNSMCurrentPriceSensor(coordinator, zp_num),
                        WNSMYtdCostSensor(coordinator, zp_num),
                        WNSMMonthlyCostProjectionSensor(coordinator, zp_num),
                    ]
                )
    async_add_entities(entities)


async def async_setup_platform(
    hass: core.HomeAssistant,  # pylint: disable=unused-argument
    config: ConfigType,
    async_add_entities: collections.abc.Callable,
    discovery_info: Optional[
        DiscoveryInfoType
    ] = None,  # pylint: disable=unused-argument
) -> None:
    """Set up the sensor platform by adding it into configuration.yaml."""
    wnsm_sensor = WNSMSensor(config[CONF_USERNAME], config[CONF_PASSWORD], config[CONF_DEVICE_ID])
    async_add_entities([wnsm_sensor], update_before_add=True)
