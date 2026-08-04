"""Config, reauth and options flow tests.

The assertions that matter most here count HTTP requests, not UI states.
PSE&G sends a real text message on every authentication, so "the flow
showed an error" is not enough -- the test has to prove the flow did not
quietly send a second code and invalidate the one the user is typing.
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData

from custom_components.pseg_mymeter.const import (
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
    DOMAIN,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
)
from custom_components.pseg_mymeter.cookies import CookieStore

from .conftest import PASSWORD, UNIQUE_ID, USERNAME, make_entry
from .portal import ERROR_INVALID_TOKEN, VALID_PASSCODE, FakePortal


async def start_user_flow(hass: HomeAssistant) -> dict:
    """Run the user step with valid credentials; return the MFA form."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD},
    )
    return result


class TestUserFlow:
    """Happy path and its failure branches."""

    async def test_user_then_mfa_creates_entry(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        result = await start_user_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa"
        # The form names the number the code went to, from the challenge.
        assert result["description_placeholders"]["phone_number"] == "+1 XXX-XXX-1234"
        assert portal.challenge_calls == 1

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["result"].unique_id == UNIQUE_ID
        assert result["data"][CONF_USERNAME] == USERNAME
        assert result["data"][CONF_PASSWORD] == PASSWORD
        # The authenticated session is handed over rather than discarded:
        # rebuilding it during setup would cost a second SMS immediately.
        assert result["data"][CONF_COOKIES]
        assert any(
            cookie["name"] == "MyMeterSession"
            for cookie in result["data"][CONF_COOKIES]
        )
        assert portal.authn_calls == 1

    async def test_cookies_also_land_in_the_store(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """The store copy is what survives a reauth-triggered reload."""
        result = await start_user_flow(hass)
        await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        stored = await CookieStore(hass, UNIQUE_ID).async_load()
        assert [cookie["name"] for cookie in stored] == ["MyMeterSession"]

    async def test_unique_id_is_host_and_lowercased_username(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        result = await start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["result"].unique_id == "mysmartenergy.nj.pseg.com:user@example.com"

    async def test_org_without_mfa_creates_entry_directly(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.mfa_required = False
        result = await start_user_flow(hass)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert portal.challenge_calls == 0

    async def test_bad_credentials_reshow_the_form(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.authn_response = {
            "errorCode": "E0000004",
            "errorSummary": "Authentication failed",
        }
        result = await start_user_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "invalid_auth"}

    async def test_locked_out_aborts(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        portal.authn_response = {"status": "LOCKED_OUT"}
        result = await start_user_flow(hass)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "account_locked"

    async def test_duplicate_account_aborts(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        make_entry().add_to_hass(hass)
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "already_configured"
        # Aborted before touching Okta, so no SMS was sent to tell the
        # user about a duplicate they cannot create anyway.
        assert portal.authn_calls == 0


class TestSessionLifetime:
    """The flow's client session must not outlive the flow.

    `async_create_clientsession()` binds nothing to a config entry, so an
    abandoned flow's session and its connector used to live until Home
    Assistant stopped -- one per login attempt, and two for a flow that
    hit an expired challenge.
    """

    async def test_a_completed_flow_releases_its_session(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        _, flow_session = offline
        result = await start_user_flow(hass)
        # Still mid-flow: the session is what the MFA step verifies with.
        assert flow_session.detach_calls == 0

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert flow_session.detach_calls == 1

    async def test_an_abandoned_flow_releases_its_session(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        """Walking away from the code dialog is the common case."""
        _, flow_session = offline
        result = await start_user_flow(hass)
        hass.config_entries.flow.async_abort(result["flow_id"])
        await hass.async_block_till_done()
        assert flow_session.detach_calls == 1

    async def test_restarting_authn_releases_the_first_session(
        self, hass: HomeAssistant, portal: FakePortal, offline
    ) -> None:
        """An expired challenge builds a second client in one flow."""
        _, flow_session = offline
        result = await start_user_flow(hass)
        portal.verify_error = ERROR_INVALID_TOKEN

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["errors"] == {"base": "code_expired"}
        assert flow_session.detach_calls == 1

        portal.verify_error = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert flow_session.detach_calls == 2


class TestMfaStep:
    """The three MFA failure modes, and what each is allowed to cost."""

    async def test_wrong_code_reshows_form_and_sends_no_second_sms(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        result = await start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "999999"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa"
        assert result["errors"] == {"base": "invalid_mfa_code"}

        # THE assertion: the in-flight challenge was reused, so no fresh
        # code was sent and the one on the user's phone is still valid.
        assert portal.authn_calls == 1
        assert portal.challenge_calls == 1

        # And the retained challenge really does still work.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert portal.passcode_attempts == ["999999", VALID_PASSCODE]
        assert portal.authn_calls == 1
        assert portal.challenge_calls == 1

    async def test_expired_challenge_restarts_authn_and_says_so(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        result = await start_user_flow(hass)
        portal.verify_error = ERROR_INVALID_TOKEN

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa"
        # A different error key from a wrong code: this one means "wait
        # for the new message", the other means "retype the old one".
        assert result["errors"] == {"base": "code_expired"}
        # A dead challenge is the one case where re-running authn (and
        # sending a second code) is correct.
        assert portal.authn_calls == 2
        assert portal.challenge_calls == 2

        portal.verify_error = None
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY

    async def test_locked_out_during_mfa_aborts(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        result = await start_user_flow(hass)
        portal.verify_error = {"status": "LOCKED_OUT"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "account_locked"


class TestReauth:
    """Reauth must restore the session without adopting another account."""

    async def test_reauth_updates_password_and_cookies(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        entry = make_entry()
        entry.add_to_hass(hass)

        result = await entry.start_reauth_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: USERNAME, CONF_PASSWORD: "new-password"},
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": VALID_PASSCODE}
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
        assert entry.data[CONF_PASSWORD] == "new-password"
        assert any(
            cookie["name"] == "MyMeterSession" for cookie in entry.data[CONF_COOKIES]
        )
        # Storage gets the fresh cookies too, so the reload that reauth
        # triggers cannot pick up the dead ones.
        stored = await CookieStore(hass, UNIQUE_ID).async_load()
        assert [cookie["name"] for cookie in stored] == ["MyMeterSession"]

    async def test_reauth_into_a_different_account_aborts(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Grafting another house's meter onto these sums is unfixable."""
        entry = make_entry()
        entry.add_to_hass(hass)

        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "someone.else@example.com", CONF_PASSWORD: PASSWORD},
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "unique_id_mismatch"
        # Refused before authenticating, so the wrong account is never
        # even contacted.
        assert portal.authn_calls == 0

    async def test_reauth_source_is_reauth(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        entry = make_entry()
        entry.add_to_hass(hass)
        result = await entry.start_reauth_flow(hass)
        flows = hass.config_entries.flow.async_progress()
        assert flows[0]["context"]["source"] == SOURCE_REAUTH
        assert result["description_placeholders"]["username"] == USERNAME


class TestOptionsFlow:
    """Four settings, round-tripped."""

    async def test_round_trip(self, hass: HomeAssistant, portal: FakePortal) -> None:
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"

        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: 6,
                CONF_SERVICES: [SERVICE_ELECTRIC, SERVICE_GAS],
                CONF_IMPORT_COST: True,
                CONF_DATA_INTERVAL: DATA_INTERVAL_DAILY,
            },
        )
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == {
            CONF_SCAN_INTERVAL_HOURS: 6,
            CONF_SERVICES: [SERVICE_ELECTRIC, SERVICE_GAS],
            CONF_IMPORT_COST: True,
            CONF_DATA_INTERVAL: DATA_INTERVAL_DAILY,
        }

    async def test_data_interval_defaults_to_hourly(
        self, hass: HomeAssistant, portal: FakePortal
    ) -> None:
        """Omitting the field must not silently mean "daily" again.

        `vol.Required` with a default fills the value in, so a form
        submitted without touching the new control still records the
        resolution explicitly rather than leaving it unset.
        """
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: 12,
                CONF_SERVICES: [SERVICE_ELECTRIC],
                CONF_IMPORT_COST: False,
            },
        )
        await hass.async_block_till_done()
        assert entry.options[CONF_DATA_INTERVAL] == DEFAULT_DATA_INTERVAL
        assert DEFAULT_DATA_INTERVAL == DATA_INTERVAL_HOURLY

    @pytest.mark.parametrize(
        "interval", [DATA_INTERVAL_HOURLY, DATA_INTERVAL_DAILY]
    )
    async def test_both_resolutions_are_accepted(
        self, hass: HomeAssistant, portal: FakePortal, interval: str
    ) -> None:
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: 12,
                CONF_SERVICES: [SERVICE_ELECTRIC],
                CONF_IMPORT_COST: False,
                CONF_DATA_INTERVAL: interval,
            },
        )
        await hass.async_block_till_done()
        assert entry.options[CONF_DATA_INTERVAL] == interval

    @pytest.mark.parametrize("interval", ["monthly", "15min", "bill", ""])
    async def test_unsupported_resolutions_are_rejected(
        self, hass: HomeAssistant, portal: FakePortal, interval: str
    ) -> None:
        """The two allowed values are the whole safety argument.

        Sub-hourly data would be re-aggregated into the same buckets, and
        anything coarser than daily would drop a period's worth of energy
        into one hourly bucket -- unfixable without wiping the statistic.
        """
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"],
                {
                    CONF_SCAN_INTERVAL_HOURS: 12,
                    CONF_SERVICES: [SERVICE_ELECTRIC],
                    CONF_IMPORT_COST: False,
                    CONF_DATA_INTERVAL: interval,
                },
            )

    @pytest.mark.parametrize("hours", [1, 24])
    async def test_bounds_are_accepted(
        self, hass: HomeAssistant, portal: FakePortal, hours: int
    ) -> None:
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                CONF_SCAN_INTERVAL_HOURS: hours,
                CONF_SERVICES: [SERVICE_ELECTRIC],
                CONF_IMPORT_COST: False,
            },
        )
        await hass.async_block_till_done()
        assert entry.options[CONF_SCAN_INTERVAL_HOURS] == hours

    @pytest.mark.parametrize("hours", [0, 25])
    async def test_out_of_range_is_rejected(
        self, hass: HomeAssistant, portal: FakePortal, hours: int
    ) -> None:
        """The bound is the point: each poll can cost an SMS."""
        portal.logged_in = True
        entry = make_entry()
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        result = await hass.config_entries.options.async_init(entry.entry_id)
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                result["flow_id"],
                {
                    CONF_SCAN_INTERVAL_HOURS: hours,
                    CONF_SERVICES: [SERVICE_ELECTRIC],
                    CONF_IMPORT_COST: False,
                },
            )
