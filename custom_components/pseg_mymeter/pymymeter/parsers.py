"""Pure HTML/JSON parsing helpers for pymymeter.

These functions are free of I/O so they can be unit tested offline.

**No BeautifulSoup.** This vendored copy replaces upstream's two bs4
parse sites (`parse_saml_form`, `parse_service_options`) with targeted
regex. `beautifulsoup4` is not guaranteed to be present in Home
Assistant core, and running a DOM parse over a multi-tens-of-KB SAML
page synchronously on the event loop is a stall risk. Every regex here
uses possessive quantifiers (`*+`, Python 3.11+) inside tag bodies so
there is no backtracking blowup on malformed markup, and all of them
are linear single passes -- cheap enough to run on the event loop.
"""

import html
import logging
import re
from typing import Any, Optional

from .const import Service

_LOGGER = logging.getLogger(__name__)

# Matches the attribute run inside a start tag, tolerating `>` inside a
# quoted attribute value. Possessive (`*+`) to make backtracking
# impossible: on a malformed, unterminated tag the match simply fails.
_TAG_ATTRS = r"""(?:"[^"]*"|'[^']*'|[^>])*+"""

# One `name = value` attribute pair; value may be double-quoted,
# single-quoted or bare.
ATTR_REGEX = re.compile(
    r"""([^\s=/>"']+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)

# Any start tag, captured with its attribute run. Matching start tags
# only (rather than whole elements) means a match can never swallow the
# nested elements we are looking for.
START_TAG_REGEX = re.compile(rf"<([a-zA-Z][\w:-]*)\b({_TAG_ATTRS})>")

# Everything that looks like a tag, for text extraction.
ANY_TAG_REGEX = re.compile(r"<!--.*?-->|</?[a-zA-Z!][^>]*+>", re.DOTALL)

# A whole <form> element: its attribute run and its body. The body is
# lazy so it stops at the first </form>; a form left unclosed (the Okta
# page always closes it, but be forgiving) runs to end of document.
FORM_REGEX = re.compile(
    rf"<form\b(?P<attrs>{_TAG_ATTRS})>(?P<body>.*?)(?:</form\s*>|\Z)",
    re.IGNORECASE | re.DOTALL,
)

# Class token on the service switcher's list items, e.g.
# `<li class="current setServiceTypeChartButton" data-value="4">`.
SERVICE_BUTTON_CLASS = "setservicetypechartbutton"


def _parse_attrs(attr_text: str) -> dict[str, str]:
    """Parse a start tag's attribute run into a lowercased-name dict.

    Values are HTML-unescaped, which is load-bearing: the live Okta
    auto-submit page emits
    `action="https&#x3a;&#x2f;&#x2f;mysmartenergy.nj.pseg.com&#x2f;..."`,
    and posting the SAMLResponse to the raw entity-encoded string fails.
    """
    attrs: dict[str, str] = {}
    for match in ATTR_REGEX.finditer(attr_text):
        name = match.group(1).lower()
        value = match.group(2)
        if value is None:
            value = match.group(3)
        if value is None:
            value = match.group(4)
        attrs[name] = html.unescape(value or "")
    return attrs


def _element_text(html_text: str, start: int, tag: str) -> str:
    """Return the collapsed text of the element opening at `start`.

    `start` is the offset just past the element's start tag. The body
    runs to the first matching close tag (the elements this is used on --
    service switcher list items -- never nest the same tag), or to the
    end of the document when there is no close tag.
    """
    close = re.compile(rf"</{re.escape(tag)}\s*>", re.IGNORECASE).search(
        html_text, start
    )
    body = html_text[start : close.start()] if close else html_text[start:]
    return " ".join(html.unescape(ANY_TAG_REGEX.sub(" ", body)).split())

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


def parse_saml_form(html_text: str) -> tuple[Optional[str], dict[str, str]]:
    """Parse an IdP auto-submit form containing a SAMLResponse.

    Okta (and other SAML IdPs) return an HTML page with a form that
    auto-submits via JavaScript. The form's `action` is the SP's ACS URL
    and its hidden inputs carry `SAMLResponse` (and usually `RelayState`).

    Returns a tuple of (action_url, fields). `action_url` may be relative
    and should be resolved against the page URL. If no form containing a
    `SAMLResponse` input is found, returns (None, {}).

    Attribute values are HTML-unescaped: Okta emits the ACS URL entity-
    encoded (`https&#x3a;&#x2f;&#x2f;...`), and posting to the raw string
    fails against the live portal.
    """
    for form_match in FORM_REGEX.finditer(html_text):
        body = form_match.group("body")
        fields: dict[str, str] = {}
        for tag_match in START_TAG_REGEX.finditer(body):
            if tag_match.group(1).lower() != "input":
                continue
            attrs = _parse_attrs(tag_match.group(2))
            if name := attrs.get("name"):
                fields[name] = attrs.get("value", "")
        if "SAMLResponse" in fields:
            return _parse_attrs(form_match.group("attrs")).get("action"), fields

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


def parse_service_options(html_text: str) -> list[Service]:
    """Enumerate available services from dashboard/chart-widget HTML.

    Live-verified markup (PSEG NJ, 2026-08-03): the service switcher is a
    list of `<li class="setServiceTypeChartButton" data-value="N">` items
    (Electric=1, Natural Gas=4, Billing=23) whose click handler navigates
    to /Dashboard/SetServiceType?ServiceType=N. The active service also
    carries the `current` class. The widget can appear multiple times in
    one AjaxResults envelope, so entries are de-duplicated by value.
    """
    services: list[Service] = []
    seen: set[str] = set()
    for tag_match in START_TAG_REGEX.finditer(html_text):
        attrs = _parse_attrs(tag_match.group(2))
        classes = attrs.get("class", "").split()
        if SERVICE_BUTTON_CLASS not in {cls.lower() for cls in classes}:
            continue
        value = attrs.get("data-value")
        if value is None or value in seen:
            continue
        seen.add(value)
        services.append(
            Service(
                service_type=value,
                label=_element_text(html_text, tag_match.end(), tag_match.group(1))
                or value,
                active="current" in classes,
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
    The first match wins. Returns None when no such series exists.

    More than one match is logged at WARNING rather than resolved: on a
    net-metered solar account the portal can offer delivered, received
    and netted series that all carry the meter number, and taking the
    first is a guess. A wrong guess welds the wrong quantity onto a
    running total, which is unfixable in place -- so the alternatives
    have to be named somewhere.
    """
    candidates: list[dict[str, Any]] = []
    for series in payload.get("Data", {}).get("series") or []:
        name = series.get("name")
        if not name or not series.get("visible"):
            continue
        if name == "Temperature" or name.endswith("Marker"):
            continue
        if METER_SERIES_NAME_REGEX.search(name):
            candidates.append(series)

    if not candidates:
        return None
    if len(candidates) > 1:
        _LOGGER.warning(
            "%s meter series matched, taking the first: %s. If this is a "
            "net-metered account the wrong quantity may be being imported",
            len(candidates),
            ", ".join(str(series.get("name")) for series in candidates),
        )
    return candidates[0]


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
    from .exceptions import AccountLockedOut, InvalidAuth, OktaAuthError

    status = payload.get("status")
    if status == "SUCCESS":
        token = payload.get("sessionToken")
        if not token:
            raise OktaAuthError(
                status=status, message="Okta returned SUCCESS without a sessionToken"
            )
        return token

    if status == "LOCKED_OUT":
        raise AccountLockedOut()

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


# Okta classic error codes observed on factor verification. The
# distinction matters: a wrong passcode must be retryable against the
# SAME challenge, while a dead stateToken forces a full restart (and
# therefore a new SMS).
OKTA_ERROR_INVALID_PASSCODE = "E0000068"  # "Invalid Passcode/Answer"
OKTA_ERROR_LOCKED_OUT = "E0000069"  # user locked out
OKTA_ERROR_INVALID_TOKEN = "E0000011"  # "Invalid token provided" (stateToken)


def check_mfa_verify_response(payload: dict[str, Any]) -> str:
    """Validate an Okta passcode-verification response; return sessionToken.

    Classifies the three failure modes the caller must treat differently:

    - wrong passcode -> `MfaInvalidPasscode` (retryable; the in-flight
      challenge stays valid, so the user can re-enter the code without a
      new SMS being sent),
    - expired/invalid stateToken -> `MfaChallengeExpired` (the caller
      must restart authn, which sends a new SMS),
    - locked out -> `AccountLockedOut` (retrying cannot help).

    Anything else surfaces as OktaAuthError/InvalidAuth as before.
    """
    from .exceptions import (
        AccountLockedOut,
        InvalidAuth,
        MfaChallengeExpired,
        MfaInvalidPasscode,
        OktaAuthError,
    )

    status = payload.get("status")
    if status == "SUCCESS":
        token = payload.get("sessionToken")
        if not token:
            raise OktaAuthError(
                status=status, message="Okta returned SUCCESS without a sessionToken"
            )
        return token

    if status == "LOCKED_OUT":
        raise AccountLockedOut()

    if status is not None:
        if status == "MFA_CHALLENGE":
            # Okta is still waiting on a code: the passcode was not
            # accepted but the challenge lives on.
            raise MfaInvalidPasscode()
        raise OktaAuthError(status=status)

    error_code = payload.get("errorCode")
    summary = payload.get("errorSummary", "Okta passcode verification failed")
    detail = f"{error_code or 'unknown'}: {summary}"
    if error_code == OKTA_ERROR_INVALID_PASSCODE:
        raise MfaInvalidPasscode(message=detail)
    if error_code == OKTA_ERROR_LOCKED_OUT:
        raise AccountLockedOut(detail)
    if error_code == OKTA_ERROR_INVALID_TOKEN:
        raise MfaChallengeExpired(detail)
    raise InvalidAuth(detail)
