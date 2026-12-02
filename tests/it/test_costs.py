"""Tests for WNSM tiered electricity cost tracking, stats sync, options, and sensors."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder.statistics import StatisticMeanType
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorExtraStoredData,
    SensorStateClass,
)
import pytest

from wnsm.config_flow import WNSMOptionsFlow
from wnsm.const import (
    CONF_COST_DISCOUNT_THRESHOLD_KWH,
    CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
    CONF_COST_MONTHLY_BASE_FEE,
    CONF_COST_PRICE_DISCOUNTED,
    CONF_COST_PRICE_STANDARD,
    CONF_COST_SOLAR_MONTHLY_BASE_FEE,
    CONF_COST_SOLAR_PRICE,
    CONF_COST_SOLAR_START_DATE,
    CONF_COST_SOMMER_SNAP_DISCOUNT,
    CONF_COST_START_DATE,
    CONF_COST_TARIFF_PERIODS,
    CONF_COST_TRACKING_ENABLED,
    CONF_EXPOSE_QUARTER_HOUR_VALUES,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SMART_POLLING,
    CONF_ZAEHLPUNKTE,
)
from wnsm.costs import (
    TariffConfig,
    async_sync_cost_statistics,
    calculate_hourly_costs_and_summary,
    calculate_hourly_costs_breakdown_and_summary,
)
from wnsm.diagnostics import async_get_config_entry_diagnostics
from wnsm.sensor import async_setup_entry as sensor_async_setup_entry
from wnsm.wnsm_sensor import (
    WNSMCurrentPriceSensor,
    WNSMDailyCostSensor,
    WNSMMonthlyCostProjectionSensor,
    WNSMYtdCostSensor,
)


def _sample_tariff(
    include_base_in_stats: bool = False,
    start_date: str = "2026-01-01",
    threshold: float = 2000.0,
) -> TariffConfig:
    return TariffConfig.from_options(
        {
            CONF_COST_TRACKING_ENABLED: True,
            CONF_COST_PRICE_DISCOUNTED: 0.20,
            CONF_COST_PRICE_STANDARD: 0.35,
            CONF_COST_DISCOUNT_THRESHOLD_KWH: threshold,
            CONF_COST_MONTHLY_BASE_FEE: 12.00,
            CONF_COST_INCLUDE_BASE_FEE_IN_STATS: include_base_in_stats,
            CONF_COST_START_DATE: start_date,
        }
    )


def test_tiered_pricing_splits_threshold_hour_and_resets_on_local_jan1():
    vienna = ZoneInfo("Europe/Vienna")
    tariff = _sample_tariff(threshold=2000.0)

    # 2025-12-31 22:00 UTC = 2025-12-31 23:00 CET -> belongs to 2025 (excluded by start_date)
    # 2025-12-31 23:00 UTC = 2026-01-01 00:00 CET -> first hour of 2026
    # 2026-12-31 23:00 UTC = 2027-01-01 00:00 CET -> resets to 2027 discounted tier
    usage = {
        datetime(2025, 12, 31, 22, 0, tzinfo=timezone.utc): Decimal("50.0"),
        datetime(2025, 12, 31, 23, 0, tzinfo=timezone.utc): Decimal("1999.5"),
        datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc): Decimal("1.5"),
        datetime(2026, 11, 30, 11, 0, tzinfo=timezone.utc): Decimal("2.0"),
        datetime(2026, 12, 31, 23, 0, tzinfo=timezone.utc): Decimal("10.0"),
    }

    now_2026 = datetime(2026, 12, 2, 12, 0, tzinfo=vienna)
    points, summary_2026 = calculate_hourly_costs_and_summary(
        usage,
        tariff,
        vienna,
        now_2026,
        "wnsm:at001_cost",
        target_daily_date="2026-11-30",
    )

    # 2025 hour excluded; 4 billed hours remain
    assert len(points) == 4
    # Hour crossing threshold: 0.5 * 0.20 + 1.0 * 0.35 = 0.45
    assert points[1][1] == Decimal("0.45")
    # Hour strictly above threshold: 2.0 * 0.35 = 0.70
    assert points[2][1] == Decimal("0.70")
    # 2027 Jan 1 00:00 CET resets to discounted rate: 10.0 * 0.20 = 2.00
    assert points[3][1] == Decimal("2.00")

    assert summary_2026.year == 2026
    assert summary_2026.ytd_consumption_kwh == 2003.0
    assert summary_2026.discounted_kwh_used == 2000.0
    assert summary_2026.standard_kwh_used == 3.0
    assert summary_2026.remaining_discount_kwh == 0.0
    assert summary_2026.current_tier == "standard"
    assert summary_2026.current_price_eur_per_kwh == 0.35
    assert summary_2026.daily_consumption_date == "2026-11-30"
    assert summary_2026.daily_consumption_kwh == 3.5
    assert summary_2026.daily_energy_cost_eur == 1.15

    # Check Jan 1, 2027 active year summary resets cleanly
    now_2027 = datetime(2027, 1, 1, 8, 0, tzinfo=vienna)
    _, summary_2027 = calculate_hourly_costs_and_summary(
        usage, tariff, vienna, now_2027, "wnsm:at001_cost"
    )
    assert summary_2027.year == 2027
    assert summary_2027.ytd_consumption_kwh == 10.0
    assert summary_2027.remaining_discount_kwh == 1990.0
    assert summary_2027.current_tier == "discounted"
    assert summary_2027.current_price_eur_per_kwh == 0.20


def test_2026_sample_tariff_ytd_base_fee_and_optional_stat_proration():
    vienna = ZoneInfo("Europe/Vienna")
    # 1,980.0 kWh from Jan 1 through Nov 30, 2026 (11 complete months)
    usage = {
        datetime(2025, 12, 31, 23, 0, tzinfo=timezone.utc): Decimal("1974.0"),
        datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc): Decimal("6.0"),
    }
    now_local = datetime(2026, 12, 2, 13, 0, tzinfo=vienna)

    tariff_no_base = _sample_tariff(include_base_in_stats=False)
    pts_no_base, summary = calculate_hourly_costs_and_summary(
        usage, tariff_no_base, vienna, now_local, "wnsm:at001_cost", "2026-11-30"
    )

    assert summary.ytd_consumption_kwh == 1980.0
    assert summary.remaining_discount_kwh == 20.0
    assert summary.discount_used_percent == 99.0
    assert summary.current_tier == "discounted"
    assert summary.current_price_eur_per_kwh == 0.20
    assert summary.energy_cost_ytd_eur == 396.0
    assert summary.base_fee_ytd_eur == 132.0
    assert summary.total_cost_ytd_eur == 528.0
    assert summary.daily_energy_cost_eur == 1.2
    assert summary.daily_base_fee_eur == 0.4
    assert summary.daily_cost_eur == 1.2
    assert summary.daily_total_with_base_fee_eur == 1.6
    assert pts_no_base[-1][2] == Decimal("396.00")

    # With include_base_fee_in_stats=True in November (720 hours -> 12.00/720)
    tariff_with_base = _sample_tariff(include_base_in_stats=True)
    pts_with_base, summary_with_base = calculate_hourly_costs_and_summary(
        usage, tariff_with_base, vienna, now_local, "wnsm:at001_cost", "2026-11-30"
    )
    jan_hour_fee = Decimal("12.00") / Decimal("744")
    nov_hour_fee = Decimal("12.00") / Decimal("720")
    assert pts_with_base[0][1] == Decimal("1974.0") * Decimal("0.20") + jan_hour_fee
    assert pts_with_base[1][1] == Decimal("6.0") * Decimal("0.20") + nov_hour_fee
    assert summary_with_base.daily_cost_eur == 1.6


@pytest.mark.asyncio
async def test_async_sync_cost_statistics_backfill_incremental_and_rebuild():
    vienna = ZoneInfo("Europe/Vienna")
    hass = MagicMock()
    recorder = MagicMock()

    async def _exec(fn, *args):
        return fn(*args)

    recorder.async_add_executor_job = AsyncMock(side_effect=_exec)

    stored_payload: dict = {}
    mock_store = MagicMock()
    mock_store.async_load = AsyncMock(side_effect=lambda: stored_payload.get("data"))

    async def _save(data):
        stored_payload["data"] = data

    mock_store.async_save = AsyncMock(side_effect=_save)

    energy_stat_id = "wnsm:at001"
    cost_stat_id = "wnsm:at001_cost"
    t1 = datetime(2026, 11, 29, 23, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    t3 = datetime(2026, 11, 30, 1, 0, tzinfo=timezone.utc)

    tariff = _sample_tariff()
    now_local = datetime(2026, 12, 2, 10, 0, tzinfo=vienna)

    # 1. Initial backfill: DB has t1 & t2, overlay adds t3 before recorder flush
    with (
        patch("wnsm.costs.get_instance", return_value=recorder),
        patch("wnsm.costs.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.costs.dt_util.now", return_value=now_local),
        patch(
            "wnsm.costs.statistics_during_period",
            return_value={
                energy_stat_id: [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 100.0},
                    {"start": t2.timestamp(), "state": 2.0, "sum": 102.0},
                ]
            },
        ),
        patch("wnsm.costs.get_last_statistics", return_value={}),
        patch("wnsm.costs.async_add_external_statistics") as add_ext,
    ):
        summary = await async_sync_cost_statistics(
            hass,
            "AT001",
            tariff,
            recent_hourly_usage={t3: Decimal("3.0")},
            target_daily_date="2026-11-30",
            cost_store=mock_store,
        )

    assert summary is not None
    assert summary.ytd_consumption_kwh == 6.0
    add_ext.assert_called_once()
    meta, rows = add_ext.call_args.args[1], add_ext.call_args.args[2]
    assert meta["statistic_id"] == cost_stat_id
    assert meta["unit_of_measurement"] == "EUR"
    assert meta["unit_class"] is None
    assert meta["mean_type"] == StatisticMeanType.NONE
    assert meta["has_sum"] is True
    assert len(rows) == 3
    assert rows[-1]["sum"] == round(6.0 * 0.20, 6)

    # 2. Same state -> 0 new writes
    with (
        patch("wnsm.costs.get_instance", return_value=recorder),
        patch("wnsm.costs.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.costs.dt_util.now", return_value=now_local),
        patch(
            "wnsm.costs.statistics_during_period",
            return_value={
                energy_stat_id: [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 100.0},
                    {"start": t2.timestamp(), "state": 2.0, "sum": 102.0},
                    {"start": t3.timestamp(), "state": 3.0, "sum": 105.0},
                ]
            },
        ),
        patch(
            "wnsm.costs.get_last_statistics",
            return_value={cost_stat_id: [{"start": t3.timestamp(), "sum": 1.2, "state": 0.6}]},
        ),
        patch("wnsm.costs.async_add_external_statistics") as add_ext_noop,
    ):
        await async_sync_cost_statistics(hass, "AT001", tariff, cost_store=mock_store)
    add_ext_noop.assert_not_called()

    # 3. New hour t4 arrives -> writes ONLY t4 incrementally
    t4 = t3 + timedelta(hours=1)
    with (
        patch("wnsm.costs.get_instance", return_value=recorder),
        patch("wnsm.costs.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.costs.dt_util.now", return_value=now_local),
        patch(
            "wnsm.costs.statistics_during_period",
            return_value={
                energy_stat_id: [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 100.0},
                    {"start": t2.timestamp(), "state": 2.0, "sum": 102.0},
                    {"start": t3.timestamp(), "state": 3.0, "sum": 105.0},
                    {"start": t4.timestamp(), "state": 4.0, "sum": 109.0},
                ]
            },
        ),
        patch(
            "wnsm.costs.get_last_statistics",
            return_value={cost_stat_id: [{"start": t3.timestamp(), "sum": 1.2, "state": 0.6}]},
        ),
        patch("wnsm.costs.async_add_external_statistics") as add_ext_inc,
    ):
        await async_sync_cost_statistics(hass, "AT001", tariff, cost_store=mock_store)
    add_ext_inc.assert_called_once()
    inc_rows = add_ext_inc.call_args.args[2]
    assert len(inc_rows) == 1
    assert inc_rows[0]["start"] == t4
    assert inc_rows[0]["sum"] == round(10.0 * 0.20, 6)

    # 4. Tariff price change -> full rebuild of all 4 rows
    new_tariff = TariffConfig.from_options(
        {
            CONF_COST_TRACKING_ENABLED: True,
            CONF_COST_PRICE_DISCOUNTED: 0.25,
            CONF_COST_PRICE_STANDARD: 0.40,
            CONF_COST_DISCOUNT_THRESHOLD_KWH: 2000.0,
            CONF_COST_MONTHLY_BASE_FEE: 12.00,
            CONF_COST_START_DATE: "2026-01-01",
        }
    )
    with (
        patch("wnsm.costs.get_instance", return_value=recorder),
        patch("wnsm.costs.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.costs.dt_util.now", return_value=now_local),
        patch(
            "wnsm.costs.statistics_during_period",
            return_value={
                energy_stat_id: [
                    {"start": t1.timestamp(), "state": 1.0, "sum": 100.0},
                    {"start": t2.timestamp(), "state": 2.0, "sum": 102.0},
                    {"start": t3.timestamp(), "state": 3.0, "sum": 105.0},
                    {"start": t4.timestamp(), "state": 4.0, "sum": 109.0},
                ]
            },
        ),
        patch(
            "wnsm.costs.get_last_statistics",
            return_value={cost_stat_id: [{"start": t4.timestamp(), "sum": 2.0, "state": 0.8}]},
        ),
        patch("wnsm.costs.async_add_external_statistics") as add_ext_rebuild,
    ):
        await async_sync_cost_statistics(hass, "AT001", new_tariff, cost_store=mock_store)
    add_ext_rebuild.assert_called_once()
    rebuild_rows = add_ext_rebuild.call_args.args[2]
    assert len(rebuild_rows) == 4
    assert rebuild_rows[-1]["sum"] == 2.5


@pytest.mark.asyncio
async def test_options_flow_validates_cost_start_date_and_saves_tariff():
    entry = MagicMock()
    entry.options = {
        CONF_SMART_POLLING: True,
        CONF_SCAN_INTERVAL_HOURS: 6,
        CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
    }
    flow = WNSMOptionsFlow()
    flow.hass = MagicMock()
    flow.handler = "entry-1"
    with patch.object(
        type(flow), "config_entry", new_callable=lambda: property(lambda self: entry)
    ):
        res_err = await flow.async_step_init(
            {
                CONF_SMART_POLLING: True,
                CONF_SCAN_INTERVAL_HOURS: 6,
                CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
                CONF_COST_TRACKING_ENABLED: True,
                CONF_COST_PRICE_DISCOUNTED: 0.20,
                CONF_COST_PRICE_STANDARD: 0.35,
                CONF_COST_DISCOUNT_THRESHOLD_KWH: 2000.0,
                CONF_COST_MONTHLY_BASE_FEE: 12.00,
                CONF_COST_INCLUDE_BASE_FEE_IN_STATS: False,
                CONF_COST_START_DATE: "31-12-2026",
            }
        )
        assert res_err["type"] == "form"
        assert res_err["errors"] == {CONF_COST_START_DATE: "invalid_date"}

        res_ok = await flow.async_step_init(
            {
                CONF_SMART_POLLING: True,
                CONF_SCAN_INTERVAL_HOURS: 6,
                CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
                CONF_COST_TRACKING_ENABLED: True,
                CONF_COST_PRICE_DISCOUNTED: 0.20,
                CONF_COST_PRICE_STANDARD: 0.35,
                CONF_COST_DISCOUNT_THRESHOLD_KWH: 2000.0,
                CONF_COST_MONTHLY_BASE_FEE: 12.00,
                CONF_COST_INCLUDE_BASE_FEE_IN_STATS: False,
                CONF_COST_START_DATE: " 2026-01-01 ",
            }
        )
        assert res_ok["type"] == "create_entry"
        assert res_ok["data"][CONF_COST_START_DATE] == "2026-01-01"
        assert res_ok["data"][CONF_COST_PRICE_DISCOUNTED] == 0.20


@pytest.mark.asyncio
async def test_cost_sensors_setup_filtering_restore_and_diagnostics_redaction():
    coord = MagicMock()
    coord.last_update_success = True
    coord.smart_polling = True
    coord.scan_interval_hours = 6
    coord.expose_quarter_hour_values = True
    coord.update_interval = timedelta(hours=1)
    coord.async_add_listener = MagicMock(return_value=lambda: None)
    coord.tariff_config = _sample_tariff()
    coord.zaehlpunkte_config = [
        {"zaehlpunktnummer": "AT001000000000000000100001111111111", "type": "TAGSTROM"},
        {"zaehlpunktnummer": "AT0010000000000000001000099999999", "type": "EINSPEISUNG"},
    ]

    summary_dict = {
        "daily_cost_eur": 1.20,
        "daily_consumption_date": "2026-11-30",
        "daily_consumption_kwh": 6.0,
        "daily_energy_cost_eur": 1.20,
        "daily_base_fee_eur": 0.40,
        "daily_total_with_base_fee_eur": 1.60,
        "effective_price_eur_per_kwh": 0.20,
        "current_price_eur_per_kwh": 0.20,
        "current_tier": "discounted",
        "discounted_price_eur_per_kwh": 0.20,
        "standard_price_eur_per_kwh": 0.35,
        "discount_threshold_kwh": 2000.0,
        "ytd_consumption_kwh": 1980.0,
        "remaining_discount_kwh": 20.0,
        "discount_used_percent": 99.0,
        "discounted_kwh_used": 1980.0,
        "standard_kwh_used": 0.0,
        "energy_cost_ytd_eur": 396.0,
        "base_fee_ytd_eur": 132.0,
        "total_cost_ytd_eur": 528.0,
        "year": 2026,
        "monthly_base_fee_eur": 12.0,
        "current_month_kwh": 0.0,
        "current_month_energy_cost_eur": 0.0,
        "current_month_total_with_base_fee_eur": 12.0,
        "last_30d_kwh": 210.0,
        "last_30d_energy_cost_eur": 44.42,
        "projected_monthly_kwh": 213.06,
        "projected_energy_cost_eur": 74.47,
        "monthly_cost_estimate_eur": 87.94,
        "cost_statistic_id": "wnsm:at001000000000000000100001111111111_cost",
    }

    zp_main = "AT001000000000000000100001111111111"
    zp_feed = "AT0010000000000000001000099999999"
    coord.data = {
        zp_main: {"meter_reading": 10000.0, "attributes": {"type": "TAGSTROM"}, "cost_summary": summary_dict},
        zp_feed: {"meter_reading": 500.0, "attributes": {"type": "EINSPEISUNG"}, "cost_summary": None},
    }

    added: list = []
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.version = 1
    entry.data = {"username": "u", "password": "p", CONF_ZAEHLPUNKTE: coord.zaehlpunkte_config}
    entry.options = {CONF_COST_TRACKING_ENABLED: True}
    entry.runtime_data = coord

    await sensor_async_setup_entry(MagicMock(), entry, added.extend)
    # Consumption meter gets 5 base + 4 cost = 9; feeding meter gets 5 base = 5 -> 14 total
    assert len(added) == 14
    cost_entities = [
        ent
        for ent in added
        if isinstance(
            ent,
            (
                WNSMDailyCostSensor,
                WNSMCurrentPriceSensor,
                WNSMYtdCostSensor,
                WNSMMonthlyCostProjectionSensor,
            ),
        )
    ]
    assert len(cost_entities) == 4
    assert all(ent.zaehlpunkt == zp_main for ent in cost_entities)

    daily_c, price_c, ytd_c, proj_c = cost_entities
    assert daily_c.device_class == SensorDeviceClass.MONETARY
    assert daily_c.state_class is None
    assert daily_c.native_value == 1.20
    assert daily_c.extra_state_attributes["daily_total_with_base_fee_eur"] == 1.60

    assert price_c.device_class is None
    assert price_c.state_class == SensorStateClass.MEASUREMENT
    assert price_c.native_unit_of_measurement == "EUR/kWh"
    assert price_c.native_value == 0.20
    assert price_c.extra_state_attributes["remaining_discount_kwh"] == 20.0

    assert ytd_c.device_class == SensorDeviceClass.MONETARY
    assert ytd_c.state_class == SensorStateClass.TOTAL
    assert ytd_c.native_value == 528.0
    assert ytd_c.extra_state_attributes["base_fee_ytd_eur"] == 132.0

    assert proj_c.device_class == SensorDeviceClass.MONETARY
    assert proj_c.state_class is None
    assert proj_c.native_value == 87.94

    # RestoreSensor fallback when coordinator data is momentarily empty after restart
    coord.data = {zp_main: {"meter_reading": None, "attributes": {}, "cost_summary": None}}
    mock_state = MagicMock()
    mock_state.attributes = {"remaining_discount_kwh": 20.0, "friendly_name": "DropMe"}
    price_c.hass = MagicMock()
    price_c.async_get_last_sensor_data = AsyncMock(
        return_value=SensorExtraStoredData(0.20, "EUR/kWh")
    )
    price_c.async_get_last_state = AsyncMock(return_value=mock_state)
    await price_c.async_added_to_hass()
    assert price_c.native_value == 0.20
    assert price_c.extra_state_attributes == {"remaining_discount_kwh": 20.0}

    # Diagnostics redacts cost_statistic_id (contains zaehlpunkt) while keeping metrics
    coord.data = {
        zp_main: {"meter_reading": 10000.0, "attributes": {"type": "TAGSTROM"}, "cost_summary": summary_dict}
    }
    diag = await async_get_config_entry_diagnostics(MagicMock(), entry)
    serialized = json.dumps(diag)
    assert zp_main not in serialized
    assert zp_main.lower() not in serialized
    assert diag["coordinator"]["cost_tracking_enabled"] is True
    assert diag["meters"]["meter_1"]["cost_summary"]["total_cost_ytd_eur"] == 528.0


def test_sommer_snap_window_multi_period_and_independent_solar_start_date():
    vienna = ZoneInfo("Europe/Vienna")
    periods = [
        {
            "start_date": "2026-02-06",
            "end_date": "2026-02-28",
            "label": "Plan A Initial",
            "discounted_price": 0.21,
            "standard_price": 0.35,
            "discount_threshold_kwh": 2000.0,
            "monthly_base_fee": 14.00,
            "sommer_snap_discount": 0.0,
        },
        {
            "start_date": "2026-03-01",
            "end_date": "2026-12-31",
            "label": "Plan A Regular",
            "discounted_price": 0.22,
            "standard_price": 0.36,
            "discount_threshold_kwh": 2000.0,
            "monthly_base_fee": 14.00,
            "sommer_snap_discount": 0.02,
        },
        {
            "start_date": "2027-01-01",
            "end_date": "2027-02-05",
            "label": "Plan A 2027",
            "discounted_price": 0.23,
            "standard_price": 0.37,
            "discount_threshold_kwh": 2000.0,
            "monthly_base_fee": 11.20,
            "sommer_snap_discount": 0.0,
        },
        {
            "start_date": "2027-02-06",
            "end_date": None,
            "label": "Plan B Flat",
            "discounted_price": 0.25,
            "standard_price": 0.25,
            "discount_threshold_kwh": 0.0,
            "monthly_base_fee": 14.00,
            "sommer_snap_discount": 0.0,
        },
    ]
    tariff = TariffConfig.from_options(
        {
            CONF_COST_TRACKING_ENABLED: True,
            CONF_COST_START_DATE: "2026-02-06",
            CONF_COST_SOLAR_START_DATE: "2024-05-01",
            CONF_COST_SOLAR_PRICE: 0.15,
            CONF_COST_SOLAR_MONTHLY_BASE_FEE: 5.00,
            CONF_COST_TARIFF_PERIODS: json.dumps(periods),
        }
    )

    # Pre-grid 2026 consumption must NOT count toward 2026 grid discount quota or grid cost.
    # 2024/2025 solar consumption should backfill solar_hourly_points while grid_hourly_points starts 2026-02-06.
    usage = {
        datetime(2024, 6, 15, 10, 0, tzinfo=timezone.utc): Decimal("4.0"),
        datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc): Decimal("100.0"),  # pre-start_date
        datetime(2026, 2, 10, 10, 0, tzinfo=timezone.utc): Decimal("10.0"),   # Period 1 (0.21)
        # Summer CEST (UTC+2): 07:00 UTC=09:00 (no SNAP), 08:00 UTC=10:00 (SNAP), 14:00 UTC=16:00 (no SNAP)
        datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc): Decimal("5.0"),     # 09:00 CEST -> 0.22
        datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc): Decimal("10.0"),    # 10:00 CEST -> 0.20 (SNAP -0.02)
        datetime(2026, 7, 15, 14, 0, tzinfo=timezone.utc): Decimal("5.0"),    # 16:00 CEST -> 0.22
        datetime(2027, 1, 10, 10, 0, tzinfo=timezone.utc): Decimal("10.0"),   # 2027 Period 3 -> 0.23
        datetime(2027, 2, 10, 10, 0, tzinfo=timezone.utc): Decimal("10.0"),   # 2027 Period 4 -> 0.25 (flat)
    }
    solar = {
        datetime(2024, 6, 15, 10, 0, tzinfo=timezone.utc): Decimal("2.0"),
        datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc): Decimal("3.0"),
        datetime(2026, 7, 15, 8, 0, tzinfo=timezone.utc): Decimal("4.0"),
    }

    now_snap = datetime(2026, 7, 15, 12, 30, tzinfo=vienna)
    grid_pts, solar_pts, summary_2026 = calculate_hourly_costs_breakdown_and_summary(
        usage,
        tariff,
        vienna,
        now_snap,
        "wnsm:at001_cost",
        target_daily_date="2026-07-15",
        hourly_solar_usage_utc=solar,
        solar_cost_statistic_id="wnsm:at001_solar_cost",
    )

    # Grid points start 2026-02-10 (excludes 2024 and 2026-01-15): 6 points total
    assert len(grid_pts) == 6
    assert grid_pts[0][1] == Decimal("2.10")   # 10 * 0.21
    assert grid_pts[1][1] == Decimal("1.10")   # 5 * 0.22 (09:00 CEST)
    # 10:00 CEST had 10 total - 4 solar = 6 grid kWh at (0.22 - 0.02) = 1.20
    assert grid_pts[2][1] == Decimal("1.20")
    assert grid_pts[3][1] == Decimal("1.10")   # 5 * 0.22 (16:00 CEST)
    assert grid_pts[4][1] == Decimal("2.30")   # 2027-01-10 -> 0.23
    assert grid_pts[5][1] == Decimal("2.50")   # 2027-02-10 -> 0.25

    # Solar points start back in 2024-06-15 and cover all 8 timestamps >= 2024-05-01!
    assert len(solar_pts) == 8
    assert solar_pts[0][0] == datetime(2024, 6, 15, 10, 0, tzinfo=timezone.utc)
    assert solar_pts[0][1] == Decimal("0.30")  # 2 * 0.15
    assert solar_pts[-1][2] == Decimal("1.35")  # (2 + 3 + 4) * 0.15

    # Quota only counts from 2026-02-06: 10 + 5 + 6 + 5 = 26 kWh (NOT 126 kWh!)
    assert summary_2026.ytd_grid_net_kwh == 26.0
    assert summary_2026.remaining_discount_kwh == 1974.0
    assert summary_2026.sommer_snap_active is True
    assert summary_2026.current_price_eur_per_kwh == 0.20
    assert summary_2026.current_tariff_label == "Plan A Regular"
    assert summary_2026.next_tariff_change_date == "2027-01-01"
    assert summary_2026.next_tariff_label == "Plan A 2027"
    assert summary_2026.next_tariff_price_eur_per_kwh == 0.23
    # Solar YTD includes Jan 15 (3 kWh) + Jul 15 (4 kWh) = 7 kWh -> 1.05 EUR
    assert summary_2026.ytd_solar_kwh == 7.0
    assert summary_2026.solar_energy_cost_ytd_eur == 1.05
    assert summary_2026.grid_energy_cost_ytd_eur == 5.50
    # Grid base fee: Feb 6..28 (23/28 * 14 = 11.50) + Mar..Jun (4*14) + Jul 1..15 (15/31*14)
    expected_grid_base = round(14.0 * 23 / 28 + 14.0 * 4 + 14.0 * 15 / 31, 2)
    assert summary_2026.grid_base_fee_ytd_eur == expected_grid_base
    # Solar base fee active Jan..Jun (6*5=30) + Jul 1..15 (15/31*5)
    expected_solar_base = round(5.0 * 6 + 5.0 * 15 / 31, 2)
    assert summary_2026.solar_base_fee_ytd_eur == expected_solar_base

    # Check 2027 flat no-cap period after Feb 6, 2027
    now_2027_p4 = datetime(2027, 2, 10, 12, 0, tzinfo=vienna)
    _, _, summary_2027 = calculate_hourly_costs_breakdown_and_summary(
        usage,
        tariff,
        vienna,
        now_2027_p4,
        "wnsm:at001_cost",
        hourly_solar_usage_utc=solar,
    )
    assert summary_2027.current_tariff_label == "Plan B Flat"
    assert summary_2027.current_price_eur_per_kwh == 0.25
    assert summary_2027.remaining_discount_kwh is None
    assert summary_2027.discount_used_percent is None
    # Feb 2027 base fee: 5 days at 11.20 (2.00) + 5 days at 14.00 (2.50) + Jan (11.20) = 15.70
    assert summary_2027.grid_base_fee_ytd_eur == round(11.20 + 11.20 * 5 / 28 + 14.00 * 5 / 28, 2)


@pytest.mark.asyncio
async def test_shifting_start_date_forward_zeroes_existing_pre_start_statistics():
    vienna = ZoneInfo("Europe/Vienna")
    hass = MagicMock()
    recorder = MagicMock()

    async def _exec(fn, *args):
        return fn(*args)

    recorder.async_add_executor_job = AsyncMock(side_effect=_exec)
    mock_store = MagicMock()
    mock_store.async_load = AsyncMock(return_value={})
    mock_store.async_save = AsyncMock()

    energy_stat_id = "wnsm:at001"
    cost_stat_id = "wnsm:at001_cost"
    t_jan = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    t_feb = datetime(2026, 2, 10, 10, 0, tzinfo=timezone.utc)
    tariff = _sample_tariff(start_date="2026-02-06")
    now_local = datetime(2026, 12, 2, 10, 0, tzinfo=vienna)

    with (
        patch("wnsm.costs.get_instance", return_value=recorder),
        patch("wnsm.costs.dt_util.get_default_time_zone", return_value=vienna),
        patch("wnsm.costs.dt_util.now", return_value=now_local),
        patch(
            "wnsm.costs.statistics_during_period",
            return_value={
                energy_stat_id: [
                    {"start": t_jan.timestamp(), "state": 5.0, "sum": 5.0},
                    {"start": t_feb.timestamp(), "state": 3.0, "sum": 8.0},
                ],
                cost_stat_id: [
                    {"start": t_jan.timestamp(), "state": 1.0, "sum": 1.0},
                    {"start": t_feb.timestamp(), "state": 0.6, "sum": 1.6},
                ],
            },
        ),
        patch(
            "wnsm.costs.get_last_statistics",
            return_value={cost_stat_id: [{"start": t_feb.timestamp(), "sum": 1.6, "state": 0.6}]},
        ),
        patch("wnsm.costs.async_add_external_statistics") as add_ext,
    ):
        summary = await async_sync_cost_statistics(
            hass,
            "AT001",
            tariff,
            cost_store=mock_store,
        )

    assert summary is not None
    assert summary.ytd_consumption_kwh == 3.0
    add_ext.assert_called_once()
    rows = add_ext.call_args.args[2]
    assert len(rows) == 2
    assert rows[0]["start"] == t_jan
    assert rows[0]["state"] == 0.0
    assert rows[0]["sum"] == 0.0
    assert rows[1]["start"] == t_feb
    assert rows[1]["state"] == 0.6
    assert rows[1]["sum"] == 0.6


@pytest.mark.asyncio
async def test_options_flow_validates_solar_start_date_and_tariff_periods():
    entry = MagicMock()
    entry.options = {}
    flow = WNSMOptionsFlow()
    flow.hass = MagicMock()
    flow.handler = "entry-1"
    with patch.object(
        type(flow), "config_entry", new_callable=lambda: property(lambda self: entry)
    ):
        bad_json = await flow.async_step_init(
            {
                CONF_SMART_POLLING: True,
                CONF_SCAN_INTERVAL_HOURS: 6,
                CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
                CONF_COST_TRACKING_ENABLED: True,
                CONF_COST_START_DATE: "2026-02-06",
                CONF_COST_SOLAR_START_DATE: "not-a-date",
                CONF_COST_TARIFF_PERIODS: "{bad json",
            }
        )
        assert bad_json["type"] == "form"
        assert bad_json["errors"][CONF_COST_SOLAR_START_DATE] == "invalid_date"
        assert bad_json["errors"][CONF_COST_TARIFF_PERIODS] == "invalid_tariff_periods"

        good = await flow.async_step_init(
            {
                CONF_SMART_POLLING: True,
                CONF_SCAN_INTERVAL_HOURS: 6,
                CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
                CONF_COST_TRACKING_ENABLED: True,
                CONF_COST_START_DATE: "2026-02-06",
                CONF_COST_SOLAR_START_DATE: "2024-05-01",
                CONF_COST_SOMMER_SNAP_DISCOUNT: 0.02,
                CONF_COST_TARIFF_PERIODS: json.dumps(
                    [{"start_date": "2026-02-06", "discounted_price": 0.20, "standard_price": 0.35}]
                ),
            }
        )
        assert good["type"] == "create_entry"
        assert good["data"][CONF_COST_SOLAR_START_DATE] == "2024-05-01"
        assert good["data"][CONF_COST_SOMMER_SNAP_DISCOUNT] == 0.02
