"""Config flow and options flow for Wiener Netze Smartmeter."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
import json
import logging
from typing import Any, Optional

from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
import homeassistant.helpers.config_validation as cv
import voluptuous as vol

from .api import Smartmeter
from .api.errors import SmartmeterConnectionError, SmartmeterError, SmartmeterLoginError
from .const import (
    ATTRS_ZAEHLPUNKTE_CALL,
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
    DEFAULT_COST_DISCOUNT_THRESHOLD_KWH,
    DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS,
    DEFAULT_COST_MONTHLY_BASE_FEE,
    DEFAULT_COST_PRICE_DISCOUNTED,
    DEFAULT_COST_PRICE_STANDARD,
    DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE,
    DEFAULT_COST_SOLAR_PRICE,
    DEFAULT_COST_SOLAR_START_DATE,
    DEFAULT_COST_SOMMER_SNAP_DISCOUNT,
    DEFAULT_COST_TARIFF_PERIODS,
    DEFAULT_COST_TRACKING_ENABLED,
    DEFAULT_EXPOSE_QUARTER_HOUR_VALUES,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SMART_POLLING,
    DOMAIN,
)
from .costs import default_cost_start_date, parse_tariff_periods
from .utils import translate_dict

_LOGGER = logging.getLogger(__name__)

AUTH_SCHEMA = vol.Schema(
    {vol.Required(CONF_USERNAME): cv.string, vol.Required(CONF_PASSWORD): cv.string}
)


def _active_zaehlpunkte_from_contracts(zps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter active Zaehlpunkte and map API fields to stored config format."""
    return [
        translate_dict(zp, ATTRS_ZAEHLPUNKTE_CALL)
        for zp in zps
        if zp.get("isActive")
    ]


def _normalize_username(username: str) -> str:
    """Normalize Wiener Netze username for duplicate-entry detection."""
    return username.strip().lower()


class WienerNetzeSmartMeterCustomConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Wiener Netze Smartmeter config flow."""

    VERSION = 1
    data: Optional[dict[str, Any]] = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> WNSMOptionsFlow:
        """Return the options flow handler."""
        return WNSMOptionsFlow()

    async def validate_auth(self, username: str, password: str) -> list[dict[str, Any]]:
        """Validate credentials and return discovered Zaehlpunkte."""
        smartmeter = Smartmeter(username, password)
        await self.hass.async_add_executor_job(smartmeter.login)
        contracts = await self.hass.async_add_executor_job(smartmeter.zaehlpunkte)
        zaehlpunkte: list[dict[str, Any]] = []
        if isinstance(contracts, list):
            for contract in contracts:
                if contract.get("zaehlpunkte"):
                    zaehlpunkte.extend(contract["zaehlpunkte"])
        return zaehlpunkte

    async def _try_validate(
        self, username: str, password: str
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Run credential validation and map exceptions to form error keys."""
        errors: dict[str, str] = {}
        try:
            zps = await self.validate_auth(username, password)
            return zps, errors
        except SmartmeterConnectionError as exc:
            _LOGGER.warning("Connection error validating Wiener Netze auth: %s", exc)
            errors["base"] = "connection_error"
        except (SmartmeterLoginError, SmartmeterError) as exc:
            _LOGGER.warning("Authentication error validating Wiener Netze credentials: %s", exc)
            errors["base"] = "auth"
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.warning("Unexpected error validating Wiener Netze auth: %s", exc)
            errors["base"] = "unknown"
        return [], errors

    def _has_conflicting_entry(
        self, normalized_username: str, exclude_entry_id: str | None = None
    ) -> bool:
        """Return True if another entry already uses this normalized username."""
        for existing in self._async_current_entries():
            if exclude_entry_id and existing.entry_id == exclude_entry_id:
                continue
            existing_id = existing.unique_id or str(existing.data.get(CONF_USERNAME, ""))
            if _normalize_username(existing_id) == normalized_username:
                return True
        return False

    async def _async_update_existing_entry(
        self,
        entry: config_entries.ConfigEntry,
        step_id: str,
        user_input: Optional[dict[str, Any]],
    ):
        """Shared handler for reauth_confirm and reconfigure steps."""
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            normalized = _normalize_username(username)
            if self._has_conflicting_entry(normalized, exclude_entry_id=entry.entry_id):
                return self.async_abort(reason="already_configured")

            zps, errors = await self._try_validate(username, user_input[CONF_PASSWORD])
            if not errors:
                data_updates: dict[str, Any] = {
                    CONF_USERNAME: username,
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                active_zps = _active_zaehlpunkte_from_contracts(zps)
                if active_zps:
                    data_updates[CONF_ZAEHLPUNKTE] = active_zps
                return self.async_update_reload_and_abort(
                    entry,
                    unique_id=normalized,
                    data_updates=data_updates,
                )

        default_username = (
            user_input[CONF_USERNAME]
            if user_input is not None
            else entry.data.get(CONF_USERNAME, "")
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=default_username): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
            }
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
        )

    async def async_step_user(self, user_input: Optional[dict[str, Any]] = None):
        """Invoked when a user initiates a flow via the user interface."""
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME].strip()
            normalized = _normalize_username(username)
            if self._has_conflicting_entry(normalized):
                return self.async_abort(reason="already_configured")

            await self.async_set_unique_id(normalized)
            self._abort_if_unique_id_configured()

            zps, errors = await self._try_validate(username, user_input[CONF_PASSWORD])
            if not errors:
                self.data = {
                    **user_input,
                    CONF_USERNAME: username,
                    CONF_ZAEHLPUNKTE: _active_zaehlpunkte_from_contracts(zps),
                }
                return self.async_create_entry(
                    title="Wiener Netze Smartmeter", data=self.data
                )

        return self.async_show_form(
            step_id="user", data_schema=AUTH_SCHEMA, errors=errors
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]):
        """Handle reauthentication when credentials become invalid."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: Optional[dict[str, Any]] = None):
        """Confirm new credentials during reauthentication."""
        return await self._async_update_existing_entry(
            self._get_reauth_entry(), "reauth_confirm", user_input
        )

    async def async_step_reconfigure(self, user_input: Optional[dict[str, Any]] = None):
        """Handle manual reconfiguration of credentials and active meters."""
        return await self._async_update_existing_entry(
            self._get_reconfigure_entry(), "reconfigure", user_input
        )


class WNSMOptionsFlow(config_entries.OptionsFlow):
    """Options flow for polling, quarter-hour attributes, and electricity cost tracking."""

    async def async_step_init(self, user_input: Optional[dict[str, Any]] = None):
        """Manage the integration options."""
        errors: dict[str, str] = {}
        current = user_input if user_input is not None else self.config_entry.options

        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_COST_START_DATE in user_input:
                raw_start = str(user_input[CONF_COST_START_DATE]).strip()
                try:
                    cleaned[CONF_COST_START_DATE] = date.fromisoformat(raw_start).isoformat()
                except ValueError:
                    errors[CONF_COST_START_DATE] = "invalid_date"

            if CONF_COST_SOLAR_START_DATE in user_input:
                raw_solar_start = str(user_input.get(CONF_COST_SOLAR_START_DATE) or "").strip()
                if raw_solar_start:
                    try:
                        cleaned[CONF_COST_SOLAR_START_DATE] = date.fromisoformat(
                            raw_solar_start
                        ).isoformat()
                    except ValueError:
                        errors[CONF_COST_SOLAR_START_DATE] = "invalid_date"
                else:
                    cleaned[CONF_COST_SOLAR_START_DATE] = ""

            if CONF_COST_TARIFF_PERIODS in user_input:
                raw_periods = user_input.get(CONF_COST_TARIFF_PERIODS)
                if isinstance(raw_periods, list):
                    raw_periods_text = json.dumps(raw_periods)
                else:
                    raw_periods_text = str(raw_periods or "").strip()
                if raw_periods_text:
                    try:
                        parse_tariff_periods(raw_periods_text, strict=True)
                    except ValueError:
                        errors[CONF_COST_TARIFF_PERIODS] = "invalid_tariff_periods"
                    else:
                        cleaned[CONF_COST_TARIFF_PERIODS] = raw_periods_text
                else:
                    cleaned[CONF_COST_TARIFF_PERIODS] = ""

            if not errors:
                return self.async_create_entry(title="", data=cleaned)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SMART_POLLING,
                    default=bool(current.get(CONF_SMART_POLLING, DEFAULT_SMART_POLLING)),
                ): bool,
                vol.Required(
                    CONF_SCAN_INTERVAL_HOURS,
                    default=int(current.get(CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS)),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=24)),
                vol.Required(
                    CONF_EXPOSE_QUARTER_HOUR_VALUES,
                    default=bool(
                        current.get(
                            CONF_EXPOSE_QUARTER_HOUR_VALUES, DEFAULT_EXPOSE_QUARTER_HOUR_VALUES
                        )
                    ),
                ): bool,
                vol.Required(
                    CONF_COST_TRACKING_ENABLED,
                    default=bool(
                        current.get(CONF_COST_TRACKING_ENABLED, DEFAULT_COST_TRACKING_ENABLED)
                    ),
                ): bool,
                vol.Required(
                    CONF_COST_PRICE_DISCOUNTED,
                    default=float(
                        current.get(CONF_COST_PRICE_DISCOUNTED, DEFAULT_COST_PRICE_DISCOUNTED)
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=10.0)),
                vol.Required(
                    CONF_COST_PRICE_STANDARD,
                    default=float(
                        current.get(CONF_COST_PRICE_STANDARD, DEFAULT_COST_PRICE_STANDARD)
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=10.0)),
                vol.Required(
                    CONF_COST_DISCOUNT_THRESHOLD_KWH,
                    default=float(
                        current.get(
                            CONF_COST_DISCOUNT_THRESHOLD_KWH, DEFAULT_COST_DISCOUNT_THRESHOLD_KWH
                        )
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1000000.0)),
                vol.Required(
                    CONF_COST_MONTHLY_BASE_FEE,
                    default=float(
                        current.get(CONF_COST_MONTHLY_BASE_FEE, DEFAULT_COST_MONTHLY_BASE_FEE)
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1000.0)),
                vol.Required(
                    CONF_COST_SOMMER_SNAP_DISCOUNT,
                    default=float(
                        current.get(
                            CONF_COST_SOMMER_SNAP_DISCOUNT,
                            DEFAULT_COST_SOMMER_SNAP_DISCOUNT,
                        )
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=10.0)),
                vol.Required(
                    CONF_COST_SOLAR_PRICE,
                    default=float(
                        current.get(CONF_COST_SOLAR_PRICE, DEFAULT_COST_SOLAR_PRICE)
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=10.0)),
                vol.Required(
                    CONF_COST_SOLAR_MONTHLY_BASE_FEE,
                    default=float(
                        current.get(
                            CONF_COST_SOLAR_MONTHLY_BASE_FEE,
                            DEFAULT_COST_SOLAR_MONTHLY_BASE_FEE,
                        )
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=1000.0)),
                vol.Required(
                    CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
                    default=bool(
                        current.get(
                            CONF_COST_INCLUDE_BASE_FEE_IN_STATS,
                            DEFAULT_COST_INCLUDE_BASE_FEE_IN_STATS,
                        )
                    ),
                ): bool,
                vol.Required(
                    CONF_COST_START_DATE,
                    default=str(current.get(CONF_COST_START_DATE, default_cost_start_date())),
                ): cv.string,
                vol.Optional(
                    CONF_COST_SOLAR_START_DATE,
                    default=str(
                        current.get(CONF_COST_SOLAR_START_DATE, DEFAULT_COST_SOLAR_START_DATE)
                        or ""
                    ),
                ): cv.string,
                vol.Optional(
                    CONF_COST_TARIFF_PERIODS,
                    default=str(
                        current.get(CONF_COST_TARIFF_PERIODS, DEFAULT_COST_TARIFF_PERIODS)
                        or ""
                    ),
                ): cv.string,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
