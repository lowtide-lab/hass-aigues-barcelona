import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def _coordinators(hass: HomeAssistant) -> list:
    return [
        value["coordinator"]
        for value in hass.data.get(DOMAIN, {}).values()
        if isinstance(value, dict) and value.get("coordinator")
    ]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    if hass.services.has_service(DOMAIN, "reset_and_refresh_data"):
        return True

    async def handle_reset_and_refresh_data(call: ServiceCall) -> None:
        coordinators = _coordinators(hass)
        if not coordinators:
            _LOGGER.error("No contracts available")
            return
        for coordinator in coordinators:
            _LOGGER.warning("Re-importing the last year for %s", coordinator.contract)
            await fetch_historic_data(hass, coordinator)

    hass.services.async_register(
        DOMAIN, "reset_and_refresh_data", handle_reset_and_refresh_data
    )
    return True


async def fetch_historic_data(hass: HomeAssistant, coordinator) -> None:
    await coordinator.import_old_consumptions(days=365)
