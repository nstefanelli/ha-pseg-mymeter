"""Offline tests for the Okta MFA challenge/complete state machine.

Fixture JSONs mirror the live shapes captured against
id.myaccount.pseg.com (Okta classic engine) on 2026-08-03, with all
identifiers replaced by obviously fake values.
"""

import asyncio
import json
from pathlib import Path

import pytest

from pymymeter.auth import MfaChallenge, OktaSamlAuth
from pymymeter.exceptions import (
    AccountLockedOut,
    InvalidAuth,
    MfaChallengeExpired,
    MfaInvalidPasscode,
    MfaRequired,
    OktaAuthError,
    SamlError,
)
from pymymeter.parsers import (
    check_mfa_challenge_response,
    check_mfa_verify_response,
    select_mfa_factor,
)

from .fakes import FakeResponse, FakeSession

FIXTURES = Path(__file__).parent / "fixtures"

OKTA_HOST = "https://id.example.com"
HOST = "https://mysmartenergy.nj.pseg.com"
APP_URL = f"{OKTA_HOST}/app/exampleapp/exk000000fake/sso/saml"
ACS_URL = f"{HOST}/Saml/okta-prod/AssertionConsumerService"


def load_json(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def make_auth(**kwargs) -> OktaSamlAuth:
    return OktaSamlAuth(okta_host=OKTA_HOST, **kwargs)


def route_saml_endpoints(session: FakeSession) -> None:
    """Register the post-authn SAML handshake endpoints."""
    session.route(
        "GET", "/Saml/okta-prod/SignIn", FakeResponse(url=APP_URL)
    )
    session.route(
        "GET",
        "/sso/saml",
        FakeResponse(url=APP_URL, text=load_text("okta_saml_form.html")),
    )
    session.route("POST", "/AssertionConsumerService", FakeResponse(url=f"{HOST}/"))


class TestStartMfa:
    """Phase 1: authn -> MFA_REQUIRED -> factor challenge."""

    def test_sms_challenge_triggered(self):
        session = FakeSession()
        session.route(
            "POST", "/api/v1/authn", FakeResponse(json_data=load_json("authn_mfa_required.json"))
        )
        session.route(
            "POST",
            "/factors/sms0000000000000fake/verify",
            FakeResponse(json_data=load_json("mfa_challenge.json")),
        )

        auth = make_auth()
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))

        assert isinstance(challenge, MfaChallenge)
        assert challenge.factor_type == "sms"
        assert challenge.phone_number == "+1 XXX-XXX-1234"
        # The passcode verification must use the NEW stateToken from the
        # MFA_CHALLENGE response, not the authn one.
        assert challenge.state_token == "00FakeStateTokenFromChallenge"

        # The challenge POST targets the factor's verify link with
        # rememberDevice=true and carries the authn stateToken.
        (method, url, kwargs) = session.requests_to("/verify")[0]
        assert url.endswith("?rememberDevice=true")
        assert kwargs["json"] == {"stateToken": "00FakeStateTokenFromAuthn"}

    def test_factor_type_selectable(self):
        session = FakeSession()
        session.route(
            "POST", "/api/v1/authn", FakeResponse(json_data=load_json("authn_mfa_required.json"))
        )
        session.route(
            "POST",
            "/factors/emf0000000000000fake/verify",
            FakeResponse(json_data=load_json("mfa_challenge.json")),
        )

        auth = make_auth(mfa_factor_type="email")
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))
        assert challenge.factor_type == "email"
        assert challenge.phone_number is None

    def test_no_mfa_org_returns_none(self):
        session = FakeSession()
        session.route(
            "POST",
            "/api/v1/authn",
            FakeResponse(json_data=load_json("mfa_verify_success.json")),
        )
        auth = make_auth()
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))
        assert challenge is None

    def test_bad_credentials_raise_invalid_auth(self):
        session = FakeSession()
        session.route(
            "POST",
            "/api/v1/authn",
            FakeResponse(
                json_data={
                    "errorCode": "E0000004",
                    "errorSummary": "Authentication failed",
                },
                status=401,
            ),
        )
        auth = make_auth()
        with pytest.raises(InvalidAuth):
            run(auth.async_start_mfa(session, "user@example.com", "wrong"))


class TestCompleteMfa:
    """Phase 2: passcode verify -> sessionToken -> SAML handshake."""

    def _challenged_auth_and_session(self):
        session = FakeSession()
        session.route(
            "POST", "/api/v1/authn", FakeResponse(json_data=load_json("authn_mfa_required.json"))
        )
        session.route(
            "POST",
            "/factors/sms0000000000000fake/verify",
            self._verify_dispatch,
        )
        route_saml_endpoints(session)
        auth = make_auth()
        return auth, session

    @staticmethod
    def _verify_dispatch(url, **kwargs):
        body = kwargs.get("json", {})
        if "passCode" not in body:
            return FakeResponse(json_data=load_json("mfa_challenge.json"))
        if body["passCode"] == "123456":
            return FakeResponse(json_data=load_json("mfa_verify_success.json"))
        return FakeResponse(
            json_data={
                "errorCode": "E0000068",
                "errorSummary": "Invalid Passcode/Answer",
            },
            status=403,
        )

    def test_complete_runs_full_saml_flow(self):
        auth, session = self._challenged_auth_and_session()
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))

        run(auth.async_complete_mfa(session, HOST, "123456", challenge))

        # The passcode verify reused the challenge stateToken.
        verify_calls = session.requests_to("/verify")
        assert verify_calls[-1][2]["json"] == {
            "stateToken": "00FakeStateTokenFromChallenge",
            "passCode": "123456",
        }
        # The Okta app URL was replayed with the minted sessionToken.
        sso_calls = session.requests_to("sessionToken=")
        assert sso_calls, "expected app URL replay with sessionToken"
        assert "sessionToken=20111FakeSessionToken" in sso_calls[0][1]
        # The SAMLResponse was POSTed to the ACS URL.
        acs_calls = session.requests_to("/AssertionConsumerService")
        assert "SAMLResponse" in acs_calls[0][2]["data"]

    def test_complete_defaults_to_inflight_challenge(self):
        auth, session = self._challenged_auth_and_session()
        run(auth.async_start_mfa(session, "user@example.com", "pw"))
        # No explicit challenge passed; falls back to the stored one.
        run(auth.async_complete_mfa(session, HOST, "123456"))
        assert session.requests_to("/AssertionConsumerService")

    def test_wrong_passcode_raises_invalid_auth(self):
        auth, session = self._challenged_auth_and_session()
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))
        with pytest.raises(InvalidAuth):
            run(auth.async_complete_mfa(session, HOST, "999999", challenge))

    def test_complete_without_challenge_raises(self):
        auth = make_auth()
        with pytest.raises(InvalidAuth):
            run(auth.async_complete_mfa(FakeSession(), HOST, "123456"))


class TestSamlErrorRedaction:
    """An Okta sessionToken must never reach a log line."""

    def test_the_session_token_is_stripped_from_the_error(self):
        """`response.url` carries the token when Okta does not redirect.

        The SSO URL is `<app_url>?sessionToken=<live credential>`. When
        Okta answers it directly instead of redirecting, `response.url`
        is still that URL -- and it went verbatim into a `SamlError`
        that consumers log at WARNING/ERROR and users paste into bug
        reports. The token mints a portal session on its own.
        """
        session = FakeSession()
        session.route(
            "POST",
            "/api/v1/authn",
            FakeResponse(json_data=load_json("mfa_verify_success.json")),
        )
        session.route("GET", "/Saml/okta-prod/SignIn", FakeResponse(url=APP_URL))
        session.route(
            "GET",
            "/sso/saml",
            lambda url, **kwargs: FakeResponse(url=url, text="<html>no form</html>"),
        )

        auth = make_auth()
        with pytest.raises(SamlError) as excinfo:
            run(auth.async_login(session, HOST, "user@example.com", "pw"))

        message = str(excinfo.value)
        assert "sessionToken" not in message
        assert "20111FakeSessionToken" not in message
        # ...while still naming the page, which is the diagnostic value.
        assert APP_URL in message


class TestLoginRaisesMfaRequired:
    """async_login stays usable for no-MFA orgs, raises typed exc otherwise."""

    def test_login_raises_with_challenge_handle(self):
        session = FakeSession()
        session.route(
            "POST", "/api/v1/authn", FakeResponse(json_data=load_json("authn_mfa_required.json"))
        )
        session.route(
            "POST",
            "/factors/sms0000000000000fake/verify",
            FakeResponse(json_data=load_json("mfa_challenge.json")),
        )
        auth = make_auth()
        with pytest.raises(MfaRequired) as excinfo:
            run(auth.async_login(session, HOST, "user@example.com", "pw"))
        err = excinfo.value
        assert isinstance(err, OktaAuthError)
        assert err.status == "MFA_REQUIRED"
        assert err.challenge.factor_type == "sms"
        assert err.challenge.phone_number == "+1 XXX-XXX-1234"
        # The challenge was already triggered (SMS sent) before raising.
        assert session.requests_to("/verify")

    def test_login_no_mfa_completes_saml(self):
        session = FakeSession()
        session.route(
            "POST",
            "/api/v1/authn",
            FakeResponse(json_data=load_json("mfa_verify_success.json")),
        )
        route_saml_endpoints(session)
        auth = make_auth()
        run(auth.async_login(session, HOST, "user@example.com", "pw"))
        assert session.requests_to("/AssertionConsumerService")


class TestMfaParsers:
    """Pure-function coverage for the MFA payload helpers."""

    def test_select_mfa_factor_missing_type(self):
        payload = load_json("authn_mfa_required.json")
        with pytest.raises(OktaAuthError) as excinfo:
            select_mfa_factor(payload, "push")
        assert "sms" in str(excinfo.value)  # lists enrolled factors

    def test_select_mfa_factor_picks_requested(self):
        payload = load_json("authn_mfa_required.json")
        assert select_mfa_factor(payload, "call")["id"] == "clf0000000000000fake"

    def test_check_mfa_challenge_response_ok(self):
        payload = load_json("mfa_challenge.json")
        assert check_mfa_challenge_response(payload) == "00FakeStateTokenFromChallenge"

    def test_check_mfa_challenge_response_unexpected_status(self):
        with pytest.raises(OktaAuthError):
            check_mfa_challenge_response({"status": "MFA_REQUIRED"})

    def test_check_mfa_challenge_response_error_body(self):
        with pytest.raises(InvalidAuth):
            check_mfa_challenge_response(
                {"errorCode": "E0000011", "errorSummary": "Invalid token provided"}
            )


class TestMfaFailureModes:
    """Review finding S4: challenge state must survive a wrong passcode.

    Upstream cleared `self._challenge` *before* knowing whether verify
    succeeded, so a wrong-code retry had nothing to retry against and the
    caller had to re-run authn -- which sends a NEW SMS and invalidates
    the code the user is still holding. The three failure modes must now
    be distinguishable and only the terminal ones consume the challenge.
    """

    ERROR_INVALID_PASSCODE = {
        "errorCode": "E0000068",
        "errorSummary": "Invalid Passcode/Answer",
    }
    ERROR_INVALID_TOKEN = {
        "errorCode": "E0000011",
        "errorSummary": "Invalid token provided",
    }

    def _session(self, verify_dispatch):
        session = FakeSession()
        session.route(
            "POST",
            "/api/v1/authn",
            FakeResponse(json_data=load_json("authn_mfa_required.json")),
        )
        session.route(
            "POST", "/factors/sms0000000000000fake/verify", verify_dispatch
        )
        route_saml_endpoints(session)
        return session, make_auth()

    @staticmethod
    def _challenge_calls(session) -> list:
        """Factor-verify calls that carry no passcode == 'send me a code'."""
        return [
            call
            for call in session.requests_to("/verify")
            if "passCode" not in call[2].get("json", {})
        ]

    def test_wrong_passcode_is_retryable_and_keeps_the_challenge(self):
        attempts: list[str] = []

        def verify(url, **kwargs):
            body = kwargs.get("json", {})
            if "passCode" not in body:
                return FakeResponse(json_data=load_json("mfa_challenge.json"))
            attempts.append(body["passCode"])
            if body["passCode"] == "123456":
                return FakeResponse(json_data=load_json("mfa_verify_success.json"))
            return FakeResponse(json_data=self.ERROR_INVALID_PASSCODE, status=403)

        session, auth = self._session(verify)
        challenge = run(auth.async_start_mfa(session, "user@example.com", "pw"))

        with pytest.raises(MfaInvalidPasscode) as excinfo:
            run(auth.async_complete_mfa(session, HOST, "999999"))
        # The exception hands the caller the still-live challenge back.
        assert excinfo.value.challenge is challenge
        assert isinstance(excinfo.value, InvalidAuth)

        # Retry with the correct code, WITHOUT passing the challenge:
        # the in-flight one must still be there.
        run(auth.async_complete_mfa(session, HOST, "123456"))

        assert attempts == ["999999", "123456"]
        assert session.requests_to("/AssertionConsumerService")
        # Crucially: only one challenge was ever triggered, so the user's
        # original SMS code stayed valid -- no second code was sent.
        assert len(self._challenge_calls(session)) == 1
        # ...and authn was not re-run either (the factor verify URLs sit
        # under /api/v1/authn/factors/..., so match the endpoint exactly).
        authn_calls = [
            call
            for call in session.calls
            if call[1].endswith("/api/v1/authn")
        ]
        assert len(authn_calls) == 1

    def test_successful_verify_consumes_the_challenge(self):
        def verify(url, **kwargs):
            if "passCode" not in kwargs.get("json", {}):
                return FakeResponse(json_data=load_json("mfa_challenge.json"))
            return FakeResponse(json_data=load_json("mfa_verify_success.json"))

        session, auth = self._session(verify)
        run(auth.async_start_mfa(session, "user@example.com", "pw"))
        run(auth.async_complete_mfa(session, HOST, "123456"))
        # Challenge spent: a further bare completion has nothing to use.
        with pytest.raises(InvalidAuth):
            run(auth.async_complete_mfa(session, HOST, "123456"))

    def test_expired_state_token_requires_restarting_authn(self):
        def verify(url, **kwargs):
            if "passCode" not in kwargs.get("json", {}):
                return FakeResponse(json_data=load_json("mfa_challenge.json"))
            return FakeResponse(json_data=self.ERROR_INVALID_TOKEN, status=403)

        session, auth = self._session(verify)
        run(auth.async_start_mfa(session, "user@example.com", "pw"))

        with pytest.raises(MfaChallengeExpired) as excinfo:
            run(auth.async_complete_mfa(session, HOST, "123456"))
        assert excinfo.value.status == "EXPIRED"
        assert not isinstance(excinfo.value, MfaInvalidPasscode)
        # The dead challenge was dropped, so a bare retry cannot silently
        # reuse it -- the caller is forced back through async_start_mfa.
        with pytest.raises(InvalidAuth) as retry:
            run(auth.async_complete_mfa(session, HOST, "123456"))
        assert not isinstance(retry.value, MfaChallengeExpired)

    def test_locked_out_raises_its_own_exception(self):
        def verify(url, **kwargs):
            if "passCode" not in kwargs.get("json", {}):
                return FakeResponse(json_data=load_json("mfa_challenge.json"))
            return FakeResponse(json_data={"status": "LOCKED_OUT"}, status=403)

        session, auth = self._session(verify)
        run(auth.async_start_mfa(session, "user@example.com", "pw"))

        with pytest.raises(AccountLockedOut) as excinfo:
            run(auth.async_complete_mfa(session, HOST, "123456"))
        assert excinfo.value.status == "LOCKED_OUT"
        assert not isinstance(excinfo.value, MfaInvalidPasscode)
        assert not isinstance(excinfo.value, MfaChallengeExpired)

    def test_locked_out_at_authn_raises_account_locked_out(self):
        session = FakeSession()
        session.route(
            "POST", "/api/v1/authn", FakeResponse(json_data={"status": "LOCKED_OUT"})
        )
        auth = make_auth()
        with pytest.raises(AccountLockedOut):
            run(auth.async_start_mfa(session, "user@example.com", "pw"))

    def test_rotated_state_token_is_adopted_for_the_retry(self):
        """Okta may rotate the stateToken alongside a rejection."""
        seen_tokens: list[str] = []

        def verify(url, **kwargs):
            body = kwargs.get("json", {})
            if "passCode" not in body:
                return FakeResponse(json_data=load_json("mfa_challenge.json"))
            seen_tokens.append(body["stateToken"])
            if len(seen_tokens) == 1:
                return FakeResponse(
                    json_data={**self.ERROR_INVALID_PASSCODE, "stateToken": "00Rotated"},
                    status=403,
                )
            return FakeResponse(json_data=load_json("mfa_verify_success.json"))

        session, auth = self._session(verify)
        run(auth.async_start_mfa(session, "user@example.com", "pw"))
        with pytest.raises(MfaInvalidPasscode):
            run(auth.async_complete_mfa(session, HOST, "999999"))
        run(auth.async_complete_mfa(session, HOST, "123456"))
        assert seen_tokens == ["00FakeStateTokenFromChallenge", "00Rotated"]


class TestCheckMfaVerifyResponse:
    """Pure-function classification of passcode-verify responses."""

    def test_success(self):
        assert (
            check_mfa_verify_response(load_json("mfa_verify_success.json"))
            == "20111FakeSessionToken"
        )

    def test_success_without_session_token(self):
        with pytest.raises(OktaAuthError):
            check_mfa_verify_response({"status": "SUCCESS"})

    def test_invalid_passcode(self):
        with pytest.raises(MfaInvalidPasscode) as excinfo:
            check_mfa_verify_response(
                {"errorCode": "E0000068", "errorSummary": "Invalid Passcode/Answer"}
            )
        assert "E0000068" in str(excinfo.value)

    def test_invalid_state_token(self):
        with pytest.raises(MfaChallengeExpired):
            check_mfa_verify_response(
                {"errorCode": "E0000011", "errorSummary": "Invalid token provided"}
            )

    def test_locked_out_error_code(self):
        with pytest.raises(AccountLockedOut):
            check_mfa_verify_response(
                {"errorCode": "E0000069", "errorSummary": "User Locked out"}
            )

    def test_locked_out_status(self):
        with pytest.raises(AccountLockedOut):
            check_mfa_verify_response({"status": "LOCKED_OUT"})

    def test_still_challenging_is_retryable(self):
        with pytest.raises(MfaInvalidPasscode):
            check_mfa_verify_response({"status": "MFA_CHALLENGE"})

    def test_other_status(self):
        with pytest.raises(OktaAuthError) as excinfo:
            check_mfa_verify_response({"status": "PASSWORD_EXPIRED"})
        assert excinfo.value.status == "PASSWORD_EXPIRED"

    def test_unknown_error_body(self):
        with pytest.raises(InvalidAuth) as excinfo:
            check_mfa_verify_response(
                {"errorCode": "E0000999", "errorSummary": "Something else"}
            )
        assert not isinstance(excinfo.value, OktaAuthError)
