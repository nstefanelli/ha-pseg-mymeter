"""Offline tests for cookie persistence and auth-bounce detection.

Live-verified behavior (mysmartenergy.nj.pseg.com, 2026-08-03): saved
MyMeter cookies keep working in fresh processes, and dead cookies bounce
authenticated paths to the login form (`LoginEmail` input) or redirect
to /Home/Login or the Okta host.
"""

import asyncio
from pathlib import Path

import pytest

from pymymeter import MyMeter
from pymymeter.parsers import detect_auth_bounce

from .fakes import FakeCookieJar, FakeResponse, FakeSession

FIXTURES = Path(__file__).parent / "fixtures"

HOST = "https://mysmartenergy.nj.pseg.com"
OKTA_HOST = "https://id.example.com"

AUTHENTICATED_DASHBOARD = """
<html><body>
<div id="dashboard">Welcome back</div>
<input name="__RequestVerificationToken" type="hidden" value="CfDJ8FakeDash" />
</body></html>
"""


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


class RecordingAuth:
    """Auth stub that records whether a full login was performed."""

    def __init__(self) -> None:
        self.login_calls = 0

    async def async_login(self, session, host, username, password) -> None:
        self.login_calls += 1


class TestDetectAuthBounce:
    """Signals that saved cookies are no longer valid."""

    def test_login_form_html_is_a_bounce(self):
        html = load_fixture("login_bounce.html")
        assert detect_auth_bounce(html, f"{HOST}/Dashboard") is True

    def test_redirect_to_home_login_is_a_bounce(self):
        assert detect_auth_bounce("", f"{HOST}/Home/Login?ReturnUrl=%2FDashboard")

    def test_redirect_to_okta_host_is_a_bounce(self):
        assert detect_auth_bounce(
            "<html>widget</html>",
            f"{OKTA_HOST}/app/example/sso/saml",
            okta_host=OKTA_HOST,
        )

    def test_authenticated_dashboard_is_not_a_bounce(self):
        assert not detect_auth_bounce(
            AUTHENTICATED_DASHBOARD, f"{HOST}/Dashboard", okta_host=OKTA_HOST
        )

    def test_case_insensitive_login_input(self):
        assert detect_auth_bounce('<INPUT NAME="LoginEmail" type="text">')


class TestCookieFirstLogin:
    """MyMeter.async_login must try saved cookies before credentials."""

    def _meter(self, tmp_path, dashboard_response, jar_loadable=True):
        cookie_file = tmp_path / "cookies.pickle"
        cookie_file.write_bytes(b"fake-jar")
        jar = FakeCookieJar(loadable=jar_loadable)
        session = FakeSession(cookie_jar=jar)
        session.route("GET", "/Dashboard", dashboard_response)
        auth = RecordingAuth()
        meter = MyMeter(
            session,
            "user@example.com",
            "pw",
            host=HOST,
            auth=auth,
            cookie_file=cookie_file,
        )
        return meter, session, auth, jar

    def test_valid_cookies_skip_login_entirely(self, tmp_path):
        meter, session, auth, jar = self._meter(
            tmp_path, FakeResponse(url=f"{HOST}/Dashboard", text=AUTHENTICATED_DASHBOARD)
        )
        run(meter.async_login())
        assert jar.loaded_paths  # jar was loaded from disk
        assert auth.login_calls == 0

    def test_bounced_cookies_fall_back_to_full_login_and_save(self, tmp_path):
        meter, session, auth, jar = self._meter(
            tmp_path,
            FakeResponse(
                url=f"{HOST}/Home/Login?ReturnUrl=%2FDashboard",
                text=load_fixture("login_bounce.html"),
            ),
        )
        run(meter.async_login())
        assert auth.login_calls == 1
        assert jar.saved_paths  # fresh cookies persisted after login

    def test_unreadable_jar_falls_back_to_full_login(self, tmp_path):
        meter, session, auth, jar = self._meter(
            tmp_path,
            FakeResponse(url=f"{HOST}/Dashboard", text=AUTHENTICATED_DASHBOARD),
            jar_loadable=False,
        )
        run(meter.async_login())
        assert auth.login_calls == 1

    def test_missing_cookie_file_goes_straight_to_login(self, tmp_path):
        jar = FakeCookieJar()
        session = FakeSession(cookie_jar=jar)
        auth = RecordingAuth()
        meter = MyMeter(
            session,
            "user@example.com",
            "pw",
            host=HOST,
            auth=auth,
            cookie_file=tmp_path / "never-written.pickle",
        )
        run(meter.async_login())
        assert auth.login_calls == 1
        assert not jar.loaded_paths
        # No dashboard probe without cookies to try.
        assert not session.requests_to("/Dashboard")

    def test_no_cookie_file_configured(self):
        session = FakeSession()
        auth = RecordingAuth()
        meter = MyMeter(session, "user@example.com", "pw", host=HOST, auth=auth)
        run(meter.async_login())
        assert auth.login_calls == 1
        assert not session.cookie_jar.saved_paths
