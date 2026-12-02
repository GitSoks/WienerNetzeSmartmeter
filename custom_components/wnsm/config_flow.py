"""Config flow and options flow for Wiener Netze Smartmeter."""
from __future__ import annotations

from collections.abc import Mapping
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
    CONF_EXPOSE_QUARTER_HOUR_VALUES,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_ZAEHLPUNKTE,
    DEFAULT_EXPOSE_QUARTER_HOUR_VALUES,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DOMAIN,
)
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

    async def async_step_user(self, user_input: Optional[dict[str, Any]] = None):
        """Invoked when a user initiates a flow via the user interface."""
        errors: dict[str, str] = {}
        if user_input is not None:
            zps, errors = await self._try_validate(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                self.data = dict(user_input)
                self.data[CONF_ZAEHLPUNKTE] = _active_zaehlpunkte_from_contracts(zps)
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
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            zps, errors = await self._try_validate(
                user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
            )
            if not errors:
                data_updates = {
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                }
                active_zps = _active_zaehlpunkte_from_contracts(zps)
                if active_zps:
                    data_updates[CONF_ZAEHLPUNKTE] = active_zps
                return self.async_update_reload_and_abort(
                    reauth_entry,
                    data_updates=data_updates,
                )

        default_username = (
            user_input[CONF_USERNAME]
            if user_input is not None
            else reauth_entry.data.get(CONF_USERNAME, "")
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=default_username): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
            }
        )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema,
            errors=errors,
        )


class WNSMOptionsFlow(config_entries.OptionsFlow):
    """Options flow for polling interval and quarter-hour attribute exposure."""

    async def async_step_init(self, user_input: Optional[dict[str, Any]] = None):
        """Manage the integration options."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        scan_default = int(
            self.config_entry.options.get(
                CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS
            )
        )
        qh_default = bool(
            self.config_entry.options.get(
                CONF_EXPOSE_QUARTER_HOUR_VALUES, DEFAULT_EXPOSE_QUARTER_HOUR_VALUES
            )
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL_HOURS, default=scan_default): vol.All(
                    vol.Coerce(int), vol.Range(min=1, max=24)
                ),
                vol.Required(CONF_EXPOSE_QUARTER_HOUR_VALUES, default=qh_default): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
