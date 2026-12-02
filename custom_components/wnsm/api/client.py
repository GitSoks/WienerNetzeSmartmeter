"""Contains the Smartmeter API Client."""
import json
import logging
from datetime import datetime, timedelta, date, timezone
from urllib import parse
from typing import List, Dict, Any

import requests
from dateutil.relativedelta import relativedelta
from lxml import html

import base64
import hashlib
import os
import copy
import re

from . import constants as const
from .errors import (
    SmartmeterConnectionError,
    SmartmeterLoginError,
    SmartmeterQueryError,
)

logger = logging.getLogger(__name__)


class Smartmeter:
    """Smartmeter client."""

    def __init__(self, username, password, input_code_verifier=None):
        """Access the Smartmeter API.

        Args:
            username (str): Username used for API Login.
            password (str): Password used for API Login.
        """
        self.username = username
        self.password = password
        self.session = requests.Session()
        self._access_token = None
        self._refresh_token = None
        self._api_gateway_token = None
        self._access_token_expiration = None
        self._refresh_token_expiration = None
        self._api_gateway_b2b_token = None
        self._contracts_cache = None
        self._contracts_cache_expires = None

        self._code_verifier = None
        if input_code_verifier is not None:
            if self.is_valid_code_verifier(input_code_verifier):
                self._code_verifier = input_code_verifier

        self._code_challenge = None
        self._local_login_args = None

    def reset(self):
        self.session = requests.Session()
        self._access_token = None
        self._refresh_token = None
        self._api_gateway_token = None
        self._access_token_expiration = None
        self._refresh_token_expiration = None
        self._api_gateway_b2b_token = None
        self._contracts_cache = None
        self._contracts_cache_expires = None
        self._code_verifier = None
        self._code_challenge = None
        self._local_login_args = None

    def is_login_expired(self):
        return self._access_token_expiration is not None and datetime.now() >= self._access_token_expiration

    def is_logged_in(self):
        return self._access_token is not None and not self.is_login_expired()

    def generate_code_verifier(self):
        """
        generate a code verifier
        """
        return base64.urlsafe_b64encode(os.urandom(32)).decode('utf-8').rstrip('=')
    
    def generate_code_challenge(self, code_verifier):
        """
        generate a code challenge from the code verifier
        """
        code_challenge = hashlib.sha256(code_verifier.encode('utf-8')).digest()
        return base64.urlsafe_b64encode(code_challenge).decode('utf-8').rstrip('=')

    def is_valid_code_verifier(self, code_verifier):
        if not (43 <= len(code_verifier) <= 128):
            return False

        pattern = r'^[A-Za-z0-9\-._~]+$'
        if not re.match(pattern, code_verifier):
            return False
        
        return True
    
    def load_login_page(self):
        """
        loads login page and extracts encoded login url
        """
        
        #generate a code verifier, which serves as a secure random value
        if not hasattr(self, '_code_verifier') or self._code_verifier is None:
           #only generate if it does not exist 
           self._code_verifier = self.generate_code_verifier()
        
        #generate a code challenge from the code verifier to enhance security
        self._code_challenge = self.generate_code_challenge(self._code_verifier)
        
        #copy const.LOGIN_ARGS
        self._local_login_args = copy.deepcopy(const.LOGIN_ARGS)
        
        #add code_challenge in self._local_login_args
        self._local_login_args["code_challenge"] = self._code_challenge
        
        login_url = const.AUTH_URL + "auth?" + parse.urlencode(self._local_login_args)
        try:
            result = self.session.get(login_url, timeout=60.0)
        except Exception as exception:
            raise SmartmeterConnectionError("Could not load login page") from exception
        if result.status_code != 200:
            raise SmartmeterConnectionError(
                f"Could not load login page. Error: {result.content}"
            )
        tree = html.fromstring(result.content)
        forms = tree.xpath("(//form/@action)")
        
        if not forms:
            raise SmartmeterConnectionError("No form found on the login page.")
        
        action = forms[0]
        return action

    def credentials_login(self, url):
        """
        login with credentials provided the login url
        """
        try:
            result = self.session.post(
                url,
                data={
                    "username": self.username,
                    "login": " "
                },
                allow_redirects=False,
                timeout=60.0,
            )
            tree = html.fromstring(result.content)
            forms = tree.xpath("(//form/@action)")
            if not forms:
                raise SmartmeterConnectionError("No form found on credentials login page.")
            action = forms[0]

            result = self.session.post(
                action,
                data={
                    "username": self.username,
                    "password": self.password,
                },
                allow_redirects=False,
                timeout=60.0,
            )
        except Exception as exception:
            raise SmartmeterConnectionError(
                "Could not login with credentials"
            ) from exception

        if "Location" not in result.headers:
            raise SmartmeterLoginError("Login failed. Check username/password.")
        location = result.headers["Location"]

        parsed_url = parse.urlparse(location)

        fragment_dict = dict(
            [
                x.split("=")
                for x in parsed_url.fragment.split("&")
                if len(x.split("=")) == 2
            ]
        )
        if "code" not in fragment_dict:
            raise SmartmeterLoginError(
                "Login failed. Could not extract 'code' from 'Location'"
            )

        code = fragment_dict["code"]
        return code

    def is_refresh_token_valid(self):
        return (
            self._refresh_token is not None
            and self._refresh_token_expiration is not None
            and datetime.now() < self._refresh_token_expiration
        )

    def _post_token_request(self, payload: dict[str, Any]):
        try:
            result = self.session.post(
                const.AUTH_URL + "token",
                data=payload,
                timeout=60.0,
            )
        except Exception as exception:
            raise SmartmeterConnectionError(
                "Could not obtain access token"
            ) from exception

        if result.status_code != 200:
            raise SmartmeterConnectionError(
                f"Could not obtain access token: {result.content}"
            )
        try:
            tokens = result.json()
        except ValueError as exception:
            raise SmartmeterConnectionError(
                "Could not parse access token response as JSON"
            ) from exception
        if tokens.get("token_type") != "Bearer":
            raise SmartmeterLoginError(
                f'Bearer token required, but got {tokens.get("token_type")!r}'
            )
        return tokens

    def load_tokens(self, code):
        """
        Provided the totp code loads access and refresh token
        """
        return self._post_token_request(
            const.build_access_token_args(code=code, code_verifier=self._code_verifier)
        )

    def refresh_tokens(self):
        """Refresh access and refresh tokens using the current refresh_token."""
        if not self.is_refresh_token_valid():
            raise SmartmeterConnectionError("Refresh token is missing or expired")
        return self._post_token_request(
            {
                "grant_type": "refresh_token",
                "client_id": "wn-smartmeter",
                "refresh_token": self._refresh_token,
            }
        )

    def _store_tokens(self, tokens: dict[str, Any], refresh_api_keys: bool = True) -> None:
        self._access_token = tokens["access_token"]
        if tokens.get("refresh_token"):
            self._refresh_token = tokens["refresh_token"]
        now = datetime.now()
        self._access_token_expiration = now + timedelta(seconds=tokens["expires_in"])
        refresh_expires = tokens.get("refresh_expires_in", tokens["expires_in"])
        self._refresh_token_expiration = now + timedelta(seconds=refresh_expires)

        logger.debug("Access Token valid until %s" % self._access_token_expiration)

        if refresh_api_keys or not self._api_gateway_token or not self._api_gateway_b2b_token:
            self._api_gateway_token, self._api_gateway_b2b_token = self._get_api_key(
                self._access_token
            )

    def login(self):
        """
        login with credentials specified in ctor
        """
        if self.is_logged_in():
            return self
        if self.is_login_expired() and self.is_refresh_token_valid():
            try:
                tokens = self.refresh_tokens()
                self._store_tokens(tokens, refresh_api_keys=False)
                return self
            except (SmartmeterConnectionError, SmartmeterLoginError, KeyError) as exc:
                logger.debug("Token refresh failed, falling back to full login: %s", exc)
        if self.is_login_expired():
            self.reset()
        if not self.is_logged_in():
            url = self.load_login_page()
            code = self.credentials_login(url)
            tokens = self.load_tokens(code)
            self._store_tokens(tokens, refresh_api_keys=True)
        return self

    def _access_valid_or_raise(self):
        """Checks if the access token is still valid or raises an exception"""
        if datetime.now() >= self._access_token_expiration:
            # TODO: If the refresh token is still valid, it could be refreshed here
            raise SmartmeterConnectionError(
                "Access Token is not valid anymore, please re-log!"
            )

    def _get_api_key(self, token):
        self._access_valid_or_raise()

        headers = {"Authorization": f"Bearer {token}"}
        try:
            response = self.session.get(const.API_CONFIG_URL, headers=headers, timeout=60.0)
            response.raise_for_status()
            result = response.json()
        except Exception as exception:
            raise SmartmeterConnectionError("Could not obtain API key") from exception

        find_keys = ["b2cApiKey", "b2bApiKey"]
        for key in find_keys:
            if key not in result:
                raise SmartmeterConnectionError(f"{key} not found in response!")

        # The b2bApiUrl and b2cApiUrl can also be gathered from the configuration
        # TODO: reduce code duplication...
        if "b2cApiUrl" in result and result["b2cApiUrl"] != const.API_URL:
            const.API_URL = result["b2cApiUrl"]
            logger.warning("The b2cApiUrl has changed to %s! Update API_URL!", const.API_URL)
        if "b2bApiUrl" in result and result["b2bApiUrl"] != const.API_URL_B2B:
            const.API_URL_B2B = result["b2bApiUrl"]
            logger.warning("The b2bApiUrl has changed to %s! Update API_URL_B2B!", const.API_URL_B2B)

        return (result[key] for key in find_keys)

    @staticmethod
    def _to_utc(dt_value):
        if isinstance(dt_value, datetime) and dt_value.tzinfo is not None:
            return dt_value.astimezone(timezone.utc)
        return dt_value

    @staticmethod
    def _dt_string(datetime_string):
        return Smartmeter._to_utc(datetime_string).strftime(const.API_DATE_FORMAT)[:-3] + "Z"

    @staticmethod
    def _parse_api_response(response, url: str, data):
        try:
            payload = response.json()
        except ValueError as exception:
            body_preview = (response.text or "")[:500]
            logger.debug(
                "\nAPI Request: %s\n%s\n\nNon-JSON API Response (HTTP %s): %s",
                url,
                "" if data is None else "body: " + json.dumps(data, indent=2),
                response.status_code,
                body_preview,
            )
            raise SmartmeterQueryError(
                f"Invalid JSON response from API (HTTP {response.status_code})",
                code=response.status_code,
                error_response=body_preview,
            ) from exception

        if logger.isEnabledFor(logging.DEBUG):
            logger.debug(
                "\nAPI Request: %s\n%s\n\nAPI Response: %s",
                url,
                "" if data is None else "body: " + json.dumps(data, indent=2),
                None if payload is None else json.dumps(payload, indent=2),
            )

        if response.status_code >= 400 and (
            not isinstance(payload, dict) or "Exception" not in payload
        ):
            raise SmartmeterQueryError(
                f"API returned HTTP {response.status_code}",
                code=response.status_code,
                error_response=json.dumps(payload)[:500],
            )
        return payload

    def _call_api(
        self,
        endpoint,
        base_url=None,
        method="GET",
        data=None,
        query=None,
        return_response=False,
        timeout=60.0,
        extra_headers=None,
    ):
        self._access_valid_or_raise()

        if base_url is None:
            base_url = const.API_URL
        url = parse.urljoin(base_url, endpoint)
        if query:
            url += ("?" if "?" not in endpoint else "&") + parse.urlencode(query)

        headers = {"Authorization": f"Bearer {self._access_token}"}
        if base_url == const.API_URL:
            headers["X-Gateway-APIKey"] = self._api_gateway_token
        elif base_url == const.API_URL_B2B:
            headers["X-Gateway-APIKey"] = self._api_gateway_b2b_token
        if extra_headers:
            headers.update(extra_headers)
        if data:
            headers["Content-Type"] = "application/json"

        try:
            response = self.session.request(
                method, url, headers=headers, json=data, timeout=timeout
            )
        except requests.exceptions.RequestException as exception:
            raise SmartmeterConnectionError(f"API request failed: {exception}") from exception

        if return_response:
            return response
        return self._parse_api_response(response, url, data)

    def _cached_or_fetch_zaehlpunkte(self):
        if (
            self._contracts_cache is not None
            and self._contracts_cache_expires is not None
            and datetime.now() < self._contracts_cache_expires
        ):
            return self._contracts_cache
        return self.zaehlpunkte()

    def get_zaehlpunkt(self, zaehlpunkt: str = None) -> tuple[str, str, str]:
        contracts = self._cached_or_fetch_zaehlpunkte()
        if not contracts or not isinstance(contracts, list):
            raise SmartmeterQueryError("No contracts found in zaehlpunkte response.")
        if zaehlpunkt is None:
            first_zps = contracts[0].get("zaehlpunkte") or []
            if not first_zps:
                raise SmartmeterQueryError("No zaehlpunkte found in first contract.")
            customer_id = contracts[0]["geschaeftspartner"]
            zp = first_zps[0]["zaehlpunktnummer"]
            anlagetype = first_zps[0]["anlage"]["typ"]
        else:
            customer_id = zp = anlagetype = None
            for contract in contracts:
                zp_details = [
                    z for z in (contract.get("zaehlpunkte") or [])
                    if z.get("zaehlpunktnummer") == zaehlpunkt
                ]
                if len(zp_details) > 0:
                    anlagetype = zp_details[0]["anlage"]["typ"]
                    zp = zp_details[0]["zaehlpunktnummer"]
                    customer_id = contract["geschaeftspartner"]
                    # The same zaehlpunkt can be listed under several contracts,
                    # e.g. after a move or a change of supplier. Only the active
                    # contract returns data; querying bewegungsdaten with the
                    # geschaeftspartner of an expired one yields a descriptor
                    # with einheit=None and no values, which aborts the import.
                    # Stop at the active contract, otherwise keep the previous
                    # behaviour of taking the last match.
                    if zp_details[0].get("isActive"):
                        break
            if anlagetype is None:
                raise SmartmeterQueryError(f"Zaehlpunkt {zaehlpunkt} not found.")
        return customer_id, zp, const.AnlagenType.from_str(anlagetype)

    def zaehlpunkte(self):
        """Returns zaehlpunkte for currently logged in user."""
        result = self._call_api("zaehlpunkte")
        self._contracts_cache = result
        self._contracts_cache_expires = datetime.now() + timedelta(seconds=60)
        return result

    def consumptions(self):
        """Returns response from 'consumptions' endpoint."""
        return self._call_api("zaehlpunkt/consumptions")

    def base_information(self):
        """Returns response from 'baseInformation' endpoint."""
        return self._call_api("zaehlpunkt/baseInformation")

    def meter_readings(self):
        """Returns response from 'meterReadings' endpoint."""
        return self._call_api("zaehlpunkt/meterReadings")

    def verbrauch(
        self,
        customer_id: str,
        zaehlpunkt: str,
        date_from: datetime,
        resolution: const.Resolution = const.Resolution.HOUR
    ):
        """Returns energy usage.

        This returns hourly or quarter hour consumptions for a single day,
        i.e., for 24 hours after the given date_from.

        Args:
            customer_id (str): Customer ID returned by zaehlpunkt call ("geschaeftspartner")
            zaehlpunkt (str, optional): id for desired smartmeter.
                If None, check for first meter in user profile.
            date_from (datetime): Start date for energy usage request
            date_to (datetime, optional): End date for energy usage request.
                Defaults to datetime.now()
            resolution (const.Resolution, optional): Specify either 1h or 15min resolution
        Returns:
            dict: JSON response of api call to
                'messdaten/CUSTOMER_ID/ZAEHLPUNKT/verbrauchRaw'
        """
        if zaehlpunkt is None or customer_id is None:
            customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt()
        endpoint = f"messdaten/{customer_id}/{zaehlpunkt}/verbrauch"
        query = const.build_verbrauchs_args(
            # This one does not have a dateTo...
            dateFrom=self._dt_string(date_from),
            dayViewResolution=resolution.value
        )
        return self._call_api(endpoint, query=query)

    def verbrauchRaw(
        self,
        customer_id: str,
        zaehlpunkt: str,
        date_from: datetime,
        date_to: datetime = None,
    ):
        """Returns energy usage.
        This can be used to query the daily consumption for a long period of time,
        for example several months or a week.

        Note: The minimal resolution is a single day.
        For hourly consumptions use `verbrauch`.

        Args:
            customer_id (str): Customer ID returned by zaehlpunkt call ("geschaeftspartner")
            zaehlpunkt (str, optional): id for desired smartmeter.
                If None, check for first meter in user profile.
            date_from (datetime): Start date for energy usage request
            date_to (datetime, optional): End date for energy usage request.
                Defaults to datetime.now()
        Returns:
            dict: JSON response of api call to
                'messdaten/CUSTOMER_ID/ZAEHLPUNKT/verbrauchRaw'
        """
        if date_to is None:
            date_to = datetime.now()
        if zaehlpunkt is None or customer_id is None:
            customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt()
        endpoint = f"messdaten/{customer_id}/{zaehlpunkt}/verbrauchRaw"
        query = dict(
            # These are the only three fields that are used for that endpoint:
            dateFrom=self._dt_string(date_from),
            dateTo=self._dt_string(date_to),
            granularity="DAY",
        )
        return self._call_api(endpoint, query=query)

    def profil(self):
        """Returns profile of a logged-in user.

        Returns:
            dict: JSON response of api call to 'user/profile'
        """
        return self._call_api("user/profile", const.API_URL_ALT)

    def ereignisse(
        self, date_from: datetime, date_to: datetime = None, zaehlpunkt=None
    ):
        """Returns events between date_from and date_to of a specific smart meter.
        Args:
            date_from (datetime.datetime): Starting date for request
            date_to (datetime.datetime, optional): Ending date for request.
                Defaults to datetime.datetime.now().
            zaehlpunkt (str, optional): id for desired smart meter.
                If is None check for first meter in user profile.
        Returns:
            dict: JSON response of api call to 'user/ereignisse'
        """
        if date_to is None:
            date_to = datetime.now()
        if zaehlpunkt is None:
            customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt()
        query = {
            "zaehlpunkt": zaehlpunkt,
            "dateFrom": self._dt_string(date_from),
            "dateUntil": self._dt_string(date_to),
        }
        return self._call_api("user/ereignisse", const.API_URL_ALT, query=query)

    def create_ereignis(self, zaehlpunkt, name, date_from, date_to=None):
        """Creates new event.
        Args:
            zaehlpunkt (str): Id for desired smartmeter.
                If None, check for first meter in user profile
            name (str): Event name
            date_from (datetime.datetime): (Starting) date for request
            date_to (datetime.datetime, optional): Ending date for request.
        Returns:
            dict: JSON response of api call to 'user/ereignis'
        """
        if date_to is None:
            dto = None
            typ = "ZEITPUNKT"
        else:
            dto = self._dt_string(date_to)
            typ = "ZEITSPANNE"

        data = {
            "endAt": dto,
            "name": name,
            "startAt": self._dt_string(date_from),
            "typ": typ,
            "zaehlpunkt": zaehlpunkt,
        }

        return self._call_api("user/ereignis", data=data, method="POST")

    def delete_ereignis(self, ereignis_id):
        """Deletes ereignis."""
        return self._call_api(f"user/ereignis/{ereignis_id}", method="DELETE")

    def find_valid_obis_data(self, zaehlwerke: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Find and validate data with valid OBIS codes from a list of zaehlwerke.
        """
        
        # Check if any OBIS codes exist
        all_obis_codes = [zaehlwerk.get("obisCode") for zaehlwerk in zaehlwerke]
        if not any(all_obis_codes):
            logger.debug("Returned zaehlwerke: %s", zaehlwerke)
            raise SmartmeterQueryError("No OBIS codes found in the provided data.")
        
        # Filter data for valid OBIS codes
        valid_data = [
            zaehlwerk for zaehlwerk in zaehlwerke
            if zaehlwerk.get("obisCode") in const.VALID_OBIS_CODES
        ]
        
        if not valid_data:
            logger.debug("Returned zaehlwerke: %s", zaehlwerke)
            raise SmartmeterQueryError(f"No valid OBIS code found. OBIS codes in data: {all_obis_codes}")
        
        # Check for empty or missing messwerte
        for zaehlwerk in valid_data:
            if not zaehlwerk.get("messwerte"):
                obis = zaehlwerk.get("obisCode")
                logger.debug(f"Valid OBIS code '{obis}' has empty or missing messwerte. Data is probably not available yet.")
                
        # Log a warning if multiple valid OBIS codes are found        
        if len(valid_data) > 1:
            found_valid_obis = [zaehlwerk["obisCode"] for zaehlwerk in valid_data]
            logger.warning(f"Multiple valid OBIS codes found: {found_valid_obis}. Using the first one.")

        return valid_data[0]

    def historical_data(
        self,
        zaehlpunktnummer: str = None,
        date_from: date = None,
        date_until: date = None,
        valuetype: const.ValueType = const.ValueType.METER_READ
    ):
        """
        Query historical data in a batch
        If no arguments are given, a span of three year is queried (same day as today but from current year - 3).
        If date_from is not given but date_until, again a three year span is assumed.
        """
        # Resolve Zaehlpunkt
        if zaehlpunktnummer is None:
            customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt()
        else:
            customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt(zaehlpunktnummer)

        # Set date range defaults
        if date_until is None:
            date_until = date.today()
            
        if date_from is None:
            date_from = date_until - relativedelta(years=3)

        # Query parameters
        query = {
            "datumVon": date_from.strftime("%Y-%m-%d"),
            "datumBis": date_until.strftime("%Y-%m-%d"),
            "wertetyp": valuetype.value,
        }
        
        extra = {
            # For this API Call, requesting json is important!
            "Accept": "application/json"
        }

        # API Call
        data = self._call_api(
            f"zaehlpunkte/{customer_id}/{zaehlpunkt}/messwerte",
            base_url=const.API_URL_B2B,
            query=query,
            extra_headers=extra,
        )

        # Sanity check: Validate returned zaehlpunkt
        if data.get("zaehlpunkt") != zaehlpunkt:
            logger.debug("Returned data: %s", data)
            raise SmartmeterQueryError("Returned data does not match given zaehlpunkt!")

        # Validate and extract valid OBIS data
        zaehlwerke = data.get("zaehlwerke")
        if not zaehlwerke:
            logger.debug("Returned data: %s", data)
            raise SmartmeterQueryError("Returned data does not contain any zaehlwerke or is empty.")

        valid_obis_data = self.find_valid_obis_data(zaehlwerke)
        return valid_obis_data

    def zaehlwerke(self, customer_id: str = None, zaehlpunkt: str = None):
        """Return meter register / profile role definitions for a Zaehlpunkt."""
        if customer_id is None or zaehlpunkt is None:
            resolved_cid, resolved_zp, _ = self.get_zaehlpunkt(zaehlpunkt)
            customer_id = customer_id or resolved_cid
            zaehlpunkt = zaehlpunkt or resolved_zp
        return self._call_api(
            f"user/zaehlpunkte/{customer_id}/{zaehlpunkt}/zaehlwerke",
            const.API_URL_ALT,
        )

    def energiegemeinschaften(self, customer_id: str = None, zaehlpunkt: str = None):
        """Return energy community / GEA participations for a Zaehlpunkt, or [] if none."""
        if customer_id is None or zaehlpunkt is None:
            resolved_cid, resolved_zp, _ = self.get_zaehlpunkt(zaehlpunkt)
            customer_id = customer_id or resolved_cid
            zaehlpunkt = zaehlpunkt or resolved_zp
        try:
            result = self._call_api(
                f"user/zaehlpunkte/{customer_id}/{zaehlpunkt}/energiegemeinschaften",
                const.API_URL_ALT,
            )
        except SmartmeterQueryError as exc:
            if exc.code == 404:
                return []
            raise
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            return [result]
        return []

    def bewegungsdaten(
        self,
        zaehlpunktnummer: str = None,
        date_from: date = None,
        date_until: date = None,
        valuetype: const.ValueType = const.ValueType.QUARTER_HOUR,
        aggregat: str = None,
        rolle: str = None,
        eg_id: str = None,
    ):
        """
        Query historical data in a batch
        If no arguments are given, a span of three year is queried (same day as today but from current year - 3).
        If date_from is not given but date_until, again a three year span is assumed.
        """
        customer_id, zaehlpunkt, anlagetype = self.get_zaehlpunkt(zaehlpunktnummer)

        if rolle is None:
            if anlagetype == const.AnlagenType.FEEDING:
                if valuetype == const.ValueType.DAY:
                    rolle = const.RoleType.DAILY_FEEDING.value
                else:
                    rolle = const.RoleType.QUARTER_HOURLY_FEEDING.value
            else:
                if valuetype == const.ValueType.DAY:
                    rolle = const.RoleType.DAILY_CONSUMING.value
                else:
                    rolle = const.RoleType.QUARTER_HOURLY_CONSUMING.value

        if date_until is None:
            date_until = date.today()
        else:
            date_until = self._to_utc(date_until)

        if date_from is None:
            date_from = date_until - relativedelta(years=3)
        else:
            date_from = self._to_utc(date_from)

        query = {
            "geschaeftspartner": customer_id,
            "zaehlpunktnummer": zaehlpunkt,
            "rolle": rolle,
            "zeitpunktVon": date_from.strftime("%Y-%m-%dT%H:%M:00.000Z"), # we catch up from the exact date of the last import to compensate for time shift
            "zeitpunktBis": date_until.strftime("%Y-%m-%dT23:59:59.999Z"),
            "aggregat": aggregat or "NONE",
            "wandler": "false"
        }
        if eg_id:
            query["egId"] = eg_id

        extra = {
            # For this API Call, requesting json is important!
            "Accept": "application/json"
        }

        data = self._call_api(
            f"user/messwerte/bewegungsdaten",
            base_url=const.API_URL_ALT,
            query=query,
            extra_headers=extra,
        )
        if not isinstance(data, dict) or "descriptor" not in data or not isinstance(data["descriptor"], dict):
            response = json.dumps(data)
            if isinstance(data, dict) and "Exception" in data:
                raise SmartmeterQueryError(
                    f"Cannot access bewegungsdaten: {data['Exception']}",
                    error_response=response,
                )
            raise SmartmeterQueryError(
                f"Returned bewegungsdaten response has unexpected format: {response[:500]}",
                error_response=response,
            )
        if data["descriptor"].get("zaehlpunktnummer") != zaehlpunkt:
            raise SmartmeterQueryError("Returned data does not match given zaehlpunkt!")
        return data
