"""Tests for GEA community solar discovery, statistics sync, solar-aware costs, and sensors."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorStateClass,
)
import pytest

from wnsm.api import Smartmeter
from wnsm.api.constants import RoleType, ValueType
from wnsm.api.errors import SmartmeterQueryError
from wnsm.config_flow import WNSMOptionsFlow
from wnsm.const import (
    CONF_COST_DISCOUNT_THRESHOLD_KWH,
    CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
    CONF_COST_MONTHLY_BASE_FEE,
    CONF_COST_PRICE_DISCOUNTED,
    CONF_COST_PRICE_STANDARD,
    CONF_COST_SOLAR_MONTHLY_BASE_FEE,
    CONF_COST_SOLAR_PRICE,
    CONF_COST_START_DATE,
    CONF_COST_TRACKING_ENABLED,
)
from wnsm.costs import (
    TariffConfig,
    calculate_hourly_costs_breakdown_and_summary,
)
from wnsm.diagnostics import async_get_config_entry_diagnostics
from wnsm.gea import (
    GEAParticipation,
    async_discover_gea_participations,
    async_sync_gea_statistics,
)
from wnsm.sensor import async_setup_entry as sensor_async_setup_entry
from wnsm.wnsm_sensor import (
    WNSMDailyGridNetSensor,
    WNSMDailySolarSensor,
    WNSMSolarShareSensor,
    WNSMYtdSolarSensor,
)


def _sample_solar_tariff() -> TariffConfig:
    return TariffConfig.from_options(
        {
            CONF_COST_TRACKING_ENABLED: True,
            CONF_COST_PRICE_DISCOUNTED: 0.20,
            CONF_COST_PRICE_STANDARD: 0.35,
            CONF_COST_DISCOUNT_THRESHOLD_KWH: 2000.0,
            CONF_COST_MONTHLY_BASE_FEE: 12.00,
            CONF_COST_SOLAR_PRICE: 0.15,
            CONF_COST_SOLAR_MONTHLY_BASE_FEE: 5.00,
            CONF_COST_INCLUDE_BASE_FEE_IN_STATS: False,
            CONF_COST_START_DATE: "2026-01-01",
        }
    )


def test_api_client_energiegemeinschaften_and_bewegungsdaten_gea_params():
    sm = Smartmeter("u", "p")
    sm._access_token = "tok"
    sm._access_token_expiration = datetime.now() + timedelta(minutes=10)
    sm.get_zaehlpunkt = MagicMock(return_value=("12345", "AT001000000000000000100001111111111", MagicMock()))

    sample_eg = [
        {
            "egId": "AT00100000000GC000001000000000001",
            "egName": "Sample Energy Community",
            "participations": [
                {
                    "participationFrom": "2024-05-01",
                    "participationTo": "9999-12-31",
                    "factors": [{"factor": "100", "status": "A"}],
                    "profiles": [{"profileRole": "G003"}, {"profileRole": "G002"}],
                }
            ],
        }
    ]
    with patch.object(sm, "_call_api", return_value=sample_eg) as call_api:
        res = sm.energiegemeinschaften("12345", "AT001000000000000000100001111111111")
    assert len(res) == 1
    assert call_api.call_args.args[0] == "user/zaehlpunkte/12345/AT001000000000000000100001111111111/energiegemeinschaften"

    with patch.object(sm, "_call_api", side_effect=SmartmeterQueryError("404", code=404)):
        assert sm.energiegemeinschaften("12345", "AT001000000000000000100001111111111") == []

    mock_bd = {"descriptor": {"zaehlpunktnummer": "AT001000000000000000100001111111111"}, "values": []}
    with patch.object(sm, "_call_api", return_value=mock_bd) as call_bd:
        sm.bewegungsdaten(
            "AT001000000000000000100001111111111",
            datetime(2026, 7, 15, tzinfo=timezone.utc),
            datetime(2026, 7, 16, tzinfo=timezone.utc),
            ValueType.QUARTER_HOUR,
            rolle=RoleType.GEA_SELF_CONSUMPTION.value,
            eg_id="AT00100000000GC000001000000000001",
        )
    query = call_bd.call_args.kwargs["query"]
    assert query["rolle"] == "G003"
    assert query["egId"] == "AT00100000000GC000001000000000001"


@pytest.mark.asyncio
async def test_discover_gea_participations_skips_non_participating_and_parses_active():
    async_sm = MagicMock()
    async_sm.get_energiegemeinschaften = AsyncMock()

    assert await async_discover_gea_participations(async_sm, {"energiegemeinschaft": None}, "AT001") == []
    async_sm.get_energiegemeinschaften.assert_not_called()

    async_sm.get_energiegemeinschaften.return_value = [
        {
            "egId": "EG-1",
            "egName": "Sample Energy Community",
            "participations": [
                {
                    "participationFrom": "2024-05-01",
                    "participationTo": "9999-12-31",
                    "factors": [{"factor": "100", "status": "A"}],
                    "profiles": [{"profileRole": "G003"}, {"profileRole": "G002"}],
                }
            ],
        }
    ]
    parts = await async_discover_gea_participations(
        async_sm,
        {"energiegemeinschaft": "TEILNEHMEND", "customerId": "12345"},
        "AT001",
    )
    assert len(parts) == 1
    assert parts[0].eg_id == "EG-1"
    assert parts[0].eg_name == "Sample Energy Community"
    assert parts[0].participation_from == date(2024, 5, 1)
    assert parts[0].has_g002 is True
    assert parts[0].has_g003 is True


@pytest.mark.asyncio
async def test_async_sync_gea_statistics_initial_and_delayed_clearing_update():
    vienna = ZoneInfo("Europe/Vienna")
    hass = MagicMock()
    recorder = MagicMock()

    async def _exec(fn, *args):
        return fn(*args)

    recorder.async_add_executor_job = AsyncMock(side_effect=_exec)

    t1 = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 7, 15, 11, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 7, 16, 10, 0, tzinfo=timezone.utc)

    async_sm = MagicMock()

    def _bd_side_effect(zp, start, end, gran, rolle=None, eg_id=None):
        if rolle == "G003":
            return {
                "unitOfMeasurement": "KWH",
                "values": [
                    {"zeitpunktVon": t1.isoformat().replace("+00:00", "Z"), "wert": 0.4, "geschaetzt": False},
                    {"zeitpunktVon": t2.isoformat().replace("+00:00", "Z"), "wert": 0.6, "geschaetzt": False},
                    {"zeitpunktVon": t3.isoformat().replace("+00:00", "Z"), "wert": 0.0, "geschaetzt": True},
                ],
            }
        return {
            "unitOfMeasurement": "KWH",
            "values": [
                {"zeitpunktVon": t1.isoformat().replace("+00:00", "Z"), "wert": 0.8, "geschaetzt": False},
                {"zeitpunktVon": t2.isoformat().replace("+00:00", "Z"), "wert": 1.2, "geschaetzt": False},
                {"zeitpunktVon": t3.isoformat().replace("+00:00", "Z"), "wert": 0.0, "geschaetzt": True},
            ],
        }

    async_sm.get_bewegungsdaten = AsyncMock(side_effect=_bd_side_effect)
    part = GEAParticipation(
        eg_id="EG-1",
        eg_name="Sample Energy Community",
        participation_from=date(2026, 7, 1),
        factor="100",
    )

    now_local = datetime(2026, 7, 17, 10, 0, tzinfo=vienna)
    with (
        patch("wnsm.gea.get_instance", return_value=recorder),
        patch("wnsm.gea.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.gea.dt_util.now", return_value=now_local),
        patch("wnsm.gea.get_last_statistics", return_value={}),
        patch(
            "wnsm.gea.statistics_during_period",
            return_value={
                "wnsm:at001": [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 1.0},
                    {"start": t2.timestamp(), "state": 1.0, "sum": 2.0},
                    {"start": t3.timestamp(), "state": 1.5, "sum": 3.5},
                ]
            },
        ),
        patch("wnsm.gea.async_add_external_statistics") as add_ext,
    ):
        summary, hourly_solar, qh_solar = await async_sync_gea_statistics(
            hass,
            async_sm,
            "AT001",
            [part],
            target_daily_date="2026-07-16",
        )

    assert summary is not None
    assert summary.ytd_total_kwh == 3.5
    assert summary.ytd_solar_kwh == 1.0
    assert summary.ytd_grid_net_kwh == 2.5
    assert summary.ytd_allocated_kwh == 2.0
    assert summary.ytd_solar_share_pct == 28.6
    assert summary.ytd_solar_utilization_pct == 50.0
    assert summary.daily_solar_pending is True
    assert summary.latest_nonzero_solar_date == "2026-07-15"
    assert summary.latest_nonzero_solar_kwh == 1.0
    assert add_ext.call_count == 3  # _solar, _solar_allocated, _grid_net

    # Now simulate delayed GEA clearing where t3 updates from 0.0 -> 0.5 kWh
    def _bd_cleared(zp, start, end, gran, rolle=None, eg_id=None):
        if rolle == "G003":
            return {
                "unitOfMeasurement": "KWH",
                "values": [
                    {"zeitpunktVon": t1.isoformat().replace("+00:00", "Z"), "wert": 0.4, "geschaetzt": False},
                    {"zeitpunktVon": t2.isoformat().replace("+00:00", "Z"), "wert": 0.6, "geschaetzt": False},
                    {"zeitpunktVon": t3.isoformat().replace("+00:00", "Z"), "wert": 0.5, "geschaetzt": False},
                ],
            }
        return {
            "unitOfMeasurement": "KWH",
            "values": [
                {"zeitpunktVon": t1.isoformat().replace("+00:00", "Z"), "wert": 0.8, "geschaetzt": False},
                {"zeitpunktVon": t2.isoformat().replace("+00:00", "Z"), "wert": 1.2, "geschaetzt": False},
                {"zeitpunktVon": t3.isoformat().replace("+00:00", "Z"), "wert": 0.9, "geschaetzt": False},
            ],
        }

    async_sm.get_bewegungsdaten = AsyncMock(side_effect=_bd_cleared)
    with (
        patch("wnsm.gea.get_instance", return_value=recorder),
        patch("wnsm.gea.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.gea.dt_util.now", return_value=now_local),
        patch(
            "wnsm.gea.get_last_statistics",
            return_value={"wnsm:at001_solar": [{"start": t3.timestamp(), "state": 0.0, "sum": 1.0}]},
        ),
        patch(
            "wnsm.gea.statistics_during_period",
            return_value={
                "wnsm:at001": [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 1.0},
                    {"start": t2.timestamp(), "state": 1.0, "sum": 2.0},
                    {"start": t3.timestamp(), "state": 1.5, "sum": 3.5},
                ],
                "wnsm:at001_solar": [
                    {"start": t1.timestamp(), "state": 0.4, "sum": 0.4},
                    {"start": t2.timestamp(), "state": 0.6, "sum": 1.0},
                    {"start": t3.timestamp(), "state": 0.0, "sum": 1.0},
                ],
                "wnsm:at001_solar_allocated": [
                    {"start": t1.timestamp(), "state": 0.8, "sum": 0.8},
                    {"start": t2.timestamp(), "state": 1.2, "sum": 2.0},
                    {"start": t3.timestamp(), "state": 0.0, "sum": 2.0},
                ],
                "wnsm:at001_grid_net": [
                    {"start": t1.timestamp(), "state": 0.6, "sum": 0.6},
                    {"start": t2.timestamp(), "state": 0.4, "sum": 1.0},
                    {"start": t3.timestamp(), "state": 1.5, "sum": 2.5},
                ],
            },
        ),
        patch("wnsm.gea.async_add_external_statistics") as add_ext2,
    ):
        summary2, _, _ = await async_sync_gea_statistics(
            hass,
            async_sm,
            "AT001",
            [part],
            target_daily_date="2026-07-16",
        )

    assert summary2 is not None
    assert summary2.ytd_solar_kwh == 1.5
    assert summary2.ytd_grid_net_kwh == 2.0
    assert summary2.daily_solar_pending is False
    assert summary2.daily_solar_kwh == 0.5
    assert add_ext2.call_count == 3


def test_costs_with_solar_only_counts_restnetzbezug_against_discount_quota():
    vienna = ZoneInfo("Europe/Vienna")
    tariff = _sample_solar_tariff()
    now_local = datetime(2026, 12, 2, 12, 0, tzinfo=vienna)

    # 2700 kWh total: 900 kWh solar + 1800 kWh Restnetzbezug -> ALL grid kWh remain in discounted tier (<= 2000)!
    t1 = datetime(2026, 7, 15, 10, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    total_usage = {t1: Decimal("2200.0"), t2: Decimal("500.0")}
    solar_usage = {t1: Decimal("800.0"), t2: Decimal("100.0")}

    grid_pts, solar_pts, summary = calculate_hourly_costs_breakdown_and_summary(
        hourly_usage_utc=total_usage,
        tariff=tariff,
        tz=vienna,
        now_local=now_local,
        cost_statistic_id="wnsm:at001_cost",
        target_daily_date="2026-11-30",
        hourly_solar_usage_utc=solar_usage,
        solar_cost_statistic_id="wnsm:at001_solar_cost",
    )

    assert len(grid_pts) == 2
    assert len(solar_pts) == 2
    assert summary.ytd_consumption_kwh == 2700.0
    assert summary.ytd_solar_kwh == 900.0
    assert summary.ytd_grid_net_kwh == 1800.0
    assert summary.current_tier == "discounted"
    assert summary.remaining_discount_kwh == 200.0
    assert summary.standard_kwh_used == 0.0
    assert summary.grid_energy_cost_ytd_eur == round(1800.0 * 0.20, 2)
    assert summary.solar_energy_cost_ytd_eur == round(900.0 * 0.15, 2)
    assert summary.energy_cost_ytd_eur == round(1800.0 * 0.20 + 900.0 * 0.15, 2)
    assert summary.solar_savings_ytd_eur > 0
    assert summary.daily_solar_kwh == 100.0
    assert summary.daily_grid_net_kwh == 400.0


@pytest.mark.asyncio
async def test_options_flow_and_gea_sensors_and_diagnostics():
    entry = MagicMock()
    entry.entry_id = "entry-gea"
    entry.version = 1
    entry.data = {
        "username": "user@example.com",
        "password": "secret",
        "zaehlpunkte": [{"zaehlpunktnummer": "AT001000000000000000100001111111111"}],
    }
    entry.options = {}

    flow = WNSMOptionsFlow()
    flow.hass = MagicMock()
    flow.handler = "entry-gea"
    with patch.object(
        type(flow), "config_entry", new_callable=lambda: property(lambda self: entry)
    ):
        res = await flow.async_step_init(
            {
                "smart_polling": True,
                "scan_interval_hours": 6,
                "expose_quarter_hour_values": True,
                CONF_COST_TRACKING_ENABLED: True,
                CONF_COST_PRICE_DISCOUNTED: 0.20,
                CONF_COST_PRICE_STANDARD: 0.35,
                CONF_COST_DISCOUNT_THRESHOLD_KWH: 2000.0,
                CONF_COST_MONTHLY_BASE_FEE: 12.00,
                CONF_COST_SOLAR_PRICE: 0.15,
                CONF_COST_SOLAR_MONTHLY_BASE_FEE: 5.00,
                CONF_COST_INCLUDE_BASE_FEE_IN_STATS: False,
                CONF_COST_START_DATE: "2026-01-01",
            }
        )
    assert res["type"] == "create_entry"
    assert res["data"][CONF_COST_SOLAR_PRICE] == 0.15
    assert res["data"][CONF_COST_SOLAR_MONTHLY_BASE_FEE] == 5.0

    # Sensor registration & restoration
    zp = "AT001000000000000000100001111111111"
    coord = MagicMock()
    coord.last_update_success = True
    coord.smart_polling = True
    coord.scan_interval_hours = 6
    coord.expose_quarter_hour_values = True
    coord.update_interval = timedelta(hours=6)
    coord.zaehlpunkte_config = [{"zaehlpunktnummer": zp, "type": "TAGSTROM"}]
    coord.tariff_config = _sample_solar_tariff()
    coord.data = {
        zp: {
            "meter_reading": 12345.6,
            "attributes": {"type": "TAGSTROM", "energiegemeinschaft": "TEILNEHMEND"},
            "gea_summary": {
                "eg_id": "AT00100000000GC000001000000000001",
                "eg_name": "Sample Energy Community",
                "participation_from": "2024-05-01",
                "daily_date": "2026-11-30",
                "daily_solar_kwh": 0.0,
                "daily_allocated_kwh": 0.0,
                "daily_grid_net_kwh": 4.0,
                "daily_total_kwh": 4.0,
                "daily_solar_share_pct": 0.0,
                "daily_solar_pending": True,
                "latest_nonzero_solar_date": "2026-11-25",
                "latest_nonzero_solar_kwh": 0.25,
                "current_month_solar_kwh": 25.0,
                "current_month_grid_net_kwh": 120.0,
                "current_month_total_kwh": 145.0,
                "current_month_solar_share_pct": 17.2,
                "ytd_solar_kwh": 700.0,
                "ytd_allocated_kwh": 1000.0,
                "ytd_grid_net_kwh": 1500.0,
                "ytd_total_kwh": 2200.0,
                "ytd_solar_share_pct": 31.8,
                "ytd_solar_utilization_pct": 70.0,
                "year": 2026,
                "solar_statistic_id": f"wnsm:{zp.lower()}_solar",
                "solar_allocated_statistic_id": f"wnsm:{zp.lower()}_solar_allocated",
                "grid_net_statistic_id": f"wnsm:{zp.lower()}_grid_net",
            },
            "cost_summary": {
                "daily_cost_eur": 0.80,
                "total_cost_ytd_eur": 550.0,
                "cost_statistic_id": f"wnsm:{zp.lower()}_cost",
                "solar_cost_statistic_id": f"wnsm:{zp.lower()}_solar_cost",
            },
        }
    }
    entry.runtime_data = coord

    added = []
    await sensor_async_setup_entry(MagicMock(), entry, added.extend)
    # 5 core + 4 GEA + 4 cost = 13 sensors
    assert len(added) == 13

    daily_solar = next(e for e in added if isinstance(e, WNSMDailySolarSensor))
    ytd_solar = next(e for e in added if isinstance(e, WNSMYtdSolarSensor))
    share_solar = next(e for e in added if isinstance(e, WNSMSolarShareSensor))
    daily_grid = next(e for e in added if isinstance(e, WNSMDailyGridNetSensor))

    assert daily_solar.native_value == 0.0
    assert ytd_solar.native_value == 700.0
    assert ytd_solar.device_class == SensorDeviceClass.ENERGY
    assert ytd_solar.state_class == SensorStateClass.TOTAL
    assert share_solar.native_value == 31.8
    assert share_solar.state_class == SensorStateClass.MEASUREMENT
    assert daily_grid.native_value == 4.0

    # Diagnostics redaction check
    diag = await async_get_config_entry_diagnostics(MagicMock(), entry)
    dumped = json.dumps(diag)
    assert "AT00100000000GC000001000000000001" not in dumped
    assert f"wnsm:{zp.lower()}_solar" not in dumped
    assert f"wnsm:{zp.lower()}_solar_cost" not in dumped
    assert "Sample Energy Community" in dumped
