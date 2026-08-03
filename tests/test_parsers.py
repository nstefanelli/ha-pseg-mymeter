"""Offline unit tests for the pure parsing helpers."""

from pathlib import Path

import pytest

from pymymeter.const import Service
from pymymeter.exceptions import InvalidAuth, OktaAuthError
from pymymeter.parsers import (
    check_authn_response,
    parse_saml_form,
    parse_service_options,
    parse_verification_token,
)

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    """Read a fixture file."""
    return (FIXTURES / name).read_text(encoding="utf-8")


class TestParseVerificationToken:
    """Tests for the __RequestVerificationToken regex."""

    def test_token_found(self):
        html = load_fixture("landing_snippet.html")
        token = parse_verification_token(html)
        assert token == "CfDJ8FakeTokenValue123-abc_XYZ:0123456789"

    def test_token_missing(self):
        assert parse_verification_token("<html><body>no token</body></html>") is None

    def test_token_attribute_order(self):
        # value before name should not match (regex expects name first),
        # but the standard MyMeter markup puts name first.
        html = '<input name="__RequestVerificationToken" type="hidden" value="abc123" />'
        assert parse_verification_token(html) == "abc123"


class TestParseSamlForm:
    """Tests for the Okta auto-submit SAMLResponse form parser."""

    def test_okta_auto_submit_form(self):
        html = load_fixture("okta_saml_form.html")
        action, fields = parse_saml_form(html)
        # bs4 decodes the HTML-entity-escaped action Okta emits.
        assert action == (
            "https://mysmartenergy.nj.pseg.com/Saml/okta-prod/AssertionConsumerService"
        )
        assert fields["SAMLResponse"].startswith("PHNhbWxwOlJlc3BvbnNl")
        assert fields["RelayState"] == "/Dashboard"

    def test_ignores_forms_without_samlresponse(self):
        html = """
        <form action="/search"><input name="q" value="x"/></form>
        <form action="/acs" method="post">
            <input name="SAMLResponse" value="Zm9v"/>
        </form>
        """
        action, fields = parse_saml_form(html)
        assert action == "/acs"
        assert fields == {"SAMLResponse": "Zm9v"}

    def test_no_form(self):
        action, fields = parse_saml_form("<html><body>login widget</body></html>")
        assert action is None
        assert fields == {}

    def test_input_without_value(self):
        html = '<form action="/acs"><input name="SAMLResponse"/></form>'
        action, fields = parse_saml_form(html)
        assert action == "/acs"
        assert fields == {"SAMLResponse": ""}


class TestParseServiceOptions:
    """Tests for the setServiceTypeChartButton service enumerator."""

    def test_live_widget_markup(self):
        html = load_fixture("service_buttons.html")
        services = parse_service_options(html)
        assert services == [
            Service(service_type="1", label="Electric", active=False),
            Service(service_type="4", label="Natural Gas", active=True),
            Service(service_type="23", label="Billing", active=False),
        ]

    def test_no_selector(self):
        assert parse_service_options("<html><body></body></html>") == []


class TestCheckAuthnResponse:
    """Tests for the Okta /api/v1/authn response handling."""

    def test_success_returns_session_token(self):
        payload = {
            "status": "SUCCESS",
            "sessionToken": "20111DuMmYtOkEn",
            "expiresAt": "2026-08-03T12:00:00.000Z",
        }
        assert check_authn_response(payload) == "20111DuMmYtOkEn"

    def test_success_without_token_raises(self):
        with pytest.raises(OktaAuthError) as excinfo:
            check_authn_response({"status": "SUCCESS"})
        assert excinfo.value.status == "SUCCESS"

    def test_bad_credentials_raises_invalid_auth(self):
        # Okta classic returns an error body (no `status`) on bad creds.
        payload = {
            "errorCode": "E0000004",
            "errorSummary": "Authentication failed",
            "errorLink": "E0000004",
            "errorId": "oaeXYZ",
            "errorCauses": [],
        }
        with pytest.raises(InvalidAuth) as excinfo:
            check_authn_response(payload)
        assert not isinstance(excinfo.value, OktaAuthError)
        assert "E0000004" in str(excinfo.value)

    def test_mfa_required_raises_with_status_and_factors(self):
        payload = {
            "status": "MFA_REQUIRED",
            "_embedded": {
                "factors": [
                    {
                        "id": "sms123",
                        "factorType": "sms",
                        "provider": "OKTA",
                        "profile": {"phoneNumber": "+1 XXX-XXX-1234"},
                    },
                    {
                        "id": "email456",
                        "factorType": "email",
                        "provider": "OKTA",
                    },
                ]
            },
        }
        with pytest.raises(OktaAuthError) as excinfo:
            check_authn_response(payload)
        err = excinfo.value
        assert err.status == "MFA_REQUIRED"
        assert [f["factorType"] for f in err.factors] == ["sms", "email"]
        assert "MFA_REQUIRED" in str(err)
        assert "sms" in str(err)

    def test_locked_out_raises(self):
        with pytest.raises(OktaAuthError) as excinfo:
            check_authn_response({"status": "LOCKED_OUT"})
        assert excinfo.value.status == "LOCKED_OUT"
        assert excinfo.value.factors == []
