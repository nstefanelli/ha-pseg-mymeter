"""An offline stand-in for the whole PSE&G portal.

Everything the integration talks to -- the Okta classic authn endpoints,
the factor-verify endpoint, the SAML handshake, and the MyMeter dashboard
and chart endpoints -- is replayed here from the same trimmed live
captures the library suite uses.

The point of driving the *real* client against a fake transport, rather
than mocking `MyMeter`, is that it makes the SMS-count assertions
meaningful: `authn_calls` and `challenge_calls` count actual HTTP
requests, so a test can prove that a mistyped passcode did not send a
second text message.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiohttp
from yarl import URL

from custom_components.pseg_mymeter.const import OKTA_HOST, PSEG_HOST
from custom_components.pseg_mymeter.pymymeter.const import UsageType

from ..fakes import FakeResponse, FakeSession

FIXTURES = Path(__file__).parent.parent / "fixtures"

APP_URL = f"{OKTA_HOST}/app/psegnjb2c_mymeter_1/exk000000fake/sso/saml"
ACS_URL = f"{PSEG_HOST}/Saml/okta-prod/AssertionConsumerService"

VALID_PASSCODE = "123456"

ERROR_INVALID_PASSCODE = {
    "errorCode": "E0000068",
    "errorSummary": "Invalid Passcode/Answer",
}
ERROR_INVALID_TOKEN = {
    "errorCode": "E0000011",
    "errorSummary": "Invalid token provided",
}


def load_json(name: str) -> Any:
    """Load a captured portal fixture as JSON."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def load_text(name: str) -> str:
    """Load a captured portal fixture as text."""
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakePortal:
    """Shared portal state behind one or more fake aiohttp sessions."""

    def __init__(
        self,
        *,
        logged_in: bool = False,
        chartdata: str = "chartdata_electric.json",
        cost_chartdata: str | None = None,
        passcode: str = VALID_PASSCODE,
        mfa_required: bool = True,
    ) -> None:
        """Configure the portal's behaviour for one test."""
        self.logged_in = logged_in
        self.chartdata = chartdata
        self.cost_chartdata = cost_chartdata
        self.passcode = passcode
        self.mfa_required = mfa_required

        # Counted so tests can assert "no second SMS".
        self.authn_calls = 0
        self.challenge_calls = 0
        self.passcode_attempts: list[str] = []

        # Lets a test inject a specific Okta failure body.
        self.verify_error: dict[str, Any] | None = None
        self.authn_response: dict[str, Any] | None = None
        # Raw body to serve from /Dashboard/ChartData instead of a
        # fixture, for the malformed-payload paths (not JSON at all, or
        # valid JSON that is not an object).
        self.chartdata_body: str | None = None

        self.sessions: list[FakeSession] = []
        self._last_usage_type: str | None = None
        # Raw `UsageInterval` form value of the most recent chart
        # configure, so a test can prove which granularity was asked for
        # rather than inferring it from the data that came back.
        self.last_usage_interval: str | None = None
        # (Start, End) of every chart configure, as the `%Y-%m-%d`
        # strings the portal is actually sent -- so a test can measure
        # the window that was requested rather than the window the code
        # says it computes.
        self.chart_windows: list[tuple[str, str]] = []

    # -- session construction ----------------------------------------

    def make_session(self) -> FakeSession:
        """Build a fake aiohttp session wired to this portal.

        Each call gets its own real `aiohttp.CookieJar`, because the
        integration serializes and restores that jar for real -- sharing
        one between the config flow and the coordinator would make the
        cookie-handover tests prove nothing.
        """
        session = FakeSession(cookie_jar=aiohttp.CookieJar(quote_cookie=False))
        self._route(session)
        self.sessions.append(session)
        return session

    def _route(self, session: FakeSession) -> None:
        session.route("POST", "/api/v1/authn", self._authn)
        session.route("POST", "/factors/sms0000000000000fake/verify", self._verify)
        session.route("GET", "/Saml/okta-prod/SignIn", FakeResponse(url=APP_URL))
        session.route("GET", "/sso/saml", self._sso)
        session.route(
            "POST", "/AssertionConsumerService", self._make_acs_handler(session)
        )
        session.route("GET", "/Dashboard/SetServiceType", self._dashboard)
        session.route("GET", "/Dashboard/ChartData", self._chart_data)
        session.route("POST", "/Dashboard/Chart/", self._chart_configure)
        session.route("GET", "/Dashboard", self._dashboard)

    # -- Okta --------------------------------------------------------

    def _authn(self, url: str, **kwargs: Any) -> FakeResponse:
        self.authn_calls += 1
        if self.authn_response is not None:
            return FakeResponse(json_data=self.authn_response, status=403)
        if not self.mfa_required:
            return FakeResponse(json_data=load_json("mfa_verify_success.json"))
        return FakeResponse(json_data=load_json("authn_mfa_required.json"))

    def _verify(self, url: str, **kwargs: Any) -> FakeResponse:
        body = kwargs.get("json", {})
        if "passCode" not in body:
            # No passcode means "send me a code", i.e. exactly one SMS.
            self.challenge_calls += 1
            return FakeResponse(json_data=load_json("mfa_challenge.json"))
        self.passcode_attempts.append(body["passCode"])
        if self.verify_error is not None:
            return FakeResponse(json_data=self.verify_error, status=403)
        if body["passCode"] == self.passcode:
            return FakeResponse(json_data=load_json("mfa_verify_success.json"))
        return FakeResponse(json_data=ERROR_INVALID_PASSCODE, status=403)

    def _sso(self, url: str, **kwargs: Any) -> FakeResponse:
        return FakeResponse(url=APP_URL, text=load_text("okta_saml_form.html"))

    def _make_acs_handler(self, session: FakeSession):
        def _acs(url: str, **kwargs: Any) -> FakeResponse:
            self.logged_in = True
            # A real ACS POST leaves MyMeter session cookies behind; the
            # integration persists exactly these.
            session.cookie_jar.update_cookies(
                {"MyMeterSession": "fake-session-value"},
                response_url=URL(PSEG_HOST),
            )
            return FakeResponse(url=f"{PSEG_HOST}/Dashboard")

        return _acs

    # -- MyMeter -----------------------------------------------------

    def _dashboard(self, url: str, **kwargs: Any) -> FakeResponse:
        if not self.logged_in:
            return FakeResponse(
                url=f"{PSEG_HOST}/Home/Login", text=load_text("login_bounce.html")
            )
        return FakeResponse(
            url=f"{PSEG_HOST}/Dashboard", text=load_text("service_buttons.html")
        )

    def _chart_configure(self, url: str, **kwargs: Any) -> FakeResponse:
        form = kwargs.get("data") or {}
        self._last_usage_type = form.get("UsageType")
        self.last_usage_interval = form.get("UsageInterval")
        self.chart_windows.append((form.get("Start"), form.get("End")))
        widget = load_text("service_buttons.html")
        envelope = {
            "AjaxResults": [
                {"Identifier": "#ajaxContent", "Action": "Replace", "Value": widget}
            ],
            "Data": None,
        }
        return FakeResponse(text=json.dumps(envelope))

    def _chart_data(self, url: str, **kwargs: Any) -> FakeResponse:
        if self.chartdata_body is not None:
            return FakeResponse(text=self.chartdata_body)
        if self._last_usage_type == UsageType.COST:
            if self.cost_chartdata is None:
                return FakeResponse(text=json.dumps({"Data": {"series": []}}))
            return FakeResponse(text=load_text(self.cost_chartdata))
        return FakeResponse(text=load_text(self.chartdata))
