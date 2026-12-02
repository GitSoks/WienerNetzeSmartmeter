"""Regression and feature tests for fork bug fixes and all 8 improvements."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorExtraStoredData
from homeassistant.const import UnitOfPower
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
import pytest
import requests
import voluptuous as vol

import wnsm
import wnsm.binary_sensor as wnsm_binary_sensor_platform
import wnsm.button as wnsm_button_platform
from wnsm.config_flow import (
    WienerNetzeSmartMeterCustomConfigFlow,
    WNSMOptionsFlow,
)
from wnsm.const import (
    CONF_EXPOSE_QUARTER_HOUR_VALUES,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SMART_POLLING,
    CONF_ZAEHLPUNKTE,
    DEFAULT_STALE_THRESHOLD_HOURS,
    DOMAIN,
    PLATFORMS,
)
from wnsm.coordinator import (
    WNSMDataUpdateCoordinator,
    compute_smart_update_interval,
    extract_recent_consumption_attrs,
)
from wnsm.diagnostics import async_get_config_entry_diagnostics
from wnsm.importer import Importer, _bucket_by_hour
import wnsm.sensor as wnsm_sensor_platform
from wnsm.wnsm_sensor import (
    WNSMBaseLoadSensor,
    WNSMDailyConsumptionSensor,
    WNSMLastReadingSensor,
    WNSMPeakLoadSensor,
    WNSMSensor,
)
from wnsm.AsyncSmartmeter import AsyncSmartmeter
from wnsm.api import Smartmeter
from wnsm.api.constants import AnlagenType, AUTH_URL, ValueType
from wnsm.api.errors import (
    SmartmeterConnectionError,
    SmartmeterLoginError,
    SmartmeterQueryError,
)
from it import (
    ACCESS_TOKEN,
    API_URL_ALT,
    API_URL_B2C,
    B2C_API_KEY,
    disabled,
    enabled,
    expect_login,
    smartmeter,
    zaehlpunkt,
)


def _mock_hass() -> MagicMock:
    hass = MagicMock()

    async def run_job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=run_job)
    return hass


def test_domain_constants_consistent():
    assert wnsm.DOMAIN == DOMAIN == "wnsm"
    assert wnsm_sensor_platform.DOMAIN == DOMAIN == "wnsm"
    assert PLATFORMS == ["sensor", "button", "binary_sensor"]


@pytest.mark.asyncio
async def test_async_setup_and_unload_entry_lifecycle():
    hass = MagicMock()
    hass.data = {}
    hass.config_entries = MagicMock()
    hass.config_entries.async_forward_entry_setups = AsyncMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"username": "u", "password": "p", CONF_ZAEHLPUNKTE: []}
    entry.options = {}
    entry.async_on_unload = MagicMock()
    entry.add_update_listener = MagicMock(return_value="unsub")

    with patch("wnsm.WNSMDataUpdateCoordinator") as coord_cls:
        coord = coord_cls.return_value
        coord.async_config_entry_first_refresh = AsyncMock()

        ok = await wnsm.async_setup_entry(hass, entry)

        assert ok is True
        coord.async_config_entry_first_refresh.assert_awaited_once()
        assert entry.runtime_data is coord
        assert hass.data[DOMAIN]["entry-1"] is coord
        entry.async_on_unload.assert_called_once_with("unsub")
        hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(
            entry, ["sensor", "button", "binary_sensor"]
        )

    result = await wnsm.async_unload_entry(hass, entry)
    assert result is True
    assert "entry-1" not in hass.data[DOMAIN]
    hass.config_entries.async_unload_platforms.assert_awaited_once_with(
        entry, ["sensor", "button", "binary_sensor"]
    )


def test_enum_from_str_guards_none_and_supports_feed_in():
    with pytest.raises(NotImplementedError):
        ValueType.from_str(None)
    with pytest.raises(NotImplementedError):
        AnlagenType.from_str(None)
    assert ValueType.from_str("quarter_hour") == ValueType.QUARTER_HOUR
    assert AnlagenType.from_str("BEZUG") == AnlagenType.FEEDING
    assert AnlagenType.from_str("EINSPEISER") == AnlagenType.FEEDING
    assert AnlagenType.from_str("EINSPEISUNG") == AnlagenType.FEEDING
    assert AnlagenType.from_str("TAGSTROM") == AnlagenType.CONSUMING


@pytest.mark.usefixtures("requests_mock")
def test_call_api_handles_non_json_error_response(requests_mock):
    from urllib import parse

    expect_login(requests_mock)
    requests_mock.get(
        parse.urljoin(API_URL_B2C, "zaehlpunkte"),
        status_code=502,
        text="<html><body>502 Bad Gateway</body></html>",
    )

    sm = smartmeter().login()
    with pytest.raises(SmartmeterQueryError) as exc_info:
        sm.zaehlpunkte()

    assert exc_info.value.code == 502
    assert "Invalid JSON response" in str(exc_info.value)


@pytest.mark.usefixtures("requests_mock")
def test_call_api_wraps_request_exception(requests_mock):
    from urllib import parse

    expect_login(requests_mock)
    requests_mock.get(
        parse.urljoin(API_URL_B2C, "zaehlpunkte"),
        exc=requests.exceptions.ReadTimeout("timed out"),
    )

    sm = smartmeter().login()
    with pytest.raises(SmartmeterConnectionError):
        sm.zaehlpunkte()


@pytest.mark.usefixtures("requests_mock")
def test_token_refresh_reuses_refresh_token_and_falls_back_on_error(requests_mock):
    expect_login(requests_mock)
    sm = smartmeter().login()
    assert sm._refresh_token is not None

    # Expire access token while refresh token remains valid
    sm._access_token_expiration = datetime.now() - timedelta(seconds=10)
    sm._refresh_token_expiration = datetime.now() + timedelta(minutes=30)

    refresh_mock = requests_mock.post(
        AUTH_URL + "token",
        additional_matcher=lambda req: "grant_type=refresh_token" in (req.text or ""),
        json={
            "token_type": "Bearer",
            "access_token": "refreshed-access-token",
            "refresh_token": "refreshed-refresh-token",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        },
    )
    sm.login()
    assert refresh_mock.call_count == 1
    assert sm._access_token == "refreshed-access-token"
    assert sm._refresh_token == "refreshed-refresh-token"

    # When refresh fails (e.g. session revoked), login resets and runs full auth flow
    from importlib.resources import files
    import re

    sm._access_token_expiration = datetime.now() - timedelta(seconds=10)
    sm._refresh_token_expiration = datetime.now() + timedelta(minutes=30)
    requests_mock.get(
        re.compile(r"^" + re.escape(AUTH_URL + "auth")),
        text=files("test_resources").joinpath("auth.html").read_text(),
    )
    requests_mock.post(
        AUTH_URL + "token",
        additional_matcher=lambda req: "grant_type=refresh_token" in (req.text or ""),
        status_code=400,
        text="invalid_grant",
    )
    requests_mock.post(
        AUTH_URL + "token",
        additional_matcher=lambda req: "grant_type=authorization_code" in (req.text or ""),
        json={
            "token_type": "Bearer",
            "access_token": ACCESS_TOKEN,
            "refresh_token": "new-rt",
            "expires_in": 300,
            "refresh_expires_in": 1800,
        },
    )
    sm.login()
    assert sm.is_logged_in() is True
    assert sm._refresh_token == "new-rt"


@pytest.mark.usefixtures("requests_mock")
def test_contracts_cache_avoids_duplicate_zaehlpunkte_requests(requests_mock):
    from urllib import parse

    z = enabled(deepcopy(zaehlpunkt()))
    zpn = z["zaehlpunktnummer"]
    expect_login(requests_mock)
    zp_mock = requests_mock.get(
        parse.urljoin(API_URL_B2C, "zaehlpunkte"),
        json=[{"geschaeftspartner": "1234567890", "zaehlpunkte": [z]}],
    )

    sm = smartmeter().login()
    contracts = sm.zaehlpunkte()
    assert len(contracts) == 1
    cid, resolved_zp, _ = sm.get_zaehlpunkt(zpn)
    cid2, resolved_zp2, _ = sm.get_zaehlpunkt(zpn)
    assert cid == cid2 == "1234567890"
    assert resolved_zp == resolved_zp2 == zpn
    assert zp_mock.call_count == 1


@pytest.mark.usefixtures("requests_mock")
def test_bewegungsdaten_converts_aware_non_utc_datetimes(requests_mock):
    from urllib import parse

    z = enabled(deepcopy(zaehlpunkt()))
    zpn = z["zaehlpunktnummer"]
    expect_login(requests_mock)
    requests_mock.get(
        parse.urljoin(API_URL_B2C, "zaehlpunkte"),
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}", "X-Gateway-APIKey": B2C_API_KEY},
        json=[{"geschaeftspartner": "1234567890", "zaehlpunkte": [z]}],
    )

    vienna = ZoneInfo("Europe/Vienna")
    aware_from = datetime(2024, 1, 2, 0, 0, tzinfo=vienna)  # 2024-01-01T23:00Z
    aware_to = datetime(2024, 1, 3, 0, 0, tzinfo=vienna)  # 2024-01-02T23:00Z
    utc_from = aware_from.astimezone(timezone.utc)
    utc_to = aware_to.astimezone(timezone.utc)

    requests_mock.get(
        f"{API_URL_ALT}user/messwerte/bewegungsdaten"
        f"?geschaeftspartner=1234567890&zaehlpunktnummer={zpn}&rolle=V002"
        f"&zeitpunktVon={utc_from.strftime('%Y-%m-%dT%H:%M:00.000Z')}"
        f"&zeitpunktBis={utc_to.strftime('%Y-%m-%dT23:59:59.999Z')}"
        f"&aggregat=NONE&wandler=false",
        json={
            "descriptor": {
                "geschaeftspartnernummer": "1234567890",
                "zaehlpunktnummer": zpn,
                "rolle": "V002",
                "aggregat": "NONE",
                "granularitaet": "QH",
                "einheit": "KWH",
            },
            "values": [],
        },
    )

    result = smartmeter().login().bewegungsdaten(zpn, aware_from, aware_to)
    assert result["descriptor"]["zaehlpunktnummer"] == zpn


@pytest.mark.usefixtures("requests_mock")
def test_get_zaehlpunkt_missing_raises_query_error(requests_mock):
    from urllib import parse

    expect_login(requests_mock)
    requests_mock.get(parse.urljoin(API_URL_B2C, "zaehlpunkte"), json=[])

    sm = smartmeter().login()
    with pytest.raises(SmartmeterQueryError):
        sm.get_zaehlpunkt("AT0010000000000000001000099999999")


@pytest.mark.asyncio
async def test_async_smartmeter_get_zaehlpunkt_prefers_active_contract():
    hass = _mock_hass()
    expired = disabled(deepcopy(zaehlpunkt()))
    active = enabled(deepcopy(zaehlpunkt()))
    zpn = active["zaehlpunktnummer"]

    sm = MagicMock()
    sm.zaehlpunkte.return_value = [
        {"geschaeftspartner": "OLD_PARTNER", "zaehlpunkte": [expired]},
        {"geschaeftspartner": "ACTIVE_PARTNER", "zaehlpunkte": [active]},
    ]

    asm = AsyncSmartmeter(hass, sm)
    result = await asm.get_zaehlpunkt(zpn)

    assert result["customerId"] == "ACTIVE_PARTNER"
    assert result["active"] is True


def test_async_smartmeter_is_active_requires_both_flags():
    assert AsyncSmartmeter.is_active({"active": True, "smartMeterReady": True}) is True
    assert AsyncSmartmeter.is_active({"active": False, "smartMeterReady": True}) is False
    assert AsyncSmartmeter.is_active({"active": True, "smartMeterReady": False}) is False
    assert AsyncSmartmeter.is_active({"zaehlpunktnummer": "AT001"}) is True
    assert AsyncSmartmeter.is_active({}) is False
    assert AsyncSmartmeter.is_active(None) is False


@pytest.mark.asyncio
async def test_async_smartmeter_returns_latest_meter_reading_and_metadata():
    hass = _mock_hass()
    sm = MagicMock()
    sm.historical_data.return_value = {
        "obisCode": "1-1:2.8.0",
        "einheit": "WH",
        "messwerte": [
            {
                "messwert": 16310437,
                "zeitVon": "2026-11-28T23:00:00Z",
                "zeitBis": "2026-11-29T23:00:00Z",
                "validiert": True,
            },
            {
                "messwert": 16314770,
                "zeitVon": "2026-11-29T23:00:00Z",
                "zeitBis": "2026-11-30T23:00:00Z",
                "validiert": False,
            },
            {
                "messwert": None,
                "zeitVon": "2026-11-30T23:00:00Z",
                "zeitBis": "2026-12-01T23:00:00Z",
            },
        ],
    }

    asm = AsyncSmartmeter(hass, sm)
    details = await asm.get_latest_meter_reading_details(
        "AT001000000000000000100001111111111",
        datetime(2026, 11, 28),
        datetime(2026, 12, 2),
    )
    assert details["value"] == 16314.77
    assert details["reading_at"] == "2026-11-30T23:00:00Z"
    assert details["obis_code"] == "1-1:2.8.0"
    assert details["estimated"] is True


@pytest.mark.asyncio
async def test_async_smartmeter_respects_kwh_unit_for_meter_reading():
    hass = _mock_hass()
    sm = MagicMock()
    sm.historical_data.return_value = {
        "obisCode": "1-1:1.8.0",
        "einheit": "KWH",
        "messwerte": [
            {
                "messwert": 16314.77,
                "zeitVon": "2026-11-29T23:00:00Z",
                "zeitBis": "2026-11-30T23:00:00Z",
            }
        ],
    }

    asm = AsyncSmartmeter(hass, sm)
    value = await asm.get_meter_reading_from_historic_data(
        "AT001", datetime(2026, 11, 29), datetime(2026, 12, 1)
    )
    assert value == 16314.77


def test_bucket_by_hour_avoids_float_noise_and_normalizes_seconds():
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    values = [
        {"zeitpunktVon": "2024-01-01T10:15:30.500Z", "wert": 141, "geschaetzt": False},
        {"zeitpunktVon": "2024-01-01T10:30:00Z", "wert": 59, "geschaetzt": False},
    ]

    dates = _bucket_by_hour(values, 1e-3, start)

    assert dates == {datetime(2024, 1, 1, 10, 0, tzinfo=timezone.utc): Decimal("0.200")}


@pytest.mark.asyncio
async def test_import_statistics_imports_zero_consumption_hours_and_quiet_incremental_none(caplog):
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 2, tzinfo=timezone.utc)
    importer = Importer(
        hass=None,
        async_smartmeter=AsyncMock(),
        zaehlpunkt="AT0010000000000000001000011111111",
        unit_of_measurement="kWh",
        granularity=ValueType.QUARTER_HOUR,
    )
    importer.async_smartmeter.get_bewegungsdaten.return_value = {
        "unitOfMeasurement": "KWH",
        "values": [{"zeitpunktVon": "2024-01-01T00:00:00Z", "wert": 0.0, "geschaetzt": False}],
    }

    with patch("wnsm.importer.async_add_external_statistics") as write:
        total = await importer._import_statistics(start=start, end=end, total_usage=Decimal("5.0"))

    assert total == Decimal("5.0")
    assert isinstance(importer.last_bewegungsdaten, dict)
    write.assert_called_once()

    # Incremental None unitOfMeasurement must log debug, never WARNING
    importer.async_smartmeter.get_bewegungsdaten.return_value = {
        "unitOfMeasurement": None,
        "values": [],
    }
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="wnsm.importer"):
        res = await importer._import_statistics(start=start, end=end, total_usage=Decimal("5.0"))
    assert res is None
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert any(rec.levelno == logging.DEBUG for rec in caplog.records)


def test_extract_recent_consumption_dst_complete_day_verification():
    vienna = ZoneInfo("Europe/Vienna")

    def build_slots(start_local: datetime, count: int, kwh_each: float = 0.1) -> list[dict]:
        start_utc = start_local.astimezone(timezone.utc)
        return [
            {
                "zeitpunktVon": (start_utc + timedelta(minutes=15 * i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "wert": kwh_each,
            }
            for i in range(count)
        ]

    # Spring-forward DST in Vienna (2026-03-29 has 92 QH slots) + partial next day (10 slots)
    values = build_slots(datetime(2026, 3, 29, 0, 0, tzinfo=vienna), 92, 0.1)
    values += build_slots(datetime(2026, 3, 30, 0, 0, tzinfo=vienna), 10, 0.2)
    payload = {"granularity": "QH", "unitOfMeasurement": "KWH", "values": values}

    with patch("wnsm.coordinator.dt_util.get_default_time_zone", return_value=vienna):
        attrs = extract_recent_consumption_attrs(payload, expose_quarter_hour_values=True)

    assert attrs["daily_consumption_date"] == "2026-03-29"
    assert attrs["daily_consumption_complete"] is True
    assert attrs["quarter_hour_count"] == 92
    assert attrs["daily_consumption"] == 9.2
    assert len(attrs["quarter_hour_values"]) == 92

    # Fall-back DST in Vienna (2026-10-25 requires 100 slots): 96 slots -> incomplete; 100 -> complete
    incomplete_fallback = {
        "granularity": "QH",
        "unitOfMeasurement": "KWH",
        "values": build_slots(datetime(2026, 10, 25, 0, 0, tzinfo=vienna), 96, 0.1),
    }
    complete_fallback = {
        "granularity": "QH",
        "unitOfMeasurement": "KWH",
        "values": build_slots(datetime(2026, 10, 25, 0, 0, tzinfo=vienna), 100, 0.1),
    }
    with patch("wnsm.coordinator.dt_util.get_default_time_zone", return_value=vienna):
        res_inc = extract_recent_consumption_attrs(incomplete_fallback, expose_quarter_hour_values=False)
        res_cmp = extract_recent_consumption_attrs(complete_fallback, expose_quarter_hour_values=False)

    assert res_inc["daily_consumption_complete"] is False
    assert "quarter_hour_values" not in res_inc
    assert res_cmp["daily_consumption_complete"] is True
    assert res_cmp["quarter_hour_count"] == 100
    assert res_cmp["daily_consumption"] == 10.0


def test_wnsm_sensor_initial_state_and_granularity_none():
    sensor = WNSMSensor("user", "pass", "AT001000000000000000100001111111111")
    assert sensor.native_value is None
    assert sensor.get_state is None
    assert WNSMSensor._unrecorded_attributes == frozenset({"quarter_hour_values"})

    sensor._attr_extra_state_attributes = {"granularity": None}
    assert sensor.granularity() == ValueType.QUARTER_HOUR

    sensor._attr_extra_state_attributes = {"granularity": ""}
    assert sensor.granularity() == ValueType.QUARTER_HOUR


@pytest.mark.asyncio
async def test_wnsm_sensor_async_update_keeps_latest_reading_and_exposes_qh_values():
    sensor = WNSMSensor("user", "pass", "AT001000000000000000100001111111111")
    sensor.hass = MagicMock()

    mock_asm = MagicMock()
    mock_asm.login = AsyncMock()
    mock_asm.get_zaehlpunkt = AsyncMock(
        return_value={"active": True, "smartMeterReady": True, "granularity": "QUARTER_HOUR"}
    )
    mock_asm.is_active.return_value = True
    mock_asm.get_latest_meter_reading_details = AsyncMock(
        return_value={
            "value": 16314.77,
            "reading_at": "2026-11-30T23:00:00Z",
            "obis_code": "1-1:1.8.0",
            "estimated": False,
        }
    )
    mock_asm.get_bewegungsdaten = AsyncMock(
        return_value={
            "granularity": "QH",
            "unitOfMeasurement": "KWH",
            "values": [
                {"zeitpunktVon": "2026-11-30T00:00:00Z", "wert": 0.125, "geschaetzt": False},
                {"zeitpunktVon": "2026-11-30T00:15:00Z", "wert": 0.250, "geschaetzt": False},
            ],
        }
    )

    with (
        patch("wnsm.wnsm_sensor.Smartmeter"),
        patch("wnsm.wnsm_sensor.AsyncSmartmeter", return_value=mock_asm),
        patch("wnsm.wnsm_sensor.Importer") as mock_importer_cls,
    ):
        mock_importer = mock_importer_cls.return_value
        mock_importer.last_bewegungsdaten = None
        mock_importer.async_import = AsyncMock()

        await sensor.async_update()

        assert sensor.available is True
        assert sensor.native_value == 16314.77
        assert sensor.icon == "mdi:flash"
        assert sensor.extra_state_attributes["last_reading_at"] == "2026-11-30T23:00:00Z"
        assert sensor.extra_state_attributes["reading_estimated"] is False
        assert sensor.extra_state_attributes["obis_code"] == "1-1:1.8.0"
        assert sensor.extra_state_attributes["daily_consumption"] == 0.375
        assert len(sensor.extra_state_attributes["quarter_hour_values"]) == 2
        assert "last_updated" in sensor.extra_state_attributes
        mock_importer.async_import.assert_awaited_once_with(
            zaehlpunkt_response={"active": True, "smartMeterReady": True, "granularity": "QUARTER_HOUR"}
        )

        # Transient empty reading on next poll must not overwrite native_value with None
        mock_asm.get_latest_meter_reading_details = AsyncMock(
            return_value={"value": None, "reading_at": None, "obis_code": None, "estimated": None}
        )
        mock_asm.get_bewegungsdaten = AsyncMock(side_effect=SmartmeterQueryError("temporary"))
        await sensor.async_update()

        assert sensor.available is True
        assert sensor.native_value == 16314.77
        assert sensor.extra_state_attributes["last_reading_at"] == "2026-11-30T23:00:00Z"
        assert sensor.extra_state_attributes["daily_consumption"] == 0.375


@pytest.mark.asyncio
async def test_coordinator_deduplicates_calls_shares_device_info_and_handles_entities():
    hass = MagicMock()
    hass.loop = None
    zp1 = "AT001000000000000000100001111111111"
    zp2 = "AT0010000000000000001000099999999"

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {
        "username": "user@example.com",
        "password": "secret",
        CONF_ZAEHLPUNKTE: [
            {"zaehlpunktnummer": zp1},
            {"zaehlpunktnummer": zp2},
        ],
    }
    entry.options = {CONF_SCAN_INTERVAL_HOURS: 12, CONF_EXPOSE_QUARTER_HOUR_VALUES: True}

    with patch("wnsm.coordinator.Smartmeter"):
        coord = WNSMDataUpdateCoordinator(hass, entry)

    assert coord.update_interval == timedelta(hours=12)
    coord.async_smartmeter = MagicMock()
    coord.async_smartmeter.login = AsyncMock()
    coord.async_smartmeter.get_contracts = AsyncMock(return_value=[{"contracts": "once"}])
    coord.async_smartmeter.select_zaehlpunkt = MagicMock(
        side_effect=[
            {"zaehlpunktnummer": zp1, "type": "TAGSTROM", "equipmentNumber": "EQ1", "granularity": "QUARTER_HOUR"},
            {"zaehlpunktnummer": zp2, "type": "EINSPEISER", "equipmentNumber": "EQ2", "granularity": "QUARTER_HOUR"},
        ]
    )
    coord.async_smartmeter.is_active.return_value = True
    coord.async_smartmeter.get_latest_meter_reading_details = AsyncMock(
        side_effect=[
            {"value": 100.5, "reading_at": "2026-12-01T23:00:00Z", "obis_code": "1-1:1.8.0", "estimated": False},
            {"value": 55.2, "reading_at": "2026-12-01T23:00:00Z", "obis_code": "1-1:2.8.0", "estimated": True},
        ]
    )
    coord.async_smartmeter.get_bewegungsdaten = AsyncMock()

    qh_payload = {
        "granularity": "QH",
        "unitOfMeasurement": "KWH",
        "values": [
            {"zeitpunktVon": "2026-12-01T00:00:00Z", "wert": 0.5, "geschaetzt": False},
        ],
    }

    with patch("wnsm.coordinator.Importer") as importer_cls:
        imp = importer_cls.return_value
        imp.async_import = AsyncMock()
        imp.last_bewegungsdaten = qh_payload
        imp.last_import_status = "imported"

        data = await coord._async_update_data()

    # Logged in once and contracts fetched once for both meters; QH payload reused without duplicate get_bewegungsdaten
    coord.async_smartmeter.login.assert_awaited_once()
    coord.async_smartmeter.get_contracts.assert_awaited_once()
    coord.async_smartmeter.get_bewegungsdaten.assert_not_awaited()

    coord.data = data
    coord.last_update_success = True

    main_1 = WNSMSensor(coordinator=coord, zaehlpunkt=zp1)
    daily_1 = WNSMDailyConsumptionSensor(coord, zp1)
    last_1 = WNSMLastReadingSensor(coord, zp1)
    btn_1 = wnsm_button_platform.WNSMRefreshButton(coord, zp1)

    main_2 = WNSMSensor(coordinator=coord, zaehlpunkt=zp2)
    daily_2 = WNSMDailyConsumptionSensor(coord, zp2)

    assert main_1.native_value == 100.5
    assert main_1.icon == "mdi:flash"
    assert main_2.icon == "mdi:solar-power"
    assert daily_1.native_value == 0.5
    assert daily_1.icon == "mdi:calendar-today"
    assert daily_2.icon == "mdi:solar-power"
    assert last_1.native_value == datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)
    assert last_1.extra_state_attributes == {"reading_estimated": False, "obis_code": "1-1:1.8.0"}

    # Shared DeviceInfo identifier across all 4 entities for zp1
    assert main_1.device_info["identifiers"] == {(DOMAIN, zp1)}
    assert daily_1.device_info["identifiers"] == {(DOMAIN, zp1)}
    assert last_1.device_info["identifiers"] == {(DOMAIN, zp1)}
    assert btn_1.device_info["identifiers"] == {(DOMAIN, zp1)}

    coord.async_request_refresh = AsyncMock()
    await btn_1.async_press()
    coord.async_request_refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_coordinator_auth_and_update_error_translations():
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"username": "u", "password": "p", CONF_ZAEHLPUNKTE: []}
    entry.options = {}

    with patch("wnsm.coordinator.Smartmeter"):
        coord = WNSMDataUpdateCoordinator(hass, entry)

    coord.async_smartmeter = MagicMock()
    coord.async_smartmeter.login = AsyncMock(side_effect=SmartmeterLoginError("bad creds"))
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()
    coord.smartmeter.reset.assert_called()

    coord.smartmeter.reset.reset_mock()
    coord.async_smartmeter.login = AsyncMock(
        side_effect=SmartmeterQueryError("Unauthorized", code=401)
    )
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()
    coord.smartmeter.reset.assert_called_once()


@pytest.mark.asyncio
async def test_config_flow_reauth_reconfigure_duplicate_and_options_flow():
    flow = WienerNetzeSmartMeterCustomConfigFlow()
    flow.context = {}
    flow.hass = _mock_hass()
    flow.hass.config_entries = MagicMock()
    flow.hass.config_entries.async_entries.return_value = []
    flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = None
    flow.hass.config_entries.flow.async_progress_by_handler.return_value = []

    # Connection error maps to connection_error
    with patch.object(flow, "validate_auth", side_effect=SmartmeterConnectionError("timeout")):
        res = await flow.async_step_user({"username": "u", "password": "p"})
    assert res["type"] == "form"
    assert res["errors"]["base"] == "connection_error"

    # Login error maps to auth
    with patch.object(flow, "validate_auth", side_effect=SmartmeterLoginError("bad")):
        res = await flow.async_step_user({"username": "u", "password": "p"})
    assert res["errors"]["base"] == "auth"

    # Duplicate account guard (normalizes whitespace & case)
    existing = MagicMock()
    existing.entry_id = "existing-1"
    existing.unique_id = "user@example.com"
    existing.data = {"username": "User@example.com"}
    flow.hass.config_entries.async_entries.return_value = [existing]
    dup_res = await flow.async_step_user({"username": "  USER@example.com ", "password": "p"})
    assert dup_res["type"] == "abort"
    assert dup_res["reason"] == "already_configured"

    # Reauth confirms & reloads existing entry
    flow.hass.config_entries.async_entries.return_value = [existing]
    flow._get_reauth_entry = MagicMock(return_value=existing)
    flow.async_update_reload_and_abort = MagicMock(
        return_value={"type": "abort", "reason": "reauth_successful"}
    )
    with patch.object(
        flow,
        "validate_auth",
        return_value=[{"zaehlpunktnummer": "AT001", "isActive": True}],
    ):
        reauth_res = await flow.async_step_reauth_confirm(
            {"username": "new@example.com", "password": "new"}
        )
    assert reauth_res["reason"] == "reauth_successful"
    flow.async_update_reload_and_abort.assert_called_once()

    # Reconfigure updates credentials, refreshes Zaehlpunkte, and rejects collision with other entry
    other_entry = MagicMock()
    other_entry.entry_id = "existing-2"
    other_entry.unique_id = "taken@example.com"
    other_entry.data = {"username": "taken@example.com"}
    flow.hass.config_entries.async_entries.return_value = [existing, other_entry]
    flow._get_reconfigure_entry = MagicMock(return_value=existing)

    reconf_form = await flow.async_step_reconfigure()
    assert reconf_form["type"] == "form"
    assert reconf_form["step_id"] == "reconfigure"

    conflict_res = await flow.async_step_reconfigure(
        {"username": "TAKEN@example.com", "password": "pw"}
    )
    assert conflict_res["type"] == "abort"
    assert conflict_res["reason"] == "already_configured"

    flow.async_update_reload_and_abort = MagicMock(
        return_value={"type": "abort", "reason": "reconfigure_successful"}
    )
    with patch.object(
        flow,
        "validate_auth",
        return_value=[{"zaehlpunktnummer": "AT009", "isActive": True}],
    ):
        reconf_ok = await flow.async_step_reconfigure(
            {"username": "updated@example.com", "password": "pw2"}
        )
    assert reconf_ok["reason"] == "reconfigure_successful"
    _, kwargs = flow.async_update_reload_and_abort.call_args
    assert kwargs["unique_id"] == "updated@example.com"
    assert kwargs["data_updates"]["username"] == "updated@example.com"
    assert kwargs["data_updates"][CONF_ZAEHLPUNKTE][0]["zaehlpunktnummer"] == "AT009"

    # Options flow validation & persistence (including smart_polling)
    options_flow = WNSMOptionsFlow()
    options_entry = MagicMock()
    options_entry.options = {
        CONF_SMART_POLLING: True,
        CONF_SCAN_INTERVAL_HOURS: 6,
        CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
    }
    with patch.object(WNSMOptionsFlow, "config_entry", options_entry):
        form = await options_flow.async_step_init()
        assert form["step_id"] == "init"
        with pytest.raises(vol.Invalid):
            form["data_schema"](
                {
                    CONF_SMART_POLLING: True,
                    CONF_SCAN_INTERVAL_HOURS: 48,
                    CONF_EXPOSE_QUARTER_HOUR_VALUES: True,
                }
            )
        saved = await options_flow.async_step_init(
            {
                CONF_SMART_POLLING: False,
                CONF_SCAN_INTERVAL_HOURS: 12,
                CONF_EXPOSE_QUARTER_HOUR_VALUES: False,
            }
        )
    assert saved["type"] == "create_entry"
    assert saved["data"] == {
        CONF_SMART_POLLING: False,
        CONF_SCAN_INTERVAL_HOURS: 12,
        CONF_EXPOSE_QUARTER_HOUR_VALUES: False,
    }


def test_manifest_translations_and_removed_statistics_sensor():
    component_dir = Path(__file__).resolve().parents[2] / "custom_components" / "wnsm"
    assert not (component_dir / "statistics_sensor.py").exists()

    manifest = json.loads((component_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["iot_class"] == "cloud_polling"
    assert "GitSoks/WienerNetzeSmartmeter" in manifest["documentation"]
    assert "GitSoks/WienerNetzeSmartmeter" in manifest["issue_tracker"]
    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])

    strings = json.loads((component_dir / "strings.json").read_text(encoding="utf-8"))
    en = json.loads((component_dir / "translations" / "en.json").read_text(encoding="utf-8"))
    de = json.loads((component_dir / "translations" / "de.json").read_text(encoding="utf-8"))
    assert strings == en
    assert set(de["config"]["step"].keys()) == set(strings["config"]["step"].keys())
    assert set(de["config"]["abort"].keys()) == set(strings["config"]["abort"].keys())
    assert set(de["options"]["step"]["init"]["data"].keys()) == set(
        strings["options"]["step"]["init"]["data"].keys()
    )
    assert set(de["entity"].keys()) == set(strings["entity"].keys())
    for platform_key, entity_keys in strings["entity"].items():
        assert set(de["entity"][platform_key].keys()) == set(entity_keys.keys())


@pytest.mark.asyncio
async def test_platforms_async_setup_entry_register_expected_entities():
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    coord = MagicMock()
    coord.zaehlpunkte_config = [{"zaehlpunktnummer": "AT001"}, {"zaehlpunktnummer": "AT002"}]
    entry.runtime_data = coord

    added_sensors = []
    added_buttons = []
    added_binary = []
    await wnsm_sensor_platform.async_setup_entry(hass, entry, added_sensors.extend)
    await wnsm_button_platform.async_setup_entry(hass, entry, added_buttons.extend)
    await wnsm_binary_sensor_platform.async_setup_entry(hass, entry, added_binary.extend)

    assert len(added_sensors) == 10
    assert len(added_buttons) == 2
    assert len(added_binary) == 2
    assert {type(s) for s in added_sensors} == {
        WNSMSensor,
        WNSMDailyConsumptionSensor,
        WNSMBaseLoadSensor,
        WNSMPeakLoadSensor,
        WNSMLastReadingSensor,
    }
    assert {type(b) for b in added_binary} == {
        wnsm_binary_sensor_platform.WNSMDataStaleBinarySensor,
    }


@pytest.mark.asyncio
async def test_coordinator_consumption_cache_reuse_day_fallback_and_transient_fallback():
    from homeassistant.util import dt as dt_util

    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"username": "u", "password": "p", CONF_ZAEHLPUNKTE: []}
    entry.options = {CONF_EXPOSE_QUARTER_HOUR_VALUES: True}

    with patch("wnsm.coordinator.Smartmeter"):
        coord = WNSMDataUpdateCoordinator(hass, entry)

    yesterday = (dt_util.now().date() - timedelta(days=1)).isoformat()
    cached = {
        "daily_consumption": 7.5,
        "daily_consumption_date": yesterday,
        "daily_consumption_complete": True,
        "base_load_w": 120,
        "peak_load_w": 560,
        "peak_load_at": f"{yesterday}T07:00:00Z",
        "quarter_hour_count": 96,
        "quarter_hour_values": [{"start": f"{yesterday}T00:00:00Z", "value": 0.1}],
    }
    imp = MagicMock()
    imp.last_bewegungsdaten = None
    imp.last_import_status = "skipped_recent"
    coord.async_smartmeter = MagicMock()
    coord.async_smartmeter.get_bewegungsdaten = AsyncMock()

    # 1. Valid cached yesterday + skipped_recent -> zero API calls
    reused = await coord._resolve_consumption_attrs(
        "AT001", ValueType.QUARTER_HOUR, imp, cached
    )
    assert reused == cached
    coord.async_smartmeter.get_bewegungsdaten.assert_not_awaited()

    # 2. Stale date triggers fetch, falls back to DAY if QH unitOfMeasurement is None
    stale = {**cached, "daily_consumption_date": "2020-01-01"}
    coord.async_smartmeter.get_bewegungsdaten = AsyncMock(
        side_effect=[
            {"granularity": "QH", "unitOfMeasurement": None, "values": []},
            {
                "granularity": "DAY",
                "unitOfMeasurement": "WH",
                "values": [{"zeitpunktVon": "2026-12-01T00:00:00Z", "wert": 4200}],
            },
        ]
    )
    fetched = await coord._resolve_consumption_attrs(
        "AT001", ValueType.QUARTER_HOUR, imp, stale
    )
    assert fetched["daily_consumption"] == 4.2
    assert fetched["daily_consumption_complete"] is True
    assert "base_load_w" not in fetched
    assert coord.async_smartmeter.get_bewegungsdaten.await_count == 2

    # 3. Transient error on fetch falls back to previous attrs, honoring expose_quarter_hour_values=False
    coord.expose_quarter_hour_values = False
    coord.async_smartmeter.get_bewegungsdaten = AsyncMock(
        side_effect=SmartmeterQueryError("temporary")
    )
    fallback = await coord._resolve_consumption_attrs(
        "AT001", ValueType.QUARTER_HOUR, imp, stale
    )
    assert fallback["daily_consumption"] == 7.5
    assert fallback["base_load_w"] == 120
    assert "quarter_hour_values" not in fallback


def test_baseload_peak_load_extraction_and_power_sensors():
    vienna = ZoneInfo("Europe/Vienna")
    # 10 slots: 0.025 kWh (100W) x2, 0.030 (120W) x4, 0.050 (200W) x3, 0.144 (576W) x1
    raw_kwh = [0.025, 0.025, 0.030, 0.030, 0.030, 0.030, 0.050, 0.050, 0.050, 0.144]
    start_utc = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    values = [
        {
            "zeitpunktVon": (start_utc + timedelta(minutes=15 * idx)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "wert": val,
        }
        for idx, val in enumerate(raw_kwh)
    ]
    payload = {"granularity": "QH", "unitOfMeasurement": "KWH", "values": values}
    with patch("wnsm.coordinator.dt_util.get_default_time_zone", return_value=vienna):
        attrs = extract_recent_consumption_attrs(payload, expose_quarter_hour_values=False)

    assert attrs["base_load_w"] == 100
    assert attrs["peak_load_w"] == 576
    assert attrs["peak_load_at"] == "2026-11-30T02:15:00Z"

    coord = MagicMock()
    coord.data = {"AT001": {"meter_reading": 1234.56, "attributes": attrs}}
    coord.last_update_success = True

    main = WNSMSensor(coordinator=coord, zaehlpunkt="AT001")
    daily = WNSMDailyConsumptionSensor(coord, "AT001")
    base = WNSMBaseLoadSensor(coord, "AT001")
    peak = WNSMPeakLoadSensor(coord, "AT001")

    assert main.suggested_display_precision == 2
    assert daily.suggested_display_precision == 3
    assert base.device_class == SensorDeviceClass.POWER
    assert base.native_unit_of_measurement == UnitOfPower.WATT
    assert base.suggested_display_precision == 0
    assert base.native_value == 100
    assert peak.device_class == SensorDeviceClass.POWER
    assert peak.native_unit_of_measurement == UnitOfPower.WATT
    assert peak.suggested_display_precision == 0
    assert peak.native_value == 576
    assert peak.extra_state_attributes["peak_load_at"] == "2026-11-30T02:15:00Z"


def test_smart_polling_schedule_windows_and_coordinator_update():
    vienna = ZoneInfo("Europe/Vienna")

    # 1. Yesterday complete at 10:15 -> sleep until tomorrow 09:30 (23h15m)
    now_done = datetime(2026, 12, 2, 10, 15, tzinfo=vienna)
    assert compute_smart_update_interval(now_done, 6, yesterday_complete=True) == timedelta(
        hours=23, minutes=15
    )

    # 2. Missing yesterday during morning publish window (10:15) -> hourly catch-up
    assert compute_smart_update_interval(now_done, 6, yesterday_complete=False) == timedelta(
        hours=1
    )

    # 3. Missing yesterday at 04:00 -> wait until 08:30 same day (4h30m)
    now_night = datetime(2026, 12, 2, 4, 0, tzinfo=vienna)
    assert compute_smart_update_interval(now_night, 6, yesterday_complete=False) == timedelta(
        hours=4, minutes=30
    )

    # 4. Missing yesterday at 20:00 -> min(scan_interval=12h, 08:30 next day=12h30m) = 12h
    now_evening = datetime(2026, 12, 2, 20, 0, tzinfo=vienna)
    assert compute_smart_update_interval(now_evening, 12, yesterday_complete=False) == timedelta(
        hours=12
    )
    # With scan_interval=24h at 20:00, cap at 08:30 next day (12h30m)
    assert compute_smart_update_interval(now_evening, 24, yesterday_complete=False) == timedelta(
        hours=12, minutes=30
    )

    # 5. Coordinator smart_polling=False uses fixed scan_interval_hours
    hass = MagicMock()
    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.data = {"username": "u", "password": "p", CONF_ZAEHLPUNKTE: []}
    entry.options = {CONF_SMART_POLLING: False, CONF_SCAN_INTERVAL_HOURS: 8}
    with patch("wnsm.coordinator.Smartmeter"):
        coord = WNSMDataUpdateCoordinator(hass, entry)
    coord._update_polling_schedule({})
    assert coord.update_interval == timedelta(hours=8)


def test_data_stale_binary_sensor_detects_outages_and_ignores_inactive():
    coord = MagicMock()
    coord.last_update_success = True
    now_utc = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

    fresh_ts = (now_utc - timedelta(hours=36)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_ts = (now_utc - timedelta(hours=80)).strftime("%Y-%m-%dT%H:%M:%SZ")

    coord.data = {
        "AT_FRESH": {
            "attributes": {
                "active": True,
                "smartMeterReady": True,
                "last_reading_at": fresh_ts,
            }
        },
        "AT_STALE": {
            "attributes": {
                "active": True,
                "smartMeterReady": True,
                "last_reading_at": stale_ts,
            }
        },
        "AT_MISSING": {
            "attributes": {
                "active": True,
                "smartMeterReady": True,
            }
        },
        "AT_INACTIVE": {
            "attributes": {
                "active": False,
                "smartMeterReady": True,
            }
        },
    }

    with patch("wnsm.binary_sensor.dt_util.utcnow", return_value=now_utc):
        s_fresh = wnsm_binary_sensor_platform.WNSMDataStaleBinarySensor(coord, "AT_FRESH")
        s_stale = wnsm_binary_sensor_platform.WNSMDataStaleBinarySensor(coord, "AT_STALE")
        s_missing = wnsm_binary_sensor_platform.WNSMDataStaleBinarySensor(coord, "AT_MISSING")
        s_inactive = wnsm_binary_sensor_platform.WNSMDataStaleBinarySensor(coord, "AT_INACTIVE")

        assert s_fresh.device_class == BinarySensorDeviceClass.PROBLEM
        assert s_fresh.available is True
        assert s_fresh.is_on is False
        assert s_fresh.extra_state_attributes["hours_since_last_reading"] == 36.0
        assert (
            s_fresh.extra_state_attributes["stale_threshold_hours"]
            == DEFAULT_STALE_THRESHOLD_HOURS
        )

        assert s_stale.is_on is True
        assert s_stale.extra_state_attributes["hours_since_last_reading"] == 80.0
        assert s_missing.is_on is True
        assert s_inactive.is_on is False


@pytest.mark.asyncio
async def test_restore_sensor_provides_fallback_across_restarts_and_prefers_live():
    coord = MagicMock()
    coord.data = {"AT001": {"meter_reading": None, "attributes": {}}}
    coord.last_update_success = True
    coord.async_add_listener = MagicMock(return_value=lambda: None)

    main = WNSMSensor(coordinator=coord, zaehlpunkt="AT001")
    daily = WNSMDailyConsumptionSensor(coord, "AT001")
    base = WNSMBaseLoadSensor(coord, "AT001")
    peak = WNSMPeakLoadSensor(coord, "AT001")
    last_read = WNSMLastReadingSensor(coord, "AT001")

    persisted_attrs = {
        "daily_consumption_date": "2026-11-30",
        "daily_consumption_complete": True,
        "quarter_hour_count": 96,
        "peak_load_at": "2026-11-30T07:00:00Z",
        "obis_code": "1-1:1.8.0",
        "friendly_name": "Should Not Leak",
        "unit_of_measurement": "kWh",
    }
    mock_state = MagicMock()
    mock_state.attributes = persisted_attrs

    specs = [
        (main, SensorExtraStoredData(16314.77, "kWh"), 16314.77),
        (daily, SensorExtraStoredData(4.333, "kWh"), 4.333),
        (base, SensorExtraStoredData(120, "W"), 120),
        (peak, SensorExtraStoredData(576, "W"), 576),
        (
            last_read,
            SensorExtraStoredData("2026-11-30T23:00:00+00:00", None),
            datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc),
        ),
    ]

    for entity, stored_data, expected_value in specs:
        entity.hass = MagicMock()
        entity.async_get_last_sensor_data = AsyncMock(return_value=stored_data)
        entity.async_get_last_state = AsyncMock(return_value=mock_state)
        await entity.async_added_to_hass()
        assert entity.native_value == expected_value
        assert "friendly_name" not in entity.extra_state_attributes
        assert "unit_of_measurement" not in entity.extra_state_attributes

    assert daily.extra_state_attributes["daily_consumption_date"] == "2026-11-30"
    assert peak.extra_state_attributes["peak_load_at"] == "2026-11-30T07:00:00Z"
    assert last_read.extra_state_attributes["obis_code"] == "1-1:1.8.0"

    # Live data overrides restored state as soon as coordinator gets fresh payload
    coord.data = {
        "AT001": {
            "meter_reading": 16320.0,
            "attributes": {
                "daily_consumption": 5.1,
                "daily_consumption_date": "2026-12-01",
                "base_load_w": 135,
                "peak_load_w": 640,
                "peak_load_at": "2026-12-01T18:00:00Z",
                "last_reading_at": "2026-12-01T23:00:00Z",
            },
        }
    }
    assert main.native_value == 16320.0
    assert daily.native_value == 5.1
    assert base.native_value == 135
    assert peak.native_value == 640
    assert peak.extra_state_attributes["peak_load_at"] == "2026-12-01T18:00:00Z"
    assert last_read.native_value == datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_diagnostics_redacts_pii_and_summarizes_safe_metrics():
    coord = MagicMock()
    coord.last_update_success = True
    coord.smart_polling = True
    coord.scan_interval_hours = 6
    coord.expose_quarter_hour_values = True
    coord.update_interval = timedelta(hours=1)
    coord.zaehlpunkte_config = [{"zaehlpunktnummer": "AT001000000000000000100001111111111"}]
    coord.data = {
        "AT001000000000000000100001111111111": {
            "meter_reading": 16314.77,
            "attributes": {
                "customerId": "999888777",
                "zaehlpunktnummer": "AT001000000000000000100001111111111",
                "street": "Testgasse",
                "zip": "1010",
                "city": "Wien",
                "base_load_w": 120,
                "peak_load_w": 576,
                "quarter_hour_values": [{"start": "2026-11-30T00:00:00Z", "value": 0.05}],
            },
        }
    }

    entry = MagicMock()
    entry.entry_id = "entry-1"
    entry.version = 1
    entry.data = {
        "username": "secret@example.com",
        "password": "super-secret-password",
        CONF_ZAEHLPUNKTE: [{"zaehlpunktnummer": "AT001000000000000000100001111111111", "city": "Wien"}],
    }
    entry.options = {CONF_SMART_POLLING: True}
    entry.runtime_data = coord

    diag = await async_get_config_entry_diagnostics(MagicMock(), entry)
    serialized = json.dumps(diag)

    assert "secret@example.com" not in serialized
    assert "super-secret-password" not in serialized
    assert "AT001000000000000000100001111111111" not in serialized
    assert "999888777" not in serialized
    assert "Testgasse" not in serialized
    assert "1010" not in serialized
    assert "Wien" not in serialized
    assert "quarter_hour_values" not in diag["meters"]["meter_1"]["attributes"]

    assert diag["coordinator"]["smart_polling"] is True
    assert diag["coordinator"]["update_interval_seconds"] == 3600.0
    assert diag["meters"]["meter_1"]["suffix"] == "...1111"
    assert diag["meters"]["meter_1"]["meter_reading"] == 16314.77
    assert diag["meters"]["meter_1"]["attributes"]["base_load_w"] == 120


