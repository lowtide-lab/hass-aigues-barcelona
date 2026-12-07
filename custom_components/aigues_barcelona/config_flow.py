"""Config flow for integration."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_TOKEN
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .api import AiguesApiClient
from .auth import LoginFailed
from .auth import TooSoon
from .auth import async_login
from .auth import can_log_in_unattended
from .browserless import ChallengeUnsolved
from .browserless import ServiceUnavailable
from .const import API_ERROR_TOKEN_REVOKED
from .const import CONF_API_KEY
from .const import CONF_CONTRACT
from .const import CONF_MINTER_URL
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

ACCOUNT_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
        # A local reCAPTCHA minter (e.g. http://192.168.1.65:8096), or a
        # Browserless key. With neither, the token has to be pasted by hand every
        # hour, which is how this integration worked before.
        vol.Optional(CONF_MINTER_URL): cv.string,
        vol.Optional(CONF_API_KEY): cv.string,
    }
)
TOKEN_SCHEMA = vol.Schema({vol.Required(CONF_TOKEN): cv.string})
REAUTH_SCHEMA = vol.Schema({vol.Required(CONF_PASSWORD): cv.string})


def redacted(data) -> dict:
    """A copy of a config dict with the secrets replaced by a marker.

    These end up in the log at debug level, which is exactly what
    someone turns on before pasting the output into an issue.
    """
    if not isinstance(data, Mapping):
        return data
    secret = (CONF_PASSWORD, CONF_TOKEN, CONF_API_KEY)
    return {k: ("***" if k in secret and v else v) for k, v in data.items()}


def check_valid_nif(username: str) -> bool:
    """Quick check for NIF/DNI/NIE and return if valid."""

    if len(username) != 9:
        return False

    # DNI 12341234D
    if username[0:8].isnumeric() and not username[-1].isnumeric():
        return True

    # NIF X2341234H
    if (
        username[0].upper() in ["X", "Y", "Z"]
        and username[1:8].isnumeric()
        and not username[-1].isnumeric()
    ):
        return True

    return False


async def validate_credentials(
    hass: HomeAssistant, data: dict[str, Any]
) -> dict[str, Any]:
    username = data[CONF_USERNAME]
    password = data[CONF_PASSWORD]
    token = data.get(CONF_TOKEN)

    if not check_valid_nif(username):
        raise InvalidUsername

    api = AiguesApiClient(username, password)

    if not token:
        if not can_log_in_unattended(data):
            raise RecaptchaAppeared
        _LOGGER.info("Attempting to login")
        try:
            token = await async_login(hass, data, force=True)
        except ServiceUnavailable as err:
            _LOGGER.warning("reCAPTCHA service unavailable: %s", err)
            raise CaptchaServiceFailed(str(err)) from err
        except ChallengeUnsolved as err:
            _LOGGER.warning("Challenge not solved: %s", err)
            raise ChallengeLost(str(err)) from err
        except TooSoon as err:
            _LOGGER.warning("Login paced out: %s", err)
            raise WaitingItOut(str(err)) from err
        except LoginFailed as err:
            _LOGGER.warning("Login refused: %s", err)
            raise InvalidAuth from err
        _LOGGER.info("Login succeeded!")

    api.set_token(token)

    try:
        contracts = await hass.async_add_executor_job(api.contracts, username)

        available_contracts = [x["contractDetail"]["contractNumber"] for x in contracts]
        return {CONF_CONTRACT: available_contracts, CONF_TOKEN: token}

    except Exception:
        _LOGGER.debug("Contracts call failed, last response: %s", api.last_response)
        if not api.last_response:
            return False

        if (
            isinstance(api.last_response, dict)
            and api.last_response.get("path") == "recaptchaClientResponse"
        ):
            raise RecaptchaAppeared

        if (
            isinstance(api.last_response, str)
            and api.last_response == API_ERROR_TOKEN_REVOKED
        ):
            raise TokenExpired

        return False


class AiguesBarcelonaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self) -> None:
        self.stored_input: dict[str, Any] = {}

    async def async_step_token(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Return to user step with stored input (previous user creds) and the
        current provided token."""
        if self.source == config_entries.SOURCE_REAUTH:
            return await self.async_step_reauth_confirm(user_input)
        return await self.async_step_user({**self.stored_input, **(user_input or {})})

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """The site refused the stored password, or no token can be had."""
        self.stored_input = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the password again (or, without a minter, for a token)."""
        schema = (
            REAUTH_SCHEMA if can_log_in_unattended(self.stored_input) else TOKEN_SCHEMA
        )
        if not user_input:
            return self.async_show_form(step_id="reauth_confirm", data_schema=schema)

        errors = {}
        data = {**self.stored_input, **user_input}
        if CONF_PASSWORD in user_input:
            # A new password means a fresh login, not the stale stored token.
            data.pop(CONF_TOKEN, None)
        try:
            info = await validate_credentials(self.hass, data)
            if not info:
                raise InvalidAuth
            if info[CONF_CONTRACT] != self.stored_input.get(CONF_CONTRACT):
                _LOGGER.error("Reauth failed, contract does not match stored one")
                raise InvalidAuth
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data={**data, **info}
            )
        except CaptchaServiceFailed:
            errors["base"] = "captcha_service"
        except ChallengeLost:
            errors["base"] = "captcha_unsolved"
        except (InvalidUsername, InvalidAuth, TokenExpired, RecaptchaAppeared):
            errors["base"] = "invalid_auth"

        return self.async_show_form(
            step_id="reauth_confirm", data_schema=schema, errors=errors
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle configuration step from UI."""
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=ACCOUNT_CONFIG_SCHEMA
            )

        errors = {}

        try:
            user_input = {k: v for k, v in user_input.items() if v not in ("", None)}
            self.stored_input = user_input
            await self.async_set_unique_id(user_input[CONF_USERNAME])
            self._abort_if_unique_id_configured()
            info = await validate_credentials(self.hass, user_input)
            _LOGGER.debug("Result is %s", redacted(info))
            if not info:
                raise InvalidAuth
            contracts = info[CONF_CONTRACT]
        except NotImplementedError:
            errors["base"] = "not_implemented"
        except TokenExpired:
            errors["base"] = "token_expired"
            return self.async_show_form(
                step_id="token", data_schema=TOKEN_SCHEMA, errors=errors
            )
        except CaptchaServiceFailed:
            errors["base"] = "captcha_service"
        except ChallengeLost:
            errors["base"] = "captcha_unsolved"
        except WaitingItOut:
            errors["base"] = "too_soon"
        except RecaptchaAppeared:
            # Ask for OAuth Token to login.
            return self.async_show_form(step_id="token", data_schema=TOKEN_SCHEMA)
        except InvalidUsername:
            errors["base"] = "invalid_auth"
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        else:
            _LOGGER.debug(
                "Creating entry with %s and contracts=%s", redacted(user_input), contracts
            )
            nif_oculto = user_input[CONF_USERNAME][-3:][0:2]

            return self.async_create_entry(
                title=f"Aigua ****{nif_oculto}", data={**user_input, **info}
            )

        return self.async_show_form(
            step_id="user", data_schema=ACCOUNT_CONFIG_SCHEMA, errors=errors
        )


class CaptchaServiceFailed(HomeAssistantError):
    """Error to indicate the minter or browser service was unreachable, or
    refused the request."""


class ChallengeLost(HomeAssistantError):
    """Error to indicate Google put up a challenge that was not solved."""


class WaitingItOut(HomeAssistantError):
    """Error to indicate a login was attempted too recently to try again."""


class RecaptchaAppeared(HomeAssistantError):
    """Error to indicate a Recaptcha appeared and requires an OAuth token
    issued."""


class TokenExpired(HomeAssistantError):
    """Error to indicate the OAuth token has expired."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate credentials are invalid."""


class InvalidUsername(HomeAssistantError):
    """Error to indicate invalid username."""
