"""Getting a token, and deciding when it is worth getting a new one.

A login costs something in two currencies: a reCAPTCHA solve, and a session on
the site that nobody ever closes. So the token in hand is used until it lapses,
the daily poll is the only routine login, and a failure that only waiting can
fix is left alone for a while rather than retried at every restart. The pacing
state is kept on disk, so restarting Home Assistant does not reset it.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import Mapping
from datetime import datetime
from functools import partial
from typing import Any

from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_TOKEN
from homeassistant.const import CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import AiguesApiClient
from .browserless import async_fetch_captcha_token
from .browserless import ChallengeUnsolved
from .browserless import ServiceUnavailable
from .const import AUTH_STATE
from .const import CONF_API_KEY
from .const import CONF_MINTER_URL
from .const import DOMAIN
from .const import LOGIN_BACKOFF
from .const import LOGIN_COOLDOWN
from .const import STORAGE_KEY
from .const import STORAGE_VERSION
from .const import TOKEN_REFRESH_MARGIN
from .minter import async_fetch_minter_token

_LOGGER = logging.getLogger(__name__)


class LoginFailed(HomeAssistantError):
    """The site would not hand back a token."""

    def __init__(self, message: str, bad_credentials: bool = False) -> None:
        super().__init__(message)
        self.bad_credentials = bad_credentials


class TooSoon(HomeAssistantError):
    """Another login was made recently, or one just failed."""


class NoUnattendedLogin(HomeAssistantError):
    """Neither a minter nor a browser service is configured."""


def _explain(error: str, last_response) -> tuple[str, bool]:
    """Turn whatever the site said into something worth reading in a log.

    The second value says whether the credentials themselves were refused.
    """
    blob = f"{error} {last_response}"
    if "MAX_SESSIONS" in blob:
        return (
            "The account has too many sessions open. Each login opens one that "
            "nobody closes; they time out after about an hour idle.",
            False,
        )
    if "LOGIN_ERROR" in blob or "incorrect" in blob.lower():
        return "The site rejected the username or the password", True
    return (error or str(last_response) or "the site refused the login")[:200], False


def token_expiry(token: str) -> float:
    """Return the `exp` claim of a JWT, or an hour out if it has none."""
    try:
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        return float(claims["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        _LOGGER.debug("Token carries no readable exp claim, assuming one hour")
        return time.time() + 3600


def token_needs_renewal(token: str) -> bool:
    """True when the token has expired, or is about to."""
    expires = dt_util.utc_from_timestamp(token_expiry(token))
    return dt_util.utcnow() + TOKEN_REFRESH_MARGIN >= expires


class _AuthState:
    """Last login and back-off, persisted across restarts."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.last_login: datetime | None = None
        self.blocked_until: datetime | None = None

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.last_login = dt_util.parse_datetime(data.get("last_login") or "")
        self.blocked_until = dt_util.parse_datetime(data.get("blocked_until") or "")

    async def async_save(self) -> None:
        await self._store.async_save(
            {
                "last_login": self.last_login.isoformat() if self.last_login else None,
                "blocked_until": (
                    self.blocked_until.isoformat() if self.blocked_until else None
                ),
            }
        )


async def _async_state(hass: HomeAssistant) -> _AuthState:
    domain_data = hass.data.setdefault(DOMAIN, {})
    state = domain_data.get(AUTH_STATE)
    if state is None:
        state = _AuthState(hass)
        await state.async_load()
        domain_data[AUTH_STATE] = state
    return state


def can_log_in_unattended(data: Mapping[str, Any]) -> bool:
    return bool(data.get(CONF_MINTER_URL) or data.get(CONF_API_KEY))


async def _async_captcha(hass: HomeAssistant, data: Mapping[str, Any]) -> str:
    session = async_get_clientsession(hass)
    if data.get(CONF_MINTER_URL):
        return await async_fetch_minter_token(session, data[CONF_MINTER_URL])
    if data.get(CONF_API_KEY):
        return await async_fetch_captcha_token(session, data[CONF_API_KEY])
    raise NoUnattendedLogin("No minter URL or browser service key is configured")


async def async_login(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    *,
    force: bool = False,
    scheduled: bool = False,
) -> str:
    """Get a reCAPTCHA token from the minter (or Browserless), then log in from here.

    The credentials go straight to the site from this machine. Only the
    reCAPTCHA token is made elsewhere, and it carries nothing about the account.

    `force` is for someone sitting in front of a dialog or calling a service.
    `scheduled` is the daily poll and its retry: they skip the cooldown, which
    exists to stop restarts from adding logins, but still respect a back-off
    after a failure.
    """
    state = await _async_state(hass)
    now = dt_util.utcnow()

    if not force:
        if state.blocked_until and now < state.blocked_until:
            raise TooSoon(
                f"Not logging in again until {state.blocked_until:%Y-%m-%d %H:%M} UTC"
            )
        if (
            not scheduled
            and state.last_login
            and now - state.last_login < LOGIN_COOLDOWN
        ):
            raise TooSoon(
                f"Last login was {(now - state.last_login).total_seconds() / 3600:.1f} "
                "hours ago; waiting for the daily poll"
            )

    try:
        captcha = await _async_captcha(hass, data)
    except (ServiceUnavailable, ChallengeUnsolved):
        state.blocked_until = now + LOGIN_BACKOFF
        await state.async_save()
        raise

    username, password = data[CONF_USERNAME], data[CONF_PASSWORD]
    client = AiguesApiClient(username, password)
    try:
        token = await hass.async_add_executor_job(
            partial(client.login, username, password, captcha)
        )
        error = ""
    except Exception as err:  # noqa: BLE001 - the client raises bare ones by status
        token, error = None, str(err)

    # A login attempt that reached the site counts, whatever it answered.
    state.last_login = now
    if not token:
        message, bad_credentials = _explain(error, client.last_response)
        state.blocked_until = now + LOGIN_BACKOFF
        await state.async_save()
        raise LoginFailed(message, bad_credentials)

    state.blocked_until = None
    await state.async_save()
    _LOGGER.info(
        "Logged in, token valid until %s",
        dt_util.utc_from_timestamp(token_expiry(token)),
    )
    return token


async def async_renew_token(
    hass: HomeAssistant, entry, *, force: bool = False, scheduled: bool = False
) -> str:
    """Return a token to use, logging in only when the stored one is spent.

    Raises LoginFailed, TooSoon, NoUnattendedLogin, ServiceUnavailable or
    ChallengeUnsolved when none can be had; the caller decides which of those
    need the user.
    """
    token = entry.data.get(CONF_TOKEN)
    if token and not token_needs_renewal(token):
        return token

    token = await async_login(hass, entry.data, force=force, scheduled=scheduled)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_TOKEN: token}
    )
    return token
