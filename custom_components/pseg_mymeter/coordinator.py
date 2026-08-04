"""Polling and session management for PSE&G MySmartEnergy.

The shape here is opower's, for the same reason: the data is one to two
days delayed, so there is nothing live to represent. Each poll pulls
recent reads and files them as external statistics; the entities exist to
report on the *health* of that pipeline, not on energy values.

Session handling is the part with teeth. PSE&G's Okta org challenges MFA
on every login, so a poll that has to log in cannot complete unattended.
The strategy is therefore: hold one long-lived in-memory cookie jar,
persist it across restarts, and let the *poll itself* discover a dead
session -- the portal bounces authenticated requests to a login page,
which `pymymeter` raises as `SessionExpired` -- then hand off to Home
Assistant's reauth flow rather than failing forever in the background.

There is deliberately no pre-poll liveness probe. It could not prove the
session would survive the request behind it, so the data path had to
detect the bounce anyway; and the login it guarded always costs an SMS
against this org, spending a text message to learn something reauth is
about to ask the user for. An empty cookie jar is the one case where a
login is the only move available.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import aiohttp

from homeassistant.components.recorder import get_instance
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_COOKIES,
    CONF_DATA_INTERVAL,
    CONF_IMPORT_COST,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    CONF_USERNAME,
    DATA_INTERVAL_DAILY,
    DATA_INTERVAL_HOURLY,
    DEFAULT_DATA_INTERVAL,
    DEFAULT_IMPORT_COST,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SERVICES,
    DOMAIN,
    INCREMENTAL_LOOKBACK_DAYS,
    INITIAL_LOOKBACK_DAYS,
    INITIAL_LOOKBACK_DAYS_BY_INTERVAL,
    LEGACY_DATA_INTERVAL,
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
    SessionExpired,
    TokenErrorException,
)
from .state import ImportStateStore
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

# Only these two. Sub-hourly reads would be re-aggregated into the same
# hourly buckets, and anything coarser than daily is what the spacing
# guard exists to refuse -- see `const.CONF_DATA_INTERVAL`.
USAGE_INTERVALS: dict[str, UsageInterval] = {
    DATA_INTERVAL_HOURLY: UsageInterval.HOUR,
    DATA_INTERVAL_DAILY: UsageInterval.DAY,
}


def resolve_data_interval(value: object) -> str:
    """Normalize the stored option to one of the two supported values."""
    if isinstance(value, str) and value in USAGE_INTERVALS:
        return value
    return DEFAULT_DATA_INTERVAL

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
    # Statistic ids wiped and rewritten by a resolution change on this
    # poll. Empty on every ordinary poll.
    rebuilt_statistic_ids: list[str] = field(default_factory=list)


@dataclass
class PsegData:
    """Everything the entities report on."""

    last_successful_sync: datetime | None = None
    services: dict[str, ServiceState] = field(default_factory=dict)
    data_interval: str = DEFAULT_DATA_INTERVAL
    # Carried over from the previous poll so `latest_data_point` cannot
    # go blank. See the property.
    previous_latest_data_point: datetime | None = None

    @property
    def latest_data_point(self) -> datetime | None:
        """Newest imported data point across all services.

        **Sticky.** A poll where every service came back empty -- a
        broken ChartData payload, a portal outage -- falls back to the
        last value that was known rather than reporting `None`. The
        recommended alarm on this entity is the *age* of the timestamp,
        and an entity that goes `unknown` the moment the pipeline breaks
        is an alarm that can never fire: `unknown` has no age.
        """
        points = [
            state.latest_data_point
            for state in self.services.values()
            if state.latest_data_point
        ]
        return max(points) if points else self.previous_latest_data_point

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
        self.data_interval: str = resolve_data_interval(
            entry.options.get(CONF_DATA_INTERVAL)
        )
        # Set by `async_load_import_state()` when the stored statistics
        # were built at a different resolution than the one now
        # configured. It survives failed polls on purpose: a rebuild that
        # never ran must not be forgotten.
        self._pending_rebuild = False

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
            usage_interval=USAGE_INTERVALS[self.data_interval],
            host=PSEG_HOST,
            auth=OktaSamlAuth(
                okta_host=OKTA_HOST, saml_signin_path=SAML_SIGNIN_PATH
            ),
            # No cookie_file: that path does blocking file I/O and its
            # on-disk format differs between aiohttp 3.13 and 3.14. See
            # cookies.py.
            variant=PortalVariant.PSEG,
        )
        account_key = entry.unique_id or entry.entry_id
        self._cookie_store = CookieStore(hass, account_key)
        self._state_store = ImportStateStore(hass, account_key)
        self._last_successful_sync: datetime | None = None
        # Last offered series set per service, so the (meter-number
        # bearing) list is logged at INFO on change and DEBUG otherwise.
        self._logged_series: dict[str, list[str]] = {}
        # Newest data point per service, restored by
        # `async_load_import_state()`. See `_window()`.
        self._restored_latest: dict[str, datetime] = {}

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

    async def async_load_import_state(self) -> None:
        """Decide whether the stored statistics need rebuilding.

        The comparison is against the resolution the *recorder's rows*
        were written at, not against the previous option value, because
        that is the thing that would end up half coarse and half fine.

        A missing record means 0.2.x, which imported daily
        unconditionally -- so an upgrade to the hourly default is
        correctly seen as a change. On a fresh install the rebuild then
        finds nothing stored to clear and quietly behaves as a first
        import (see `_async_clear_owned_statistics`).
        """
        # Restored before anything else can consult it: a fresh
        # coordinator has `self.data is None`, so without this every
        # restart and every reload asks the portal for a full year of
        # hourly reads in order to write zero rows.
        self._restored_latest = await self._state_store.async_load_latest_points()

        stored = await self._state_store.async_load_data_interval()
        previous = resolve_data_interval(stored or LEGACY_DATA_INTERVAL)
        self._pending_rebuild = previous != self.data_interval
        if self._pending_rebuild:
            _LOGGER.info(
                "PSE&G data resolution changed from %s to %s; the affected "
                "statistics will be cleared and re-imported over the last "
                "%s days",
                previous,
                self.data_interval,
                self._initial_lookback_days(),
            )

    def _initial_lookback_days(self) -> int:
        """First-run / post-rebuild window for the current resolution."""
        return INITIAL_LOOKBACK_DAYS_BY_INTERVAL.get(
            self.data_interval, INITIAL_LOOKBACK_DAYS
        )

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

    @callback
    def _async_reauth_in_progress(self) -> bool:
        """Is the user already being asked to re-authenticate this entry?"""
        return any(
            flow["context"].get("entry_id") == self.config_entry.entry_id
            for flow in self.hass.config_entries.flow.async_progress_by_handler(
                DOMAIN,
                include_uninitialized=True,
                match_context={"source": SOURCE_REAUTH},
            )
        )

    async def _async_ensure_session(self) -> None:
        """Log in only when there is no session to try at all.

        There is deliberately **no liveness probe** here. A probe cannot
        prove the session will survive the pull behind it, so the pull
        has to detect a dead session anyway (`SessionExpired`, mapped to
        reauth in `_async_poll_service`); with that in place a probe is
        one wasted HTTP request out of every poll's seven, and its only
        other effect was harmful. Against this org `async_login()` always
        sends an SMS and then raises `MfaRequired`, so probing-then-
        logging-in spent a text message to learn something reauth is
        about to ask the user for -- and the code in that text is
        invalidated by the one reauth itself sends.

        An empty jar is different: there is nothing to try, so a login is
        the only move available.
        """
        if len(self._session.cookie_jar):
            return

        if self._async_reauth_in_progress():
            # A second SMS invalidates the code already in the user's hand,
            # which is the unwinnable loop `config_flow` is written to avoid.
            #
            # NOTE this guard does NOT cover pressing "Reload" on a failed
            # entry, which is the most likely way to hit that loop.
            # `ConfigEntries.async_reload()` calls `_abort_reauth_flows()`
            # *before* unloading, so by the time we run there is no flow in
            # progress to detect, the jar is empty (a login that raised
            # MfaRequired stores no cookies), and we log in again — sending
            # SMS #2 and attaching it to a flow the user no longer has open.
            # Verified against core 2026.2.3. Fixing it needs the reload path
            # itself to carry "a reauth was pending" across the abort.
            raise ConfigEntryAuthFailed("re-authentication is already pending")

        _LOGGER.info("No stored PSE&G session; logging in")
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

        rebuilding = self._pending_rebuild
        data = PsegData(
            last_successful_sync=self._last_successful_sync,
            data_interval=self.data_interval,
            previous_latest_data_point=(
                self.data.latest_data_point if self.data else None
            ),
        )
        for service in self.services:
            data.services[service] = await self._async_poll_service(service)

        if rebuilding:
            # Cleared only after a *complete* cycle: a poll that raised
            # UpdateFailed never gets here, so an interrupted rebuild is
            # retried on the next poll rather than silently dropped. A
            # service that was skipped (monthly-only gas) had nothing
            # stored to rebuild in the first place, so it does not hold
            # the flag open forever.
            #
            # And it is cleared only once the rows are actually DURABLE.
            # `async_add_external_statistics` merely queues; a rebuild
            # writes ~17k rows, and recording "the statistics are hourly
            # now" while they are still in the queue means a kill in that
            # window leaves a truncated series that never rebuilds again.
            await get_instance(self.hass).async_block_till_done()
            self._pending_rebuild = False
            await self._state_store.async_save_data_interval(self.data_interval)

        await self._async_persist_latest_points(data)

        if any(state.status == STATUS_OK for state in data.services.values()):
            # Only a poll that actually got data from at least one
            # service counts as a successful sync. Advancing this on a
            # poll where every service errored would make the age of this
            # timestamp -- the recommended staleness alarm -- permanently
            # unable to fire.
            self._last_successful_sync = dt_util.utcnow()
        data.last_successful_sync = self._last_successful_sync
        await self.async_save_cookies()
        return data

    async def _async_persist_latest_points(self, data: PsegData) -> None:
        """Remember what has been imported, so a restart stays incremental.

        Written only on change, because this runs on every poll and the
        steady state is "nothing new". A service that returned nothing on
        this poll keeps its previous value rather than being dropped --
        forgetting it would put the next restart back on the full window.
        """
        latest = dict(self._restored_latest)
        latest.update(
            {
                service: state.latest_data_point
                for service, state in data.services.items()
                if state.latest_data_point is not None
            }
        )
        if latest == self._restored_latest:
            return
        self._restored_latest = latest
        await self._state_store.async_save_latest_points(latest)

    def _window(self, service: str) -> tuple[datetime, datetime]:
        """Pick the query window for a service.

        Naive local datetimes on purpose: the portal thinks in local wall
        time, and the window is padded on both ends so that an off-by-one
        interpretation of the bounds cannot drop points.

        A pending rebuild forces the full window regardless of what has
        been imported before: the whole point is to replace the old
        history, and an incremental window would replace a year of daily
        points with a fortnight of hourly ones.

        "Has this service ever imported anything" comes from the previous
        poll when there was one, and otherwise from the persisted
        record -- a fresh coordinator has `self.data is None`, and
        treating that as "never imported" made every restart re-fetch a
        year. The overlap in the incremental window is deliberate and is
        NOT what this changes: the portal revises recent reads, and the
        import skips anything at or before the last stored point anyway.
        """
        now = dt_util.now().replace(tzinfo=None)
        previous = self.data.services.get(service) if self.data else None
        seen_before = (
            previous.latest_data_point
            if previous is not None
            else self._restored_latest.get(service)
        )
        incremental = not self._pending_rebuild and seen_before is not None
        lookback = (
            INCREMENTAL_LOOKBACK_DAYS if incremental else self._initial_lookback_days()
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
        except SessionExpired as err:
            # The session died mid-poll. Without this the chart POST runs
            # against a logged-out session, fails as a generic parse
            # error, and reauth is never started -- so nothing recovers
            # and, with sticky health signals, nothing alarms either.
            raise ConfigEntryAuthFailed(
                f"The PSE&G session expired during the {service} poll: {err}"
            ) from err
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
                    start_date=start, end_date=end
                )
            except SessionExpired as err:
                raise ConfigEntryAuthFailed(
                    f"The PSE&G session expired during the {service} cost poll: {err}"
                ) from err
            except DataException as err:
                _LOGGER.debug("No %s cost data returned: %s", service, err)
            except (
                aiohttp.ClientError,
                TimeoutError,
                TokenErrorException,
                ValueError,
            ) as err:
                # Cost is a bonus series; never let it take usage down
                # with it, because usage is the one feeding the Energy
                # dashboard. Raising `UpdateFailed` here would discard the
                # usage reads already fetched -- the whole poll, and the
                # SMS-free session it rode in on, thrown away over the
                # optional half of it.
                _LOGGER.warning("Fetching %s cost failed: %s", service, err)

        outcome: ImportOutcome = await async_import_service(
            self.hass,
            service=service,
            meter=state.meter,
            usage_reads=usage_reads,
            cost_reads=cost_reads,
            rebuild=self._pending_rebuild,
        )
        state.statistic_ids = outcome.statistic_ids
        state.imported = outcome.imported
        state.latest_data_point = outcome.latest
        state.rebuilt_statistic_ids = outcome.rebuilt
        if outcome.ok:
            state.status = STATUS_OK
            if outcome.rebuilt:
                # Surfaced on the diagnostic sensors: a poll that wiped
                # and rewrote a year of statistics should never look like
                # an ordinary one in the UI.
                state.reason = (
                    f"data resolution changed to {self.data_interval}; cleared "
                    f"{', '.join(outcome.rebuilt)} and re-imported "
                    f"{outcome.imported} point(s)"
                )
        else:
            state.status = STATUS_SKIPPED
            state.reason = outcome.reason
        return state

    def _record_series(self, state: ServiceState) -> None:
        """Record and log the series the portal offered for this service.

        A net-metered solar account can expose delivered/received/netted
        series, and if the selection rule ever picks the wrong one this
        list is the only evidence -- so it is always recorded, and it is
        always on the diagnostic sensors.

        It is logged at INFO only when the offered set *changes*, which
        is the event worth seeing. Series names carry the meter number,
        so logging them at INFO on every poll wrote an account
        identifier into the log twice a day forever for no new
        information.
        """
        state.series_names = list(self._meter.last_series_names)
        state.selected_series = self._meter.last_selected_series
        if not state.series_names:
            return
        changed = self._logged_series.get(state.service) != state.series_names
        self._logged_series[state.service] = list(state.series_names)
        _LOGGER.log(
            logging.INFO if changed else logging.DEBUG,
            "%s series offered by the portal: %s (selected: %s)",
            state.service,
            ", ".join(state.series_names),
            state.selected_series or "none",
        )
