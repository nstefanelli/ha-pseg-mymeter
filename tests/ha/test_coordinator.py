"""Entry lifecycle, session reuse, polling and the diagnostic sensors."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.pseg_mymeter.const import (
    CONF_DATA_INTERVAL,
    CONF_IMPORT_COST,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    DATA_INTERVAL_DAILY,
    DATA_INTERVAL_HOURLY,
    DOMAIN,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
    STATUS_ERROR,
    STATUS_NO_DATA,
    STATUS_OK,
    STATUS_SKIPPED,
)
from custom_components.pseg_mymeter.cookies import CookieStore
from custom_components.pseg_mymeter.pymymeter.const import UsageInterval
from custom_components.pseg_mymeter.state import ImportStateStore

from .conftest import UNIQUE_ID, make_entry, setup_entry
from .portal import FakePortal

ELECTRIC_ID = "pseg_mymeter:electric_000000012345_consumption"


def daily_options(**overrides) -> dict:
    """Options pinned to the pre-0.3.0 behaviour (daily reads)."""
    return {
        CONF_SCAN_INTERVAL_HOURS: 12,
        CONF_SERVICES: [SERVICE_ELECTRIC],
        CONF_IMPORT_COST: False,
        CONF_DATA_INTERVAL: DATA_INTERVAL_DAILY,
        **overrides,
    }


async def stored_starts(hass: HomeAssistant, statistic_id: str) -> list[datetime]:
    """UTC start of every stored point for a statistic, oldest first."""
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return [
        dt_util.utc_from_timestamp(row["start"])
        for row in stats.get(statistic_id, [])
    ]

STORED_COOKIE = [
    {
        "name": "MyMeterSession",
        "value": "restored-value",
        "domain": "mysmartenergy.nj.pseg.com",
        "path": "/",
    }
]


class TestSetup:
    """Setup must reuse the session it was handed, not buy a new one."""

    async def test_stored_cookies_avoid_a_login(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The whole reason cookies are persisted: no SMS on restart."""
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.state is ConfigEntryState.LOADED
        assert portal.authn_calls == 0
        assert portal.challenge_calls == 0

    async def test_cookies_are_restored_into_the_jar(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        portal.logged_in = True
        coordinator_session, _ = offline
        await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        names = [morsel.key for morsel in coordinator_session.cookie_jar]
        assert "MyMeterSession" in names

    async def test_storage_wins_over_the_entry_copy(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        """After a reauth the entry copy can still be the dead one."""
        portal.logged_in = True
        coordinator_session, _ = offline
        await CookieStore(hass, UNIQUE_ID).async_save(
            [{**STORED_COOKIE[0], "value": "from-storage"}]
        )
        await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        values = [morsel.value for morsel in coordinator_session.cookie_jar]
        assert "from-storage" in values

    async def test_dead_session_that_needs_mfa_triggers_reauth(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Unattended re-login is impossible here, so ask the user."""
        portal.logged_in = False
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.state is ConfigEntryState.SETUP_ERROR
        flows = [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN
        ]
        assert flows and flows[0]["context"]["source"] == "reauth"
        # The SMS was sent by the login attempt, which is why the flow
        # goes straight to asking for the code.
        assert portal.challenge_calls == 1

    async def test_cookies_are_persisted_after_a_successful_poll(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        stored = await CookieStore(hass, UNIQUE_ID).async_load()
        assert [cookie["name"] for cookie in stored] == ["MyMeterSession"]

    async def test_unload_and_reload(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED


class TestPolling:
    """What one poll produces, and what it refuses to produce."""

    async def test_electric_import_and_sensors(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        data = entry.runtime_data.data
        state = data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_OK
        assert state.meter == "000000012345"
        assert state.statistic_ids == [
            "pseg_mymeter:electric_000000012345_consumption"
        ]
        assert state.imported == 3

        # Every series the portal offered is recorded, so a wrong pick on
        # a net-metered account would be visible rather than silent.
        assert "Temperature" in state.series_names
        assert state.selected_series == (
            "Meter #000000012345 (Residential Service (RS))"
        )

        sync = hass.states.get("sensor.pse_g_mysmartenergy_last_successful_sync")
        assert sync is not None
        assert sync.state != STATE_UNKNOWN
        latest = hass.states.get("sensor.pse_g_mysmartenergy_latest_data_point")
        assert latest is not None
        assert latest.attributes["status"] == STATUS_OK
        assert latest.attributes["electric_series_selected"]

    async def test_monthly_gas_is_skipped_and_says_why(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Selecting gas today is legal and must self-heal later."""
        portal.logged_in = True
        portal.chartdata = "chartdata_gas.json"
        entry = await setup_entry(
            hass,
            make_entry(
                cookies=STORED_COOKIE,
                options={
                    CONF_SCAN_INTERVAL_HOURS: 12,
                    CONF_SERVICES: [SERVICE_GAS],
                    CONF_IMPORT_COST: False,
                },
            ),
        )

        assert entry.state is ConfigEntryState.LOADED
        state = entry.runtime_data.data.services[SERVICE_GAS]
        assert state.status == STATUS_SKIPPED
        assert "monthly billing reads" in state.reason

        latest = hass.states.get("sensor.pse_g_mysmartenergy_latest_data_point")
        assert "monthly billing reads" in latest.attributes["gas_reason"]

    async def test_empty_data_is_not_a_failure(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The lag window and a portal blip both look like this."""
        portal.logged_in = True
        portal.chartdata = "chartdata_empty.json"
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.last_update_success is True
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.imported == 0
        assert state.reason

    async def test_missing_cost_series_does_not_sink_usage(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Cost is a bonus; usage is what feeds the Energy dashboard."""
        portal.logged_in = True
        entry = await setup_entry(
            hass,
            make_entry(
                cookies=STORED_COOKIE,
                options={
                    CONF_SCAN_INTERVAL_HOURS: 12,
                    CONF_SERVICES: [SERVICE_ELECTRIC],
                    CONF_IMPORT_COST: True,
                },
            ),
        )

        assert entry.state is ConfigEntryState.LOADED
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_OK
        assert state.statistic_ids == [
            "pseg_mymeter:electric_000000012345_consumption"
        ]


class TestOptionsApplication:
    """Only the changes that need a reload get one."""

    async def test_interval_change_applies_without_reload(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """A reload would tear down the session and risk an MFA prompt."""
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        coordinator = entry.runtime_data
        assert coordinator.update_interval == timedelta(hours=12)

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: 3,
                CONF_SERVICES: [SERVICE_ELECTRIC],
                CONF_IMPORT_COST: False,
            },
        )
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY

        # Same coordinator object: the entry was never reloaded.
        assert entry.runtime_data is coordinator
        assert coordinator.update_interval == timedelta(hours=3)

    async def test_service_change_reloads(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        coordinator = entry.runtime_data

        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: 12,
                CONF_SERVICES: [SERVICE_ELECTRIC, SERVICE_GAS],
                CONF_IMPORT_COST: False,
            },
        )
        await hass.async_block_till_done()

        assert entry.runtime_data is not coordinator
        assert entry.runtime_data.services == [SERVICE_ELECTRIC, SERVICE_GAS]


class TestHealthSignals:
    """The signals an alarm hangs off must be able to alarm.

    Availability lies for this data class: a broken pipeline leaves every
    statistic in place, every entity available and the entry LOADED. The
    only usable signals are the *age* of the two timestamps and the
    status state, so none of them may look healthy when they are not, and
    none of them may go blank (a blank state has no age).
    """

    async def test_a_broken_payload_does_not_advance_the_sync_timestamp(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        coordinator = entry.runtime_data
        first_sync = coordinator.data.last_successful_sync
        assert first_sync is not None

        portal.chartdata_body = "<html>not a chart</html>"
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert coordinator.data.services[SERVICE_ELECTRIC].status == STATUS_ERROR
        # The poll did not raise, so nothing else marks this broken.
        assert coordinator.last_update_success is True
        assert coordinator.data.last_successful_sync == first_sync

    async def test_latest_data_point_is_sticky_across_a_broken_poll(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """`unknown` has no age, so an age alarm on it can never fire."""
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        coordinator = entry.runtime_data
        first_point = coordinator.data.latest_data_point
        assert first_point is not None

        portal.chartdata_body = "<html>not a chart</html>"
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert coordinator.data.services[SERVICE_ELECTRIC].latest_data_point is None
        assert coordinator.data.latest_data_point == first_point
        latest = hass.states.get("sensor.pse_g_mysmartenergy_latest_data_point")
        assert latest.state != STATE_UNKNOWN

    async def test_status_is_a_state_not_only_an_attribute(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """An attribute is not alarmable and is not kept in history."""
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        coordinator = entry.runtime_data

        status = hass.states.get("sensor.pse_g_mysmartenergy_status")
        assert status is not None
        assert status.state == STATUS_OK
        assert status.attributes["device_class"] == SensorDeviceClass.ENUM
        assert set(status.attributes["options"]) == {
            STATUS_OK,
            STATUS_NO_DATA,
            STATUS_SKIPPED,
            STATUS_ERROR,
        }

        portal.chartdata_body = "<html>not a chart</html>"
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert hass.states.get("sensor.pse_g_mysmartenergy_status").state == (
            STATUS_ERROR
        )

    async def test_a_skipped_service_still_counts_as_no_sync(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Monthly-only gas imports nothing, so nothing synced."""
        portal.logged_in = True
        portal.chartdata = "chartdata_gas.json"
        entry = await setup_entry(
            hass,
            make_entry(
                cookies=STORED_COOKIE,
                options={
                    CONF_SCAN_INTERVAL_HOURS: 12,
                    CONF_SERVICES: [SERVICE_GAS],
                    CONF_IMPORT_COST: False,
                },
            ),
        )

        assert entry.runtime_data.data.services[SERVICE_GAS].status == STATUS_SKIPPED
        assert entry.runtime_data.data.last_successful_sync is None
        assert hass.states.get("sensor.pse_g_mysmartenergy_status").state == (
            STATUS_SKIPPED
        )


class TestDataResolution:
    """Which granularity is asked for, and what happens when it changes."""

    async def test_hourly_is_the_default_and_is_what_is_requested(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.runtime_data.data_interval == DATA_INTERVAL_HOURLY
        assert portal.last_usage_interval == UsageInterval.HOUR
        assert entry.runtime_data.data.data_interval == DATA_INTERVAL_HOURLY

    async def test_daily_option_is_honoured(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(
            hass, make_entry(cookies=STORED_COOKIE, options=daily_options())
        )

        assert entry.runtime_data.data_interval == DATA_INTERVAL_DAILY
        assert portal.last_usage_interval == UsageInterval.DAY

    async def test_unchanged_resolution_rebuilds_nothing(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Daily on 0.2.x, still daily on 0.3.0: leave it alone."""
        portal.logged_in = True
        entry = await setup_entry(
            hass, make_entry(cookies=STORED_COOKIE, options=daily_options())
        )

        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_OK
        assert state.rebuilt_statistic_ids == []
        assert state.reason is None

    async def test_switching_to_hourly_clears_and_reimports(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The headline behaviour, end to end through the options flow."""
        portal.logged_in = True
        entry = await setup_entry(
            hass, make_entry(cookies=STORED_COOKIE, options=daily_options())
        )
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 7, 29, 4, tzinfo=timezone.utc),
            datetime(2025, 7, 31, 4, tzinfo=timezone.utc),
            datetime(2025, 8, 1, 4, tzinfo=timezone.utc),
        ]

        portal.chartdata = "chartdata_electric_hourly.json"
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"], daily_options(**{CONF_DATA_INTERVAL: DATA_INTERVAL_HOURLY})
        )
        await hass.async_block_till_done()

        assert entry.runtime_data.data_interval == DATA_INTERVAL_HOURLY
        assert portal.last_usage_interval == UsageInterval.HOUR

        # The coarse points are gone, not merely appended to.
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 8, 1, hour, tzinfo=timezone.utc)
            for hour in (4, 5, 6, 8, 9)
        ]

        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_OK
        assert state.rebuilt_statistic_ids == [ELECTRIC_ID]
        assert "resolution changed to hourly" in state.reason
        assert ELECTRIC_ID in state.reason

        latest = hass.states.get("sensor.pse_g_mysmartenergy_latest_data_point")
        assert latest.attributes["data_interval"] == DATA_INTERVAL_HOURLY
        assert latest.attributes["electric_rebuilt_statistic_ids"] == [ELECTRIC_ID]
        assert "resolution changed to hourly" in latest.attributes["reason"]

    async def test_the_rebuild_happens_once_and_then_settles(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """A rebuild on every poll would re-fetch a year forever."""
        portal.logged_in = True
        entry = await setup_entry(
            hass, make_entry(cookies=STORED_COOKIE, options=daily_options())
        )
        portal.chartdata = "chartdata_electric_hourly.json"
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"], daily_options(**{CONF_DATA_INTERVAL: DATA_INTERVAL_HOURLY})
        )
        await hass.async_block_till_done()
        await stored_starts(hass, ELECTRIC_ID)

        assert (
            await ImportStateStore(hass, UNIQUE_ID).async_load_data_interval()
            == DATA_INTERVAL_HOURLY
        )

        # A restart must not rebuild again.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.rebuilt_statistic_ids == []
        assert state.reason is None
        assert state.imported == 0
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 8, 1, hour, tzinfo=timezone.utc)
            for hour in (4, 5, 6, 8, 9)
        ]

    async def test_monthly_gas_still_fails_soft_when_hourly_is_requested(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The portal, not the option, decides what comes back."""
        portal.logged_in = True
        portal.chartdata = "chartdata_gas.json"
        entry = await setup_entry(
            hass,
            make_entry(
                cookies=STORED_COOKIE,
                options=daily_options(
                    **{
                        CONF_SERVICES: [SERVICE_GAS],
                        CONF_DATA_INTERVAL: DATA_INTERVAL_HOURLY,
                    }
                ),
            ),
        )

        assert entry.state is ConfigEntryState.LOADED
        assert portal.last_usage_interval == UsageInterval.HOUR
        state = entry.runtime_data.data.services[SERVICE_GAS]
        assert state.status == STATUS_SKIPPED
        assert "monthly billing reads" in state.reason
        assert state.rebuilt_statistic_ids == []
        assert await stored_starts(hass, "pseg_mymeter:gas_000000012345_consumption") == []
