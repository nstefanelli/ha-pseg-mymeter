"""Config, reauth and options flows for PSE&G MySmartEnergy.

The MFA handling here is the whole point of the file. PSE&G's Okta org
sends a real SMS on every authentication attempt, so the flow is written
around one rule: **never authenticate twice for one code the user is
holding.** A rejected passcode re-shows the form against the *same*
in-flight challenge; only an expired challenge restarts authentication,
and it says so.

Getting this wrong is not a cosmetic bug. Re-running authn on a typo
sends a second SMS, which invalidates the code already on the user's
phone, so the code they are typing can never work -- an unwinnable loop
that also walks the account towards an Okta lockout.
"""

from __future__ import annotations

import logging
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_COOKIES,
    CONF_DATA_INTERVAL,
    CONF_IMPORT_COST,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL_HOURS,
    CONF_SERVICES,
    CONF_USERNAME,
    DATA_INTERVALS,
    DEFAULT_DATA_INTERVAL,
    DEFAULT_IMPORT_COST,
    DEFAULT_SCAN_INTERVAL_HOURS,
    DEFAULT_SERVICES,
    DOMAIN,
    MAX_SCAN_INTERVAL_HOURS,
    MIN_SCAN_INTERVAL_HOURS,
    OKTA_HOST,
    PORTAL_HOSTNAME,
    PSEG_HOST,
    SAML_SIGNIN_PATH,
    SERVICE_ELECTRIC,
    SERVICE_GAS,
)
from .cookies import CookieStore, serialize_jar
from .pymymeter import MyMeter, PortalVariant, UsageInterval
from .pymymeter.auth import MfaChallenge, OktaSamlAuth
from .pymymeter.exceptions import (
    AccountLockedOut,
    InvalidAuth,
    MfaChallengeExpired,
    MfaInvalidPasscode,
    MfaRequired,
    SamlError,
    TokenErrorException,
)

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): TextSelector(
            TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): TextSelector(
            TextSelectorConfig(
                type=TextSelectorType.PASSWORD, autocomplete="current-password"
            )
        ),
    }
)

STEP_MFA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CODE): TextSelector(
            TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
        )
    }
)


def account_unique_id(username: str) -> str:
    """Identity of a PSE&G account: portal host plus normalized username."""
    return f"{PORTAL_HOSTNAME}:{username.strip().lower()}"


class PsegMyMeterConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle setup and re-authentication."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize per-flow state."""
        self._username: str = ""
        self._password: str = ""
        self._session: aiohttp.ClientSession | None = None
        self._meter: MyMeter | None = None
        self._auth: OktaSamlAuth | None = None
        self._challenge: MfaChallenge | None = None

    # -- helpers ------------------------------------------------------

    def _release_session(self) -> None:
        """Detach the current flow session, if there is one.

        `async_create_clientsession()` with `auto_cleanup=True` (the
        default) registers a shutdown listener and nothing else -- the
        session is not bound to a config entry, so an abandoned flow's
        session and its connector live until Home Assistant stops. Every
        login attempt built one, and `_async_restart_mfa()` builds a
        second within the same flow. Detaching is what HA's own cleanup
        listener does; doing it at each terminal point just does it
        sooner.
        """
        if self._session is not None:
            self._session.detach()
            self._session = None

    def _build_client(self) -> MyMeter:
        """Create a throwaway private-jar client for this flow attempt."""
        self._release_session()
        self._session = async_create_clientsession(
            self.hass,
            cookie_jar=aiohttp.CookieJar(quote_cookie=False),
            auto_cleanup=False,
        )
        self._auth = OktaSamlAuth(okta_host=OKTA_HOST, saml_signin_path=SAML_SIGNIN_PATH)
        self._meter = MyMeter(
            self._session,
            self._username,
            self._password,
            usage_interval=UsageInterval.DAY,
            host=PSEG_HOST,
            auth=self._auth,
            variant=PortalVariant.PSEG,
        )
        return self._meter

    def _serialized_cookies(self) -> list[dict[str, Any]]:
        """Snapshot the authenticated session for the coordinator."""
        if self._session is None:
            return []
        return serialize_jar(self._session.cookie_jar)

    async def _async_finish(self) -> ConfigFlowResult:
        """Create or update the entry from the freshly logged-in session.

        The cookies go to *both* the entry and the cookie store. The
        entry copy is what a brand-new coordinator reads before it has
        ever polled; the store copy is what survives a reauth-triggered
        reload, where the entry copy would still be the dead one for a
        moment. Writing both removes the ordering question entirely.
        """
        cookies = self._serialized_cookies()
        unique_id = account_unique_id(self._username)
        await CookieStore(self.hass, unique_id).async_save(cookies)

        data = {
            CONF_USERNAME: self._username,
            CONF_PASSWORD: self._password,
            CONF_COOKIES: cookies,
        }
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data_updates=data
            )
        return self.async_create_entry(title=self._username, data=data)

    async def _async_authenticate(self, step_id: str) -> ConfigFlowResult:
        """Run a fresh authentication; route MFA / failures to the UI."""
        meter = self._build_client()
        try:
            await meter.async_login()
        except MfaRequired as err:
            self._challenge = err.challenge
            return await self.async_step_mfa()
        except AccountLockedOut:
            return self.async_abort(reason="account_locked")
        except InvalidAuth as err:
            _LOGGER.debug("PSE&G authentication rejected: %s", err)
            return self._show(step_id, {"base": "invalid_auth"})
        except (SamlError, TokenErrorException) as err:
            _LOGGER.warning("PSE&G SSO handshake failed: %s", err)
            return self._show(step_id, {"base": "cannot_connect"})
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Cannot reach the PSE&G portal: %s", err)
            return self._show(step_id, {"base": "cannot_connect"})
        return await self._async_finish()

    def _show(
        self, step_id: str, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Re-show a credentials form with errors."""
        if step_id == "reauth_confirm":
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=self._reauth_schema(),
                errors=errors,
                description_placeholders={"username": self._username},
            )
        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    def _reauth_schema(self) -> vol.Schema:
        """Reauth asks for the username too, so a mismatch is detectable."""
        return vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=self._username): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.EMAIL, autocomplete="username"
                    )
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(
                        type=TextSelectorType.PASSWORD,
                        autocomplete="current-password",
                    )
                ),
            }
        )

    async def _async_claim_unique_id(self) -> None:
        """Set the unique id and reject the wrong account.

        On reauth this is the guard that stops a second PSE&G account
        from being grafted onto the first one's statistics: the running
        sums would jump to another house's meter with no way to
        disentangle them afterwards.
        """
        await self.async_set_unique_id(account_unique_id(self._username))
        if self.source == SOURCE_REAUTH:
            self._abort_if_unique_id_mismatch()
        else:
            self._abort_if_unique_id_configured()

    # -- steps --------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect credentials and start authentication."""
        if user_input is None:
            return self._show("user")
        self._username = user_input[CONF_USERNAME]
        self._password = user_input[CONF_PASSWORD]
        await self._async_claim_unique_id()
        return await self._async_authenticate("user")

    async def async_step_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify the one-time code against the in-flight challenge."""
        if user_input is None:
            return self._show_mfa()

        if self._meter is None:
            # Only reachable if the flow was resumed after a restart, in
            # which case there is no challenge to verify against.
            return self._show("user", {"base": "code_expired"})

        try:
            await self._meter.async_complete_mfa(user_input[CONF_CODE])
        except MfaInvalidPasscode:
            # Retryable IN PLACE. The challenge is still live, so the
            # code already on the user's phone stays valid -- do NOT
            # re-run authn here, that would send a second SMS and
            # invalidate it.
            return self._show_mfa({"base": "invalid_mfa_code"})
        except MfaChallengeExpired:
            # The challenge is dead; a new code has to be sent. Restart
            # authentication and say so, so the user knows to wait for
            # the new message rather than retyping the old code.
            _LOGGER.debug("MFA challenge expired; restarting authentication")
            return await self._async_restart_mfa()
        except AccountLockedOut:
            return self.async_abort(reason="account_locked")
        except InvalidAuth as err:
            _LOGGER.debug("PSE&G MFA verification failed: %s", err)
            return self._show_mfa({"base": "invalid_auth"})
        except (SamlError, TokenErrorException) as err:
            _LOGGER.warning("PSE&G SSO handshake failed after MFA: %s", err)
            return self._show_mfa({"base": "cannot_connect"})
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Cannot reach the PSE&G portal: %s", err)
            return self._show_mfa({"base": "cannot_connect"})
        return await self._async_finish()

    async def _async_restart_mfa(self) -> ConfigFlowResult:
        """Re-run authentication after an expired challenge."""
        meter = self._build_client()
        try:
            await meter.async_login()
        except MfaRequired as err:
            self._challenge = err.challenge
            return self._show_mfa({"base": "code_expired"})
        except AccountLockedOut:
            return self.async_abort(reason="account_locked")
        except InvalidAuth as err:
            _LOGGER.debug("PSE&G authentication rejected on retry: %s", err)
            return self._show_mfa({"base": "invalid_auth"})
        except (SamlError, TokenErrorException, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.warning("PSE&G re-authentication failed: %s", err)
            return self._show_mfa({"base": "cannot_connect"})
        # The org stopped requiring MFA mid-flow; nothing left to verify.
        return await self._async_finish()

    def _show_mfa(self, errors: dict[str, str] | None = None) -> ConfigFlowResult:
        """Show the passcode form, naming the number the code went to."""
        phone = (
            self._challenge.phone_number
            if self._challenge and self._challenge.phone_number
            else "your registered number"
        )
        return self.async_show_form(
            step_id="mfa",
            data_schema=STEP_MFA_SCHEMA,
            errors=errors,
            description_placeholders={"phone_number": phone},
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Start re-authentication for an existing entry."""
        self._username = entry_data.get(CONF_USERNAME, "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the password (and username) and re-authenticate."""
        if user_input is None:
            return self._show("reauth_confirm")
        self._username = user_input[CONF_USERNAME]
        self._password = user_input[CONF_PASSWORD]
        await self._async_claim_unique_id()
        return await self._async_authenticate("reauth_confirm")

    @callback
    def async_remove(self) -> None:
        """Release the flow's client session however the flow ended.

        Home Assistant calls this on completion, on abort and when the
        user simply walks away from the dialog, which is the only hook
        that covers all three.
        """
        self._release_session()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: Any) -> OptionsFlow:
        """Return the options flow."""
        return PsegMyMeterOptionsFlow()


class PsegMyMeterOptionsFlow(OptionsFlow):
    """Exactly four settings, all on one screen.

    Changing `data_interval` is the only one with a consequence beyond
    the next poll: it makes every stored point the wrong shape, so the
    entry reloads and the first poll afterwards clears and re-imports the
    affected statistics. That is handled in `__init__` and the
    coordinator, not here -- an options flow that quietly deleted a
    year of statistics from inside `async_create_entry` would be a
    booby trap.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and save the options."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    CONF_SCAN_INTERVAL_HOURS: int(
                        user_input[CONF_SCAN_INTERVAL_HOURS]
                    ),
                    CONF_SERVICES: user_input[CONF_SERVICES],
                    CONF_IMPORT_COST: user_input[CONF_IMPORT_COST],
                    CONF_DATA_INTERVAL: user_input[CONF_DATA_INTERVAL],
                }
            )

        options = self.config_entry.options
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL_HOURS,
                    default=options.get(
                        CONF_SCAN_INTERVAL_HOURS, DEFAULT_SCAN_INTERVAL_HOURS
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL_HOURS,
                        max=MAX_SCAN_INTERVAL_HOURS,
                        step=1,
                        mode=NumberSelectorMode.SLIDER,
                        unit_of_measurement="h",
                    )
                ),
                vol.Required(
                    CONF_SERVICES,
                    default=list(options.get(CONF_SERVICES, DEFAULT_SERVICES)),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[SERVICE_ELECTRIC, SERVICE_GAS],
                        multiple=True,
                        mode=SelectSelectorMode.LIST,
                        translation_key="services",
                    )
                ),
                vol.Required(
                    CONF_IMPORT_COST,
                    default=options.get(CONF_IMPORT_COST, DEFAULT_IMPORT_COST),
                ): BooleanSelector(),
                vol.Required(
                    CONF_DATA_INTERVAL,
                    default=options.get(CONF_DATA_INTERVAL, DEFAULT_DATA_INTERVAL),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=DATA_INTERVALS,
                        multiple=False,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key="data_interval",
                    )
                ),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
