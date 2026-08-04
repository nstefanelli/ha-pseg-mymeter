"""Authentication strategies for pymymeter.

Two strategies are provided:

- NativeFormAuth: the original MyMeter form POST login (default, matches
  upstream behavior for e.g. LG&E/KU).
- OktaSamlAuth: SP-initiated SAML SSO through an Okta classic-engine org,
  as used by PSEG New Jersey's MySmartEnergy portal
  (https://mysmartenergy.nj.pseg.com via https://id.myaccount.pseg.com).

All strategies share the caller's aiohttp.ClientSession so the MyMeter
auth cookies end up in the same cookie jar used for data requests.
"""

import json
from dataclasses import dataclass
from urllib.parse import urljoin

import aiohttp
from yarl import URL

from .exceptions import (
    AccountLockedOut,
    InvalidAuth,
    MfaChallengeExpired,
    MfaInvalidPasscode,
    MfaRequired,
    SamlError,
    TokenErrorException,
)
from .parsers import (
    check_authn_response,
    check_mfa_challenge_response,
    check_mfa_verify_response,
    parse_saml_form,
    parse_verification_token,
    select_mfa_factor,
)


@dataclass
class MfaChallenge:
    """Handle for an in-flight Okta MFA factor challenge.

    Returned by OktaSamlAuth.async_start_mfa() (and carried by the
    MfaRequired exception). `phone_number` is the masked number from the
    factor profile (e.g. "+1 XXX-XXX-1234"), None for factors without one
    (e.g. email).
    """

    factor_id: str
    factor_type: str
    verify_url: str
    state_token: str
    phone_number: str | None = None


class NativeFormAuth:
    """Log in with the native MyMeter login form (upstream default)."""

    async def async_login(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
    ) -> None:
        """Login and set session cookies for data extraction."""
        async with session.get(f"{host}/") as response:
            text = await response.text()
        token = parse_verification_token(text)
        if not token:
            raise TokenErrorException

        login_url = f"{host}/Home/Login"
        login_data = {
            "LoginEmail": username,
            "LoginPassword": password,
            "__RequestVerificationToken": token,
        }
        resp = await session.post(login_url, data=login_data)
        if txt := await resp.text():
            json_txt = json.loads(txt)
            if json_txt.get("Data") is not None:
                error_msg = json_txt.get("Data").get("LoginErrorMessage")
                if error_msg:
                    raise InvalidAuth


class OktaSamlAuth:
    """Log in via Okta SAML SSO (classic engine, e.g. PSEG NJ).

    Flow (verified live against mysmartenergy.nj.pseg.com via
    id.myaccount.pseg.com, 2026-08-03):

    1. POST {okta_host}/api/v1/authn with username/password. The PSEG org
       enforces MFA: the response is `status: MFA_REQUIRED` with enrolled
       factors (sms/call/email). `rememberDevice=true` on the factor
       verify plus `context.deviceToken` on authn does NOT suppress
       future challenges — org policy re-challenges every login, so
       callers should rely on MyMeter cookie persistence instead of
       trying to get a no-MFA login.
    2. On MFA_REQUIRED, POST {stateToken} to the chosen factor's
       `_links.verify.href` + `?rememberDevice=true`; Okta replies
       MFA_CHALLENGE (SMS/call/email code sent) with a new stateToken.
    3. POST {stateToken, passCode} to the same verify URL; on SUCCESS the
       response carries the one-time sessionToken.
    4. GET {host}{saml_signin_path}; MyMeter 302s to Okta with a fresh
       SAMLRequest, and following redirects lands on the Okta app
       sign-on URL (the Sign-In Widget page for an anonymous browser).
    5. Re-GET that Okta app URL with `sessionToken=<token>` appended;
       Okta classic mints the session non-interactively and returns an
       auto-submit HTML form carrying the SAMLResponse.
    6. POST the form's action (MyMeter's ACS URL) with its hidden inputs.
       Following redirects leaves the MyMeter auth cookies in the session.

    Two ways to drive the MFA handshake:

    - Two-phase: `challenge = await auth.async_start_mfa(...)`, prompt the
      user for the code, then `await auth.async_complete_mfa(...)`.
    - Exception-driven: `await auth.async_login(...)` raises MfaRequired
      (challenge already sent) — catch it, collect the code, and call
      `async_complete_mfa(...)`. No-MFA orgs log straight in.

    A rejected passcode raises MfaInvalidPasscode and leaves the
    challenge in flight, so `async_complete_mfa()` can simply be called
    again with a corrected code. Restarting the login instead would send
    a fresh SMS and invalidate the code the user already has in hand.
    """

    def __init__(
        self,
        okta_host: str,
        saml_signin_path: str = "/Saml/okta-prod/SignIn",
        mfa_factor_type: str = "sms",
    ) -> None:
        self.okta_host: str = okta_host.rstrip("/")
        self.saml_signin_path: str = saml_signin_path
        self.mfa_factor_type: str = mfa_factor_type
        # Set by async_start_mfa so async_complete_mfa can default to the
        # in-flight challenge.
        self._challenge: MfaChallenge | None = None
        # Set when authn succeeds without MFA via async_start_mfa.
        self._session_token: str | None = None

    async def _async_authn(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
    ) -> dict:
        """POST Okta classic /api/v1/authn and return the raw payload."""
        url = f"{self.okta_host}/api/v1/authn"
        async with session.post(
            url, json={"username": username, "password": password}
        ) as response:
            return await response.json(content_type=None)

    async def _async_trigger_challenge(
        self,
        session: aiohttp.ClientSession,
        payload: dict,
    ) -> MfaChallenge:
        """Trigger a factor challenge from an MFA_REQUIRED authn payload."""
        factor = select_mfa_factor(payload, self.mfa_factor_type)
        verify_url = factor["_links"]["verify"]["href"] + "?rememberDevice=true"
        async with session.post(
            verify_url, json={"stateToken": payload["stateToken"]}
        ) as response:
            challenge_payload = await response.json(content_type=None)
        state_token = check_mfa_challenge_response(challenge_payload)
        challenge = MfaChallenge(
            factor_id=factor.get("id", ""),
            factor_type=factor.get("factorType", self.mfa_factor_type),
            verify_url=verify_url,
            state_token=state_token,
            phone_number=factor.get("profile", {}).get("phoneNumber"),
        )
        self._challenge = challenge
        return challenge

    async def async_start_mfa(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
    ) -> MfaChallenge | None:
        """Phase 1: authenticate and trigger the MFA factor challenge.

        Returns the MfaChallenge handle (code is on its way; show
        `challenge.phone_number` to the user), or None when the org did
        not require MFA — in that case the sessionToken is cached and
        async_complete_mfa(..., pass_code=None) (or async_login) finishes
        the flow.
        """
        payload = await self._async_authn(session, username, password)
        if payload.get("status") == "MFA_REQUIRED":
            return await self._async_trigger_challenge(session, payload)
        # SUCCESS (or an error, which check_authn_response raises on).
        self._session_token = check_authn_response(payload)
        self._challenge = None
        return None

    async def async_complete_mfa(
        self,
        session: aiohttp.ClientSession,
        host: str,
        pass_code: str | None,
        challenge: MfaChallenge | None = None,
    ) -> None:
        """Phase 2: verify the passcode and finish the SAML login.

        `challenge` defaults to the one from async_start_mfa()/the
        MfaRequired exception. When async_start_mfa returned None (no MFA
        needed), call with pass_code=None to use the cached sessionToken.

        Failure modes are distinguished so the caller knows whether to
        re-prompt or restart, and the in-flight challenge is only cleared
        once it is known to be spent:

        - `MfaInvalidPasscode`: wrong code. The challenge is LEFT INTACT
          -- call this method again with a corrected code. Do not restart
          authn: that sends a new SMS and invalidates the code the user
          is holding.
        - `MfaChallengeExpired`: the stateToken is dead. Restart from
          async_start_mfa(); a new code will be sent.
        - `AccountLockedOut`: stop; the account needs unlocking at the
          identity provider.
        """
        challenge = challenge or self._challenge
        if challenge is None:
            if self._session_token is None:
                raise InvalidAuth(
                    "No MFA challenge in flight; call async_start_mfa first"
                )
            session_token = self._session_token
            self._session_token = None
        else:
            async with session.post(
                challenge.verify_url,
                json={
                    "stateToken": challenge.state_token,
                    "passCode": pass_code,
                },
            ) as response:
                payload = await response.json(content_type=None)
            # Okta sometimes hands back a rotated stateToken alongside a
            # rejection; keep the challenge usable for the retry.
            if rotated := payload.get("stateToken"):
                challenge.state_token = rotated
            try:
                session_token = check_mfa_verify_response(payload)
            except MfaInvalidPasscode as err:
                # Retryable: keep self._challenge so a bare
                # async_complete_mfa(code) retry still finds it.
                err.challenge = challenge
                raise
            except (MfaChallengeExpired, AccountLockedOut):
                # Spent/dead challenge; a retry would be pointless.
                self._challenge = None
                raise
            # Verified: only now is the challenge consumed.
            self._challenge = None
            self._session_token = None
        await self._async_saml_login(session, host, session_token)

    async def async_login(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
    ) -> None:
        """Login via Okta SAML and set MyMeter session cookies.

        Raises MfaRequired (carrying the already-triggered MfaChallenge)
        when the org enforces MFA; complete with async_complete_mfa().
        """
        challenge = await self.async_start_mfa(session, username, password)
        if challenge is not None:
            raise MfaRequired(challenge)
        session_token = self._session_token
        self._session_token = None
        await self._async_saml_login(session, host, session_token)

    async def _async_saml_login(
        self,
        session: aiohttp.ClientSession,
        host: str,
        session_token: str,
    ) -> None:
        """Exchange an Okta sessionToken for MyMeter session cookies."""
        # Kick off SP-initiated SAML; redirects end on the Okta app URL.
        signin_url = f"{host}{self.saml_signin_path}"
        async with session.get(signin_url) as response:
            app_url = str(response.url)
            await response.read()

        # Replay the app URL with the sessionToken to mint the session.
        separator = "&" if "?" in app_url else "?"
        sso_url = f"{app_url}{separator}sessionToken={session_token}"
        async with session.get(sso_url) as response:
            html = await response.text()
            page_url = str(response.url)

        action, fields = parse_saml_form(html)
        if not action or "SAMLResponse" not in fields:
            # STRIP THE QUERY. When Okta answers the SSO URL without
            # redirecting, `response.url` is still the URL that was
            # requested -- which carries `?sessionToken=...`, a live
            # credential that mints a portal session. This string goes
            # into an exception that consumers log at WARNING/ERROR and
            # that ends up pasted into bug reports.
            raise SamlError(
                "No SAMLResponse auto-submit form returned by Okta "
                f"(page: {URL(page_url).with_query(None)})"
            )

        # POST the SAMLResponse (and RelayState) to MyMeter's ACS URL.
        acs_url = urljoin(page_url, action)
        async with session.post(acs_url, data=fields) as response:
            await response.read()
            if response.status >= 400:
                raise SamlError(
                    f"ACS POST to {acs_url} failed with HTTP {response.status}"
                )
