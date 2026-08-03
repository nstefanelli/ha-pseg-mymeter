"""Entry lifecycle, session reuse, polling and the diagnostic sensors."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.pseg_mymeter.const import (
    CONF_IMPORT_COST,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    DOMAIN,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
    STATUS_OK,
    STATUS_SKIPPED,
)
from custom_components.pseg_mymeter.cookies import CookieStore

from .conftest import UNIQUE_ID, make_entry, setup_entry
from .portal import FakePortal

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
