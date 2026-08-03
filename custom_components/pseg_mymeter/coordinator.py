"""Polling and session management for PSE&G MySmartEnergy.

The shape here is opower's, for the same reason: the data is one to two
days delayed, so there is nothing live to represent. Each poll pulls
recent reads and files them as external statistics; the entities exist to
report on the *health* of that pipeline, not on energy values.

Session handling is the part with teeth. PSE&G's Okta org challenges MFA
on every login, so a poll that has to log in cannot complete unattended.
The strategy is therefore: hold one long-lived in-memory cookie jar,
persist it across restarts, probe it cheaply before each poll, and if it
is genuinely dead, hand off to Home Assistant's reauth flow rather than
failing forever in the background.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_COOKIES,
    CONF_IMPORT_COST,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    CONF_USERNAME,
    DEFAULT_IMPORT_COST,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SERVICES,
    DOMAIN,
    INCREMENTAL_LOOKBACK_DAYS,
    INITIAL_LOOKBACK_DAYS,
    OKTA_HOST,
    PSEG_HOST,
    QUERY_PADDING_DAYS,
    SAML_SIGNIN_PATH,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
    STATUS_ERROR,
    STATUS_NO_DATA,
    STATUS_OK,
    STATUS_SKIPPED,
)
from .cookies import CookieStore, deserialize_into_jar, serialize_jar
from .pymymeter import MyMeter, PortalVariant, ServiceType, UsageInterval
from .pymymeter.auth import OktaSamlAuth
from .pymymeter.exceptions import (
    DataException,
    InvalidAuth,
    MfaRequired,
    SamlError,
    TokenErrorException,
)
from .pymymeter.parsers import detect_auth_bounce
from .statistics_import import (
    ImportOutcome,
    async_import_service,
    extract_meter_number,
)

_LOGGER = logging.getLogger(__name__)

SERVICE_TYPES: dict[str, ServiceType] = {
    SERVICE_ELECTRIC: ServiceType.ELECTRIC,
    SERVICE_GAS: ServiceType.NATURAL_GAS,
}

type PsegMyMeterConfigEntry = ConfigEntry["PsegMyMeterCoordinator"]


@dataclass
class ServiceState:
    """Per-service outcome of the most recent poll."""

    service: str
    status: str
    reason: str | None = None
    meter: str | None = None
    unit: str | None = None
    series_names: list[str] = field(default_factory=list)
    selected_series: str | None = None
    statistic_ids: list[str] = field(default_factory=list)
    imported: int = 0
    latest_data_point: datetime | None = None


@dataclass
class PsegData:
    """Everything the entities report on."""

    last_successful_sync: datetime | None = None
    services: dict[str, ServiceState] = field(default_factory=dict)

    @property
    def latest_data_point(self) -> datetime | None:
        """Newest imported data point across all services."""
        points = [
            state.latest_data_point
            for state in self.services.values()
            if state.latest_data_point
        ]
        return max(points) if points else None

    @property
    def status(self) -> str:
        """Worst per-service status, as a single word."""
        statuses = {state.status for state in self.services.values()}
        for candidate in (STATUS_ERROR, STATUS_SKIPPED, STATUS_NO_DATA, STATUS_OK):
            if candidate in statuses:
                return candidate
        return STATUS_NO_DATA

    @property
    def reason(self) -> str | None:
        """Concatenated per-service reasons, or None when all is well."""
        reasons = [
            f"{state.service}: {state.reason}"
            for state in self.services.values()
            if state.reason
        ]
        return "; ".join(reasons) if reasons else None


class PsegMyMeterCoordinator(DataUpdateCoordinator[PsegData]):
    """Fetch portal reads and file them as long-term statistics."""

    config_entry: PsegMyMeterConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: PsegMyMeterConfigEntry
    ) -> None:
        """Initialize the coordinator and its private portal session."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(
                hours=float(
                    entry.options.get(
                        CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS
                    )
                )
            ),
        )
        self.services: list[str] = list(
            entry.options.get(CONF_SERVICES, DEFAULT_SERVICES)
        )
        self.import_cost: bool = bool(
            entry.options.get(CONF_IMPORT_COST, DEFAULT_IMPORT_COST)
        )

        # A PRIVATE cookie jar, not the shared session: PSE&G session
        # cookies must not be visible to every other integration.
        # quote_cookie=False is required for the portal's ASP.NET cookies.
        # async_create_clientsession detaches the session automatically
        # when the entry unloads.
        self._session = async_create_clientsession(
            hass, cookie_jar=aiohttp.CookieJar(quote_cookie=False)
        )
        self._meter = MyMeter(
            self._session,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            usage_interval=UsageInterval.DAY,
            host=PSEG_HOST,
            auth=OktaSamlAuth(
                okta_host=OKTA_HOST, saml_signin_path=SAML_SIGNIN_PATH
            ),
            # No cookie_file: that path does blocking file I/O and its
            # on-disk format differs between aiohttp 3.13 and 3.14. See
            # cookies.py.
            variant=PortalVariant.PSEG,
        )
        self._cookie_store = CookieStore(hass, entry.unique_id or entry.entry_id)
        self._last_successful_sync: datetime | None = None

        @callback
        def _keep_polling() -> None:
            """No-op listener.

            A coordinator with zero listeners arms its refresh timer once
            and then never reschedules, so it polls at startup and goes
            silent forever after -- the bug HA core hit in `opower`. The
            sensors normally supply a listener, but this makes the poll
            loop independent of whether any of them are enabled.
            """

        self.async_add_listener(_keep_polling)

    async def async_load_cookies(self) -> None:
        """Seed the jar from storage, falling back to the config entry.

        The config flow authenticates a real session; throwing it away
        and logging in again at setup would cost a second SMS within
        seconds of the first. Storage wins when both are present because
        it is written after every successful poll and after every reauth.
        """
        cookies = await self._cookie_store.async_load()
        source = "storage"
        if not cookies:
            cookies = self.config_entry.data.get(CONF_COOKIES) or []
            source = "config entry"
        if not cookies:
            _LOGGER.debug("No stored portal cookies; a full login will be needed")
            return
        restored = deserialize_into_jar(self._session.cookie_jar, cookies)
        _LOGGER.debug("Restored %s portal cookie(s) from %s", restored, source)

    async def async_save_cookies(self) -> None:
        """Persist the current jar so a restart does not cost an SMS."""
        await self._cookie_store.async_save(serialize_jar(self._session.cookie_jar))

    async def async_shutdown(self) -> None:
        """Persist cookies on the way out, then shut the coordinator down."""
        try:
            await self.async_save_cookies()
        except Exception:  # noqa: BLE001 - never block an unload
            _LOGGER.exception("Failed to persist portal cookies on unload")
        await super().async_shutdown()

    @callback
    def async_set_scan_interval(self, hours: float) -> None:
        """Re-arm the poll cadence in place.

        Assigning `update_interval` reschedules the existing refresh, so
        an interval change never tears the session down and therefore
        never triggers a fresh SMS.
        """
        self.update_interval = timedelta(hours=float(hours))
        _LOGGER.debug("Poll interval set to %s h", hours)

    async def _async_session_is_live(self) -> bool:
        """Cheap probe: does the stored session still reach the dashboard?

        Uses the library's own bounce detector, which is what proved the
        cookie-reuse behaviour live -- dead cookies redirect to
        /Home/Login or out to the Okta host and render the login form.
        """
        async with self._session.get(f"{PSEG_HOST}/Dashboard") as response:
            html = await response.text()
            url = str(response.url)
        return not detect_auth_bounce(html, url, okta_host=OKTA_HOST)

    async def _async_ensure_session(self) -> None:
        """Make sure the portal session is usable, or hand off to reauth."""
        try:
            if await self._async_session_is_live():
                return
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Cannot reach the PSE&G portal: {err}") from err

        _LOGGER.info("Stored PSE&G session is no longer valid; logging in again")
        try:
            await self._meter.async_login()
        except MfaRequired as err:
            # Unattended re-login is impossible against this org: the SMS
            # has already been sent and only the user can supply the
            # code. Reauth is the only honest response.
            raise ConfigEntryAuthFailed(
                "PSE&G sent a verification code; re-authentication is required"
            ) from err
        except InvalidAuth as err:
            raise ConfigEntryAuthFailed(f"PSE&G rejected the credentials: {err}") from err
        except (SamlError, TokenErrorException) as err:
            raise UpdateFailed(f"PSE&G login failed: {err}") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Cannot reach the PSE&G portal: {err}") from err
        await self.async_save_cookies()

    async def _async_update_data(self) -> PsegData:
        """Poll every enabled service and import its statistics."""
        await self._async_ensure_session()

        data = PsegData(last_successful_sync=self._last_successful_sync)
        for service in self.services:
            data.services[service] = await self._async_poll_service(service)

        self._last_successful_sync = dt_util.utcnow()
        data.last_successful_sync = self._last_successful_sync
        await self.async_save_cookies()
        return data

    def _window(self, service: str) -> tuple[datetime, datetime]:
        """Pick the query window for a service.

        Naive local datetimes on purpose: the portal thinks in local wall
        time, and the window is padded on both ends so that an off-by-one
        interpretation of the bounds cannot drop points.
        """
        now = dt_util.now().replace(tzinfo=None)
        previous = self.data.services.get(service) if self.data else None
        lookback = (
            INCREMENTAL_LOOKBACK_DAYS
            if previous is not None and previous.latest_data_point is not None
            else INITIAL_LOOKBACK_DAYS
        )
        start = now - timedelta(days=lookback + QUERY_PADDING_DAYS)
        end = now + timedelta(days=QUERY_PADDING_DAYS)
        return start, end

    async def _async_poll_service(self, service: str) -> ServiceState:
        """Fetch and import one service, failing soft on every empty case."""
        state = ServiceState(service=service, status=STATUS_NO_DATA)
        self._meter.select_service(SERVICE_TYPES[service])
        start, end = self._window(service)

        try:
            usage_reads = await self._meter.async_get_usage_reads(
                start_date=start, end_date=end
            )
        except DataException as err:
            # Empty is NOT an error: the one-to-two-day lag window and a
            # portal outage both produce it legitimately, and marking the
            # entities unavailable over it would cry wolf daily.
            state.reason = str(err)
            self._record_series(state)
            _LOGGER.debug("No %s data returned: %s", service, err)
            return state
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Fetching {service} data failed: {err}") from err
        except (TokenErrorException, ValueError) as err:
            state.status = STATUS_ERROR
            state.reason = f"unexpected response from the portal: {err}"
            _LOGGER.warning("Fetching %s data failed: %s", service, err)
            return state

        self._record_series(state)
        state.unit = usage_reads[0].unit_of_measurement if usage_reads else None
        state.meter = extract_meter_number(state.selected_series)

        cost_reads: list[Any] | None = None
        if self.import_cost:
            try:
                cost_reads = await self._meter.async_get_cost_reads(
                    start_state=start, end_date=end
                )
            except DataException as err:
                _LOGGER.debug("No %s cost data returned: %s", service, err)
            except (aiohttp.ClientError, TimeoutError) as err:
                raise UpdateFailed(f"Fetching {service} cost failed: {err}") from err
            except (TokenErrorException, ValueError) as err:
                # Cost is a bonus series; never let it take usage down
                # with it, because usage is the one feeding the Energy
                # dashboard.
                _LOGGER.warning("Fetching %s cost failed: %s", service, err)

        outcome: ImportOutcome = await async_import_service(
            self.hass,
            service=service,
            meter=state.meter,
            usage_reads=usage_reads,
            cost_reads=cost_reads,
        )
        state.statistic_ids = outcome.statistic_ids
        state.imported = outcome.imported
        state.latest_data_point = outcome.latest
        if outcome.ok:
            state.status = STATUS_OK
        else:
            state.status = STATUS_SKIPPED
            state.reason = outcome.reason
        return state

    def _record_series(self, state: ServiceState) -> None:
        """Record and log the series the portal offered for this service.

        Logged every poll on purpose: a net-metered solar account can
        expose delivered/received/netted series, and if the selection
        rule ever picks the wrong one the only evidence is this list.
        """
        state.series_names = list(self._meter.last_series_names)
        state.selected_series = self._meter.last_selected_series
        if state.series_names:
            _LOGGER.info(
                "%s series offered by the portal: %s (selected: %s)",
                state.service,
                ", ".join(state.series_names),
                state.selected_series or "none",
            )
