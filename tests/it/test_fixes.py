"""Regression tests for fork bug fixes and 15-minute/daily enrichment."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import requests

import wnsm
import wnsm.sensor as wnsm_sensor_platform
from it import (
    ACCESS_TOKEN,
    API_URL_ALT,
    API_URL_B2C,
    B2C_API_KEY,
    disabled,
    enabled,
    expect_bewegungsdaten,
    expect_login,
    smartmeter,
    zaehlpunkt,
)
from wnsm.AsyncSmartmeter import AsyncSmartmeter
from wnsm.api.constants import AnlagenType, ValueType
from wnsm.api.errors import SmartmeterConnectionError, SmartmeterQueryError
from wnsm.const import DOMAIN
from wnsm.importer import Importer, _bucket_by_hour
from wnsm.wnsm_sensor import WNSMSensor


def test_domain_constants_consistent():
    assert wnsm.DOMAIN == DOMAIN == "wnsm"
    assert wnsm_sensor_platform.DOMAIN == DOMAIN == "wnsm"


@pytest.mark.asyncio
async def test_async_unload_entry_cleans_hass_data():
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry-1": {"username": "u"}}}
    hass.config_entries = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    entry = MagicMock()
    entry.entry_id = "entry-1"

    result = await wnsm.async_unload_entry(hass, entry)

    assert result is True
    assert "entry-1" not in hass.data[DOMAIN]
    hass.config_entries.async_unload_platforms.assert_awaited_once_with(entry, ["sensor"])


def test_enum_from_str_guards_none():
    with pytest.raises(NotImplementedError):
        ValueType.from_str(None)
    with pytest.raises(NotImplementedError):
        AnlagenType.from_str(None)
    assert ValueType.from_str("quarter_hour") == ValueType.QUARTER_HOUR
    assert AnlagenType.from_str("BEZUG") == AnlagenType.FEEDING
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
def test_bewegungsdaten_converts_aware_non_utc_datetimes(requests_mock):
    from urllib import parse

    z = enabled(deepcopy(zaehlpunkt()))
    zpn = z["zaehlpunkte"][0]["zaehlpunktnummer"] if "zaehlpunkte" in z else z["zaehlpunktnummer"]
    expect_login(requests_mock)
    requests_mock.get(
        parse.urljoin(API_URL_B2C, "zaehlpunkte"),
        headers={"Authorization": f"Bearer {ACCESS_TOKEN}", "X-Gateway-APIKey": B2C_API_KEY},
        json=[{"geschaeftspartner": "1234567890", "zaehlpunkte": [z]}],
    )

    vienna = ZoneInfo("Europe/Vienna")
    aware_from = datetime(2024, 1, 2, 0, 0, tzinfo=vienna)  # 2024-01-01T23:00Z
    aware_to = datetime(2024, 1, 3, 0, 0, tzinfo=vienna)    # 2024-01-02T23:00Z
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
    hass = MagicMock()

    async def run_job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=run_job)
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
async def test_async_smartmeter_returns_latest_meter_reading_not_oldest():
    hass = MagicMock()

    async def run_job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=run_job)
    sm = MagicMock()
    sm.historical_data.return_value = {
        "obisCode": "1-1:1.8.0",
        "einheit": "WH",
        "messwerte": [
            {
                "messwert": 16310437,
                "zeitVon": "2026-11-28T23:00:00Z",
                "zeitBis": "2026-11-29T23:00:00Z",
            },
            {
                "messwert": 16314770,
                "zeitVon": "2026-11-29T23:00:00Z",
                "zeitBis": "2026-11-30T23:00:00Z",
            },
            {
                "messwert": None,
                "zeitVon": "2026-11-30T23:00:00Z",
                "zeitBis": "2026-12-01T23:00:00Z",
            },
        ],
    }

    asm = AsyncSmartmeter(hass, sm)
    value, ts = await asm.get_latest_meter_reading_from_historic_data(
        "AT001000000000000000100001111111111",
        datetime(2026, 11, 28),
        datetime(2026, 12, 2),
    )

    assert value == 16314.77
    assert ts == "2026-11-30T23:00:00Z"


@pytest.mark.asyncio
async def test_async_smartmeter_respects_kwh_unit_for_meter_reading():
    hass = MagicMock()

    async def run_job(fn, *args):
        return fn(*args)

    hass.async_add_executor_job = AsyncMock(side_effect=run_job)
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
async def test_import_statistics_imports_zero_consumption_hours():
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
    write.assert_called_once()


def test_wnsm_sensor_initial_state_and_granularity_none():
    sensor = WNSMSensor("user", "pass", "AT001000000000000000100001111111111")
    assert sensor.native_value is None
    assert sensor.get_state is None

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
    mock_asm.get_latest_meter_reading_from_historic_data = AsyncMock(
        return_value=(16314.77, "2026-11-30T23:00:00Z")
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
        mock_importer.async_import = AsyncMock()

        await sensor.async_update()

        assert sensor.available is True
        assert sensor.native_value == 16314.77
        assert sensor.extra_state_attributes["last_reading_at"] == "2026-11-30T23:00:00Z"
        assert sensor.extra_state_attributes["daily_consumption"] == 0.375
        assert len(sensor.extra_state_attributes["quarter_hour_values"]) == 2
        assert "last_updated" in sensor.extra_state_attributes
        mock_importer.async_import.assert_awaited_once_with(
            zaehlpunkt_response={"active": True, "smartMeterReady": True, "granularity": "QUARTER_HOUR"}
        )

        # Transient empty reading on next poll must not overwrite native_value with None
        mock_asm.get_latest_meter_reading_from_historic_data = AsyncMock(return_value=(None, None))
        mock_asm.get_bewegungsdaten = AsyncMock(side_effect=SmartmeterQueryError("temporary"))
        await sensor.async_update()

        assert sensor.available is True
        assert sensor.native_value == 16314.77
        assert sensor.extra_state_attributes["last_reading_at"] == "2026-11-30T23:00:00Z"
        assert sensor.extra_state_attributes["daily_consumption"] == 0.375
