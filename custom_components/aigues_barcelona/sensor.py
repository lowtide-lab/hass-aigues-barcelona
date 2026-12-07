"""Platform for sensor integration."""

from __future__ import annotations

import logging
from datetime import datetime
from datetime import timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.models import StatisticMetaData
from homeassistant.components.recorder.statistics import async_add_external_statistics
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.components.sensor import RestoreSensor
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import CONF_PASSWORD
from homeassistant.const import CONF_STATE
from homeassistant.const import CONF_TOKEN
from homeassistant.const import CONF_USERNAME
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.const import UnitOfVolume
from homeassistant.core import CoreState
from homeassistant.core import HassJob
from homeassistant.core import HomeAssistant
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import VolumeConverter

from .api import AiguesApiClient
from .auth import LoginFailed
from .auth import NoUnattendedLogin
from .auth import TooSoon
from .auth import async_renew_token
from .browserless import ChallengeUnsolved
from .browserless import ServiceUnavailable
from .const import API_ERROR_TOKEN_REVOKED
from .const import ATTR_LAST_MEASURE
from .const import ATTR_LAST_POLL
from .const import CONF_CONTRACT
from .const import CONF_VALUE
from .const import DOMAIN
from .const import RETRY_DELAY
from .const import UPDATE_TIME

_LOGGER = logging.getLogger(__name__)

# How the poll in progress was started; decides how hard it may try to log in.
MODE_STARTUP = "startup"  # restarts, reloads: only while within pacing
MODE_SCHEDULED = "scheduled"  # the daily poll and its single retry
MODE_FORCED = "forced"  # a person called the service


async def async_setup_entry(hass: HomeAssistant, config_entry, async_add_entities):
    """Set up one meter per contract, polled once a day at UPDATE_TIME."""
    hass.data.setdefault(DOMAIN, {})

    contadores = [
        ContadorAgua(ContratoAgua(hass, contract, config_entry))
        for contract in config_entry.data[CONF_CONTRACT]
    ]
    async_add_entities(contadores)

    async def async_scheduled(_now=None) -> None:
        for sensor in contadores:
            await sensor.coordinator.async_scheduled_refresh()

    config_entry.async_on_unload(
        async_track_time_change(
            hass,
            async_scheduled,
            hour=UPDATE_TIME.hour,
            minute=UPDATE_TIME.minute,
            second=0,
        )
    )

    async def async_first_refresh(_event=None) -> None:
        # Uses the stored token while it lasts; logs in only if the last login
        # was long enough ago (see LOGIN_COOLDOWN).
        for sensor in contadores:
            await sensor.coordinator.async_refresh()

    if hass.state is CoreState.running:
        config_entry.async_create_background_task(
            hass, async_first_refresh(), f"{DOMAIN} first refresh"
        )
    else:
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, async_first_refresh)

    return True


def _parse_time(value: str) -> datetime | None:
    parsed = dt_util.parse_datetime(value or "")
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.get_default_time_zone())
    return parsed


def clean_consumptions(consumptions: list[dict]) -> list[tuple[datetime, float]]:
    """Sorted (hour, meter reading) pairs, without the readings that cannot be right.

    The site sometimes reports an accumulated reading of 0, and a meter never
    runs backwards, so both are dropped rather than written as a huge step down
    and back up again.
    """
    points = []
    for metric in consumptions or []:
        when = _parse_time(metric.get("datetime"))
        value = metric.get("accumulatedConsumption")
        if when is None or value is None:
            continue
        points.append((when.replace(minute=0, second=0, microsecond=0), float(value)))
    points.sort(key=lambda p: p[0])

    kept: list[tuple[datetime, float]] = []
    for when, value in points:
        if value <= 0 or (kept and value < kept[-1][1]):
            continue
        if kept and kept[-1][0] == when:
            kept[-1] = (when, value)
        else:
            kept.append((when, value))
    return kept


class ContratoAgua(DataUpdateCoordinator):
    def __init__(self, hass: HomeAssistant, contract: str, entry) -> None:
        """Initialize the data handler."""
        self.entry = entry
        self.contract = contract.upper()
        self.id = contract.lower()
        self.statistic_id = f"{DOMAIN}:contador_{self.id}"

        self._data = hass.data[DOMAIN].setdefault(self.contract, {})
        self._data["coordinator"] = self

        self._api = AiguesApiClient(
            entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD], contract
        )
        self._mode = MODE_STARTUP
        self._retry_unsub = None
        self._offset: float | None = None  # meter reading minus statistics sum
        entry.async_on_unload(self._cancel_retry)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=self.id,
            update_interval=None,  # polled by async_scheduled_refresh instead
        )

    def __repr__(self):
        return f"<{self.__class__.__name__} {self.contract}>"

    @callback
    def _cancel_retry(self) -> None:
        if self._retry_unsub:
            self._retry_unsub()
            self._retry_unsub = None

    async def async_scheduled_refresh(self, retry: bool = False) -> None:
        """The daily poll. A failure is retried once, RETRY_DELAY later."""
        self._cancel_retry()
        self._mode = MODE_SCHEDULED
        try:
            await self.async_refresh()
        finally:
            self._mode = MODE_STARTUP
        if not self.last_update_success and not retry:
            _LOGGER.warning(
                "Daily poll failed, trying once more in %s", RETRY_DELAY
            )
            self._retry_unsub = async_call_later(
                self.hass, RETRY_DELAY, HassJob(self._async_retry, cancel_on_shutdown=True)
            )

    async def _async_retry(self, _now) -> None:
        self._retry_unsub = None
        await self.async_scheduled_refresh(retry=True)

    async def _async_token(self, force: bool = False) -> str | None:
        """A token good for the next hour, or None when it can wait for the daily poll."""
        force = force or self._mode == MODE_FORCED
        scheduled = self._mode == MODE_SCHEDULED
        try:
            return await async_renew_token(
                self.hass, self.entry, force=force, scheduled=scheduled
            )
        except TooSoon as err:
            if scheduled or force:
                raise UpdateFailed(str(err)) from err
            _LOGGER.debug("Not logging in now: %s", err)
            return None
        except LoginFailed as err:
            if err.bad_credentials:
                raise ConfigEntryAuthFailed(str(err)) from err
            raise UpdateFailed(f"Login failed: {err}") from err
        except NoUnattendedLogin as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (ServiceUnavailable, ChallengeUnsolved) as err:
            raise UpdateFailed(f"No reCAPTCHA token: {err}") from err

    async def _async_update_data(self) -> dict[str, Any] | None:
        _LOGGER.debug("Updating %s (%s)", self.contract, self._mode)
        token = await self._async_token()
        if token is None:
            return self.data
        self._api.set_token(token)

        now = dt_util.now()
        start = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        try:
            consumptions = await self.hass.async_add_executor_job(
                self._api.consumptions, start, now, self.contract
            )
        except Exception as exp:  # noqa: BLE001 - the client raises bare ones by status
            if API_ERROR_TOKEN_REVOKED in str(exp):
                # Drop it, so the next poll logs in instead of reusing it.
                data = {k: v for k, v in self.entry.data.items() if k != CONF_TOKEN}
                self.hass.config_entries.async_update_entry(self.entry, data=data)
            raise UpdateFailed(f"Could not read consumptions: {exp}") from exp

        points = clean_consumptions(consumptions)
        if not points:
            raise UpdateFailed("The site returned no usable readings")

        last = await self._async_last_statistic()
        if last is None:
            _LOGGER.info("No water statistics yet for %s, importing the last year", self.contract)
            await self._async_import_history(now - timedelta(days=365), start)
        elif last < start - timedelta(hours=1):
            _LOGGER.info("Filling the gap since %s for %s", last, self.contract)
            await self._async_import_history(last, start)

        self._async_import_statistics(points)

        latest_time, latest_value = points[-1]
        self._data[CONF_VALUE] = latest_value
        self._data[CONF_STATE] = latest_time.isoformat()
        self._data[ATTR_LAST_POLL] = now.isoformat()
        _LOGGER.info(
            "%s: %s readings, latest %s m³ at %s",
            self.contract,
            len(points),
            latest_value,
            latest_time,
        )
        return {CONF_VALUE: latest_value, CONF_STATE: latest_time}

    async def _async_last_statistic(self) -> datetime | None:
        """Start of the newest stored hour; also learns the reading-to-sum offset."""
        result = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, self.statistic_id, True, {"sum", "state"}
        )
        rows = result.get(self.statistic_id)
        if not rows:
            return None
        if rows[0].get("state") is not None and rows[0].get("sum") is not None:
            self._offset = round(rows[0]["state"] - rows[0]["sum"], 4)
        return dt_util.utc_from_timestamp(rows[0]["start"])

    async def _async_import_history(self, since: datetime, until: datetime) -> None:
        """Import hourly readings week by week, with the token already in hand."""
        current = since.replace(hour=0, minute=0, second=0, microsecond=0)
        while current < until:
            end = min(current + timedelta(days=7), until)
            try:
                consumptions = await self.hass.async_add_executor_job(
                    self._api.consumptions, current, end, self.contract
                )
            except Exception as exp:  # noqa: BLE001
                _LOGGER.warning("No history for %s to %s: %s", current.date(), end.date(), exp)
                consumptions = None
            points = clean_consumptions(consumptions)
            if points:
                self._async_import_statistics(points)
            current = end

    @callback
    def _async_import_statistics(self, points: list[tuple[datetime, float]]) -> None:
        metadata = StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"Aigües contador {self.id}",
            source=DOMAIN,
            statistic_id=self.statistic_id,
            unit_class=VolumeConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        )
        # The state is the meter reading. The sum starts at 0 with the first
        # imported reading: a sum equal to the reading would make the first
        # period's change the whole meter total (hundreds of m³ in one hour).
        if self._offset is None:
            self._offset = round(points[0][1], 4)
        stats = [
            StatisticData(
                start=when, state=round(value, 4), sum=round(value - self._offset, 4)
            )
            for when, value in points
        ]
        async_add_external_statistics(self.hass, metadata, stats)

    async def import_old_consumptions(self, days: int = 365) -> None:
        """Re-import history on request (service call); may log in."""
        token = await self._async_token(force=True)
        self._api.set_token(token)
        await self._async_last_statistic()  # keep the existing sum baseline
        now = dt_util.now()
        await self._async_import_history(now - timedelta(days=days), now)


class ContadorAgua(CoordinatorEntity[ContratoAgua], RestoreSensor):
    """The latest meter reading.

    It carries no state class on purpose: the reading arrives days late and
    once a day, so statistics compiled from this state would put a whole day's
    water into one hour. The hourly history lives in the external statistic
    aigues_barcelona:contador_<contract>, which is what the Energy dashboard
    should use.
    """

    def __init__(self, coordinator: ContratoAgua) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_name = f"Contador {coordinator.id}"
        self._attr_unique_id = coordinator.id
        self._attr_icon = "mdi:water-pump"
        self._attr_has_entity_name = True
        self._attr_should_poll = False
        self._attr_device_class = SensorDeviceClass.WATER
        self._attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
        self._restored_value = None
        self._restored_measure = None
        self._restored_poll = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_sensor_data()) is not None:
            self._restored_value = last.native_value
        if (state := await self.async_get_last_state()) is not None:
            self._restored_measure = state.attributes.get(ATTR_LAST_MEASURE)
            self._restored_poll = state.attributes.get(ATTR_LAST_POLL)

    @property
    def available(self) -> bool:
        # A failed poll does not make the last reading wrong.
        return True

    @property
    def native_value(self):
        value = self.coordinator._data.get(CONF_VALUE)
        return value if value is not None else self._restored_value

    @property
    def last_measurement(self):
        value = self.coordinator._data.get(CONF_STATE)
        if value:
            return _parse_time(value)
        if self._restored_measure:
            return _parse_time(str(self._restored_measure))
        return None

    @property
    def last_poll(self):
        """When readings were last fetched successfully (for staleness alerts)."""
        value = self.coordinator._data.get(ATTR_LAST_POLL) or self._restored_poll
        return _parse_time(str(value)) if value else None

    @property
    def extra_state_attributes(self):
        return {ATTR_LAST_MEASURE: self.last_measurement, ATTR_LAST_POLL: self.last_poll}
