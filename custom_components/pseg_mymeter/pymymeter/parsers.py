"""Pure HTML/JSON parsing helpers for pymymeter.

These functions are free of I/O so they can be unit tested offline.
"""

import re
from typing import Any, Optional

from bs4 import BeautifulSoup

from .const import Service

# Regex to find the hidden `__RequestVerificationToken` input on a
# MyMeter page and capture its `value` attribute.
TOKEN_REGEX = r"<input[^>]*name=\"__RequestVerificationToken\"[^>]*value=\"(.*?)\""

# The MyMeter login form's email input (id and name are both
# "LoginEmail" on the live PSEG portal); its presence on a page that
# should be authenticated means the session bounced back to login.
LOGIN_INPUT_REGEX = re.compile(r"<input[^>]*(?:name|id)=\"LoginEmail\"", re.IGNORECASE)


def detect_auth_bounce(
    html: str,
    url: str = "",
    okta_host: Optional[str] = None,
) -> bool:
    """Return True when a supposedly-authenticated request hit the login wall.

    Verified live against mysmartenergy.nj.pseg.com (2026-08-03): with
    dead/expired cookies, authenticated paths redirect to /Home/Login (or
    out to the Okta host) and render the login form containing the
    `LoginEmail` input. Any of these signals means the saved cookies are
    no longer valid and a full login is required.
    """
    if "/Home/Login" in url:
        return True
    if okta_host and url.startswith(okta_host.rstrip("/")):
        return True
    return bool(LOGIN_INPUT_REGEX.search(html))


def parse_verification_token(text: str) -> str | None:
    """Extract the __RequestVerificationToken value from a MyMeter page."""
    match = re.search(TOKEN_REGEX, text, flags=re.DOTALL)
    if match:
        return match.group(1)

    return None


def parse_saml_form(html: str) -> tuple[Optional[str], dict[str, str]]:
    """Parse an IdP auto-submit form containing a SAMLResponse.

    Okta (and other SAML IdPs) return an HTML page with a form that
    auto-submits via JavaScript. The form's `action` is the SP's ACS URL
    and its hidden inputs carry `SAMLResponse` (and usually `RelayState`).

    Returns a tuple of (action_url, fields). `action_url` may be relative
    and should be resolved against the page URL. If no form containing a
    `SAMLResponse` input is found, returns (None, {}).
    """
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        fields: dict[str, str] = {}
        for input_el in form.find_all("input"):
            name = input_el.get("name")
            if name:
                fields[name] = input_el.get("value", "")
        if "SAMLResponse" in fields:
            return form.get("action"), fields

    return None, {}


def extract_ajax_html(payload: dict[str, Any]) -> str:
    """Concatenate the widget HTML fragments from an AjaxResults envelope.

    /Dashboard/Chart/ responds with a JSON envelope
    `{"AjaxResults": [{"Identifier", "Action", "Value"}, ...], ...}`
    where each `Value` holds a widget HTML fragment (live-verified
    against PSEG NJ MySmartEnergy, 2026-08-03).
    """
    results = payload.get("AjaxResults") or []
    return "\n".join(str(result.get("Value") or "") for result in results)


def parse_service_options(html: str) -> list[Service]:
    """Enumerate available services from dashboard/chart-widget HTML.

    Live-verified markup (PSEG NJ, 2026-08-03): the service switcher is a
    list of `<li class="setServiceTypeChartButton" data-value="N">` items
    (Electric=1, Natural Gas=4, Billing=23) whose click handler navigates
    to /Dashboard/SetServiceType?ServiceType=N. The active service also
    carries the `current` class. The widget can appear multiple times in
    one AjaxResults envelope, so entries are de-duplicated by value.
    """
    soup = BeautifulSoup(html, "html.parser")
    services: list[Service] = []
    seen: set[str] = set()
    for el in soup.find_all(class_="setServiceTypeChartButton"):
        value = el.get("data-value")
        if value is None:
            continue
        value = str(value)
        if value in seen:
            continue
        seen.add(value)
        services.append(
            Service(
                service_type=value,
                label=el.get_text(strip=True) or value,
                active="current" in (el.get("class") or []),
            )
        )
    return services


# Consumption <option> label, e.g. "Consumption (CCF)" / "Consumption (kWh)".
CONSUMPTION_UNIT_REGEX = re.compile(r"Consumption \(([^)]+)\)")


def parse_consumption_unit(html: str) -> str | None:
    """Extract the consumption unit from the chart widget's UsageType select."""
    match = CONSUMPTION_UNIT_REGEX.search(html)
    return match.group(1) if match else None


# A meter/account number inside a series name, e.g.
# "000000012345 (PGBRSGH)" or "Meter #000000098765 (Residential Service (RS))".
METER_SERIES_NAME_REGEX = re.compile(r"\d{6,}")


def select_meter_series(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Pick the named meter series from a /Dashboard/ChartData payload.

    Live-verified series shapes (PSEG NJ, 2026-08-03):
    - an unnamed aggregate (`name` null, `visible` false),
    - the meter series, named with a meter/account number, e.g.
      "000000012345 (PGBRSGH)" for gas or
      "Meter #000000098765 (Residential Service (RS))" for electric,
    - "Temperature",
    - "Gas Marker"/"Energy Marker" annotation series.

    Selection rule: a visible, named series whose name contains a
    meter/account number pattern, excluding Temperature and *Marker.
    Returns None when no such series exists.
    """
    for series in payload.get("Data", {}).get("series") or []:
        name = series.get("name")
        if not name or not series.get("visible"):
            continue
        if name == "Temperature" or name.endswith("Marker"):
            continue
        if METER_SERIES_NAME_REGEX.search(name):
            return series
    return None


def parse_series_points(series: dict[str, Any]) -> list[tuple[int, float]]:
    """Normalize a ChartData series to (epoch_ms, value) tuples.

    Points come in two live-observed shapes: `[epoch_ms, value_or_null]`
    pairs, and dicts like `{"x": epoch_ms, "y": value_or_null, ...}`
    (billing reads add an `hs` period and Temperature adds `tr`).
    Null values (meter gaps) are skipped.
    """
    points: list[tuple[int, float]] = []
    for point in series.get("data") or []:
        if isinstance(point, dict):
            timestamp, value = point.get("x"), point.get("y")
        else:
            if len(point) < 2:
                continue
            timestamp, value = point[0], point[1]
        if timestamp is None or value is None:
            continue
        points.append((int(timestamp), float(value)))
    return points


def check_authn_response(payload: dict[str, Any]) -> str:
    """Validate an Okta classic /api/v1/authn response and return the sessionToken.

    Raises InvalidAuth for credential failures (Okta returns an errorCode /
    errorSummary body with no `status` field, e.g. E0000004) and
    OktaAuthError for any non-SUCCESS transaction state (MFA_REQUIRED,
    LOCKED_OUT, PASSWORD_EXPIRED, ...), carrying the status and any
    enrolled factor info.
    """
    from .exceptions import InvalidAuth, OktaAuthError

    status = payload.get("status")
    if status == "SUCCESS":
        token = payload.get("sessionToken")
        if not token:
            raise OktaAuthError(
                status=status, message="Okta returned SUCCESS without a sessionToken"
            )
        return token

    if status is None:
        # Error body, e.g. {"errorCode": "E0000004", "errorSummary": "..."}
        summary = payload.get("errorSummary", "Okta authentication failed")
        raise InvalidAuth(f"{payload.get('errorCode', 'unknown')}: {summary}")

    factors = [
        {
            "id": factor.get("id"),
            "factorType": factor.get("factorType"),
            "provider": factor.get("provider"),
        }
        for factor in payload.get("_embedded", {}).get("factors", [])
    ]
    raise OktaAuthError(status=status, factors=factors)


def select_mfa_factor(payload: dict[str, Any], factor_type: str = "sms") -> dict[str, Any]:
    """Pick an enrolled factor from an Okta MFA_REQUIRED authn response.

    Verified live against id.myaccount.pseg.com (Okta classic engine,
    2026-08-03): the MFA_REQUIRED payload carries `stateToken` at the top
    level and `_embedded.factors`, each with `factorType` (sms/call/email),
    `profile.phoneNumber` (masked, e.g. "+1 XXX-XXX-1234") and
    `_links.verify.href`.

    Returns the raw factor dict. Raises OktaAuthError when no factor of
    the requested type is enrolled.
    """
    from .exceptions import OktaAuthError

    factors = payload.get("_embedded", {}).get("factors", [])
    for factor in factors:
        if factor.get("factorType") == factor_type:
            return factor
    enrolled = ", ".join(str(f.get("factorType")) for f in factors) or "none"
    raise OktaAuthError(
        status=payload.get("status"),
        message=(
            f"No '{factor_type}' MFA factor enrolled (enrolled: {enrolled})"
        ),
    )


def check_mfa_challenge_response(payload: dict[str, Any]) -> str:
    """Validate an Okta factor-verify response and return its stateToken.

    After POSTing {stateToken} to a factor's verify link, Okta classic
    replies with status MFA_CHALLENGE and a *new* stateToken which must be
    used for the passcode verification. Anything else is an error.
    """
    from .exceptions import OktaAuthError

    status = payload.get("status")
    if status == "MFA_CHALLENGE":
        token = payload.get("stateToken")
        if not token:
            raise OktaAuthError(
                status=status,
                message="Okta MFA_CHALLENGE response missing stateToken",
            )
        return token
    if status is None:
        from .exceptions import InvalidAuth

        summary = payload.get("errorSummary", "Okta factor challenge failed")
        raise InvalidAuth(f"{payload.get('errorCode', 'unknown')}: {summary}")
    raise OktaAuthError(status=status)
