"""Get a reCAPTCHA token from a minter on the local network.

The minter is a small service with a real browser (for example the
aigues-minter container) that answers POST /token with
{"token": "..."}. It only ever sees the request for a token: the login
itself is made from Home Assistant, so the credentials stay here.
"""

from __future__ import annotations

import logging

from aiohttp import ClientError
from aiohttp import ClientTimeout

from .browserless import ChallengeUnsolved
from .browserless import ServiceUnavailable

_LOGGER = logging.getLogger(__name__)


async def async_fetch_minter_token(session, url: str) -> str:
    """Return a fresh reCAPTCHA token from the minter at `url`."""
    endpoint = url.rstrip("/") + "/token"
    try:
        response = await session.post(endpoint, timeout=ClientTimeout(total=240))
        try:
            body = await response.json(content_type=None)
        except ValueError:
            body = {}
    except (ClientError, TimeoutError) as err:
        raise ServiceUnavailable(f"Could not reach the minter at {url}: {err}") from err

    if response.status == 200 and body.get("token"):
        _LOGGER.debug(
            "reCAPTCHA token from the minter (silent: %s, audio rounds: %s, %s ms)",
            body.get("silent"),
            body.get("audio_rounds"),
            body.get("ms"),
        )
        return body["token"]
    if response.status == 503:
        raise ChallengeUnsolved(f"The minter got no token: {body.get('error')}")
    raise ServiceUnavailable(
        f"The minter answered {response.status}: {str(body.get('error') or body)[:120]}"
    )
