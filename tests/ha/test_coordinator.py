"""Entry lifecycle, session reuse, polling and the diagnostic sensors."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import aiohttp
import pytest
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
    PSEG_HOST,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
    STATUS_ERROR,
    STATUS_NO_DATA,
    STATUS_OK,
    STATUS_SKIPPED,
)
from custom_components.pseg_mymeter.cookies import CookieStore
from custom_components.pseg_mymeter.pymymeter import MyMeter
from custom_components.pseg_mymeter.pymymeter.const import UsageInterval, UsageRead
from custom_components.pseg_mymeter.state import ImportStateStore
from custom_components.pseg_mymeter.statistics_import import async_import_service

from .conftest import UNIQUE_ID, make_entry, setup_entry
from .portal import FakePortal, load_json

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

    async def test_dead_session_triggers_reauth_without_spending_an_sms(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Unattended re-login is impossible here, so ask the user.

        And ask *without* logging in first. Against this org a background
        `async_login()` always sends a text and then raises `MfaRequired`
        anyway, so the pre-emptive login only burned an SMS whose code is
        invalidated by the one the reauth flow itself sends -- the
        unwinnable loop `config_flow` is written to avoid.
        """
        portal.logged_in = False
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.state is ConfigEntryState.SETUP_ERROR
        flows = [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN
        ]
        assert flows and flows[0]["context"]["source"] == "reauth"
        assert portal.authn_calls == 0
        assert portal.challenge_calls == 0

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


class TestSessionRecovery:
    """A dead session must reach reauth, and cost at most one SMS."""

    async def test_a_session_that_dies_mid_poll_triggers_reauth(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The gap a pre-poll probe could never close.

        The probe said "live", then the session died before the chart
        POST. That POST used to come back as a login page, fail as a
        generic parse error, and never start reauth -- so nothing
        recovered and, since a stale statistic makes nothing unavailable,
        nothing alarmed for up to a poll interval.
        """
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        assert entry.state is ConfigEntryState.LOADED

        portal.logged_in = False
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        flows = [
            flow
            for flow in hass.config_entries.flow.async_progress()
            if flow["handler"] == DOMAIN
        ]
        assert flows and flows[0]["context"]["source"] == "reauth"
        assert portal.challenge_calls == 0

    async def test_no_liveness_probe_is_issued(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        """EFF-2: one fewer HTTP request out of every seven."""
        portal.logged_in = True
        coordinator_session, _ = offline
        await setup_entry(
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

        bare_dashboard = [
            call
            for call in coordinator_session.calls
            if call[0] == "GET" and call[1] == f"{PSEG_HOST}/Dashboard"
        ]
        assert bare_dashboard == []
        # Usage and cost, three requests each: SetServiceType, the chart
        # configure POST, and ChartData.
        assert len(coordinator_session.calls) == 6

    async def test_a_pending_reauth_does_not_trigger_a_second_sms(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """R-6: a set-up attempt while the user is typing a code.

        A second text invalidates the code already on the user's phone,
        so the code being typed can never work -- and each attempt walks
        the account towards an Okta lockout.

        Unload-then-set-up rather than `async_reload()` on purpose:
        `async_reload()` aborts the entry's reauth flow before reloading
        (`config_entries._abort_reauth_flows`), so no flow is in progress
        for the guard to see. That path is covered instead by only ever
        logging in when the jar is empty -- see the other tests here.
        """
        entry = await setup_entry(hass, make_entry(cookies=[]))
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert portal.authn_calls == 1
        assert portal.challenge_calls == 1

        await hass.config_entries.async_unload(entry.entry_id)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert portal.authn_calls == 1
        assert portal.challenge_calls == 1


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

    @pytest.mark.parametrize("body", ["null", "[1, 2, 3]"])
    async def test_a_non_object_json_body_is_a_stated_reason_not_a_traceback(
        self, hass: HomeAssistant, portal: FakePortal, body: str
    ) -> None:
        """`null` and a bare list parse fine and are not envelopes.

        Reaching `.get()` on either raises AttributeError, which escapes
        every handler the coordinator has: entities unavailable, and a
        traceback in the log instead of a reason on a sensor.
        """
        portal.logged_in = True
        portal.chartdata_body = body
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.state is ConfigEntryState.LOADED
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_NO_DATA
        assert "not an object" in state.reason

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

    async def test_a_cost_transport_failure_does_not_discard_the_usage_reads(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """BUG-5: cost is the optional half; usage is already in hand.

        Raising `UpdateFailed` from the cost branch threw away usage
        reads that had already been fetched -- the whole poll, and the
        SMS-free session it rode in on, lost to the bonus series.
        """
        portal.logged_in = True
        real_get_cost_reads = MyMeter.async_get_cost_reads

        async def _fail_cost(self, *args, **kwargs):
            raise aiohttp.ClientConnectionError("connection reset")

        with patch.object(MyMeter, "async_get_cost_reads", _fail_cost):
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

        assert MyMeter.async_get_cost_reads is real_get_cost_reads
        assert entry.state is ConfigEntryState.LOADED
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.status == STATUS_OK
        assert state.imported == 3
        assert state.statistic_ids == [ELECTRIC_ID]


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


def window_span_days(portal: FakePortal, index: int = -1) -> int:
    """Width in days of the nth chart window the portal was sent."""
    start, end = portal.chart_windows[index]
    return (
        datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")
    ).days


class TestQueryWindow:
    """How much history each poll asks the portal for.

    Untested until now, and invisible when wrong: an always-incremental
    window silently truncates the first import to a fortnight, and an
    always-full window re-fetches a year of hourly reads on every poll
    to write zero rows. Both leave every other assertion in this suite
    passing.
    """

    async def test_the_first_poll_asks_for_a_year_and_the_next_for_a_fortnight(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        # HOURLY_INITIAL_LOOKBACK_DAYS (365) + QUERY_PADDING_DAYS at both
        # ends (2 + 2).
        assert window_span_days(portal) == 369

        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

        # INCREMENTAL_LOOKBACK_DAYS (14) + the same padding.
        assert window_span_days(portal) == 18

    async def test_a_restart_does_not_re_fetch_the_year(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """EFF-1: `self.data` is None on every fresh coordinator.

        This box runs the RC channel and restarts often; without the
        persisted point, every restart pulled ~8,850 hourly points per
        series in order to write nothing.
        """
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))
        assert window_span_days(portal) == 369
        assert await ImportStateStore(hass, UNIQUE_ID).async_load_latest_points() == {
            SERVICE_ELECTRIC: datetime(2025, 8, 1, 4, tzinfo=timezone.utc)
        }

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        assert window_span_days(portal) == 18

    async def test_a_rebuild_forces_the_full_window_even_after_a_restart(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """An incremental rebuild would replace a year with a fortnight."""
        portal.logged_in = True
        entry = await setup_entry(
            hass, make_entry(cookies=STORED_COOKIE, options=daily_options())
        )
        assert window_span_days(portal) == 369

        portal.chartdata = "chartdata_electric_hourly.json"
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            daily_options(**{CONF_DATA_INTERVAL: DATA_INTERVAL_HOURLY}),
        )
        await hass.async_block_till_done()

        assert window_span_days(portal) == 369
        # ...and the poll after the rebuild settles back to incremental.
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert window_span_days(portal) == 18

    async def test_a_service_that_never_imported_keeps_the_full_window(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Monthly-only gas imports nothing, so it has nothing to resume."""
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
        assert window_span_days(portal) == 369

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert window_span_days(portal) == 369


class TestSeriesLogging:
    """Series names carry the meter number, so INFO on change only."""

    async def test_the_offered_series_are_logged_once_then_demoted(
        self, hass: HomeAssistant, portal: FakePortal, caplog
    ) -> None:
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert "series offered by the portal" in caplog.text
        assert any(
            record.levelno == logging.INFO
            and "series offered by the portal" in record.message
            for record in caplog.records
        )

        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        offered = [
            record
            for record in caplog.records
            if "series offered by the portal" in record.message
        ]
        assert offered
        assert all(record.levelno == logging.DEBUG for record in offered)
        # Still recorded, and still on the sensor: the demotion is about
        # the log, not about losing the evidence.
        assert entry.runtime_data.data.services[SERVICE_ELECTRIC].series_names

    async def test_a_changed_series_set_is_logged_at_info_again(
        self, hass: HomeAssistant, portal: FakePortal, caplog
    ) -> None:
        """The change is the event worth seeing."""
        portal.logged_in = True
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        caplog.clear()
        payload = load_json("chartdata_electric.json")
        payload["Data"]["series"] = [
            series
            for series in payload["Data"]["series"]
            if series.get("name") != "Temperature"
        ]
        portal.chartdata_body = json.dumps(payload)
        with caplog.at_level(logging.DEBUG):
            await entry.runtime_data.async_refresh()
            await hass.async_block_till_done()

        assert any(
            record.levelno == logging.INFO
            and "series offered by the portal" in record.message
            for record in caplog.records
        )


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

    async def test_an_upgrade_from_0_2_x_rebuilds(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """No stored resolution record means 0.2.x, which was daily.

        This is the exact path that rebuilt 17,522 points on the live
        instance, and it was untested: mutating `LEGACY_DATA_INTERVAL`
        from daily to hourly left the whole suite passing. With the
        mutant, `previous` equals the hourly default, no change is
        detected, and a year of daily points silently acquires hourly
        ones welded onto the end of it.
        """
        portal.logged_in = True
        # What 0.2.x left behind: daily statistics and no record of it.
        await async_import_service(
            hass,
            service=SERVICE_ELECTRIC,
            meter="000000012345",
            usage_reads=[
                UsageRead(
                    start_time=datetime(2025, 7, day, tzinfo=timezone.utc),
                    end_time=datetime(2025, 7, day + 1, tzinfo=timezone.utc),
                    consumption=30.0,
                    unit_of_measurement="kWh",
                )
                for day in (20, 21, 22)
            ],
            cost_reads=None,
        )
        await async_wait_recording_done(hass)
        assert (
            await ImportStateStore(hass, UNIQUE_ID).async_load_data_interval() is None
        )

        # 0.3.0 starts up with its hourly default and no options set.
        portal.chartdata = "chartdata_electric_hourly.json"
        entry = await setup_entry(hass, make_entry(cookies=STORED_COOKIE))

        assert entry.runtime_data.data_interval == DATA_INTERVAL_HOURLY
        state = entry.runtime_data.data.services[SERVICE_ELECTRIC]
        assert state.rebuilt_statistic_ids == [ELECTRIC_ID]
        assert "resolution changed to hourly" in state.reason
        # The daily points are gone, not layered under the hourly ones.
        assert await stored_starts(hass, ELECTRIC_ID) == [
            datetime(2025, 8, 1, hour, tzinfo=timezone.utc)
            for hour in (4, 5, 6, 8, 9)
        ]
        assert (
            await ImportStateStore(hass, UNIQUE_ID).async_load_data_interval()
            == DATA_INTERVAL_HOURLY
        )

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
