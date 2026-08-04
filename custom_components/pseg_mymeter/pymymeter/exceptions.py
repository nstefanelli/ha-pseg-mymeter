"""Exceptions."""


class DataException(Exception):
    """Error to indicate no returned data."""


class TokenErrorException(Exception):
    """Error to indicate no __RequestVerificationToken found."""


class SessionExpired(Exception):
    """An authenticated request landed on the login wall.

    Raised from the data path, not just from an explicit liveness probe.
    A portal session can die *between* a probe and the pull behind it, in
    which case the pull runs logged out and would otherwise surface as a
    generic parse failure -- indistinguishable from a portal bug, and so
    never routed to re-authentication.
    """


class InvalidAuth(Exception):
    """Error to indicate invalid authentication."""


class OktaAuthError(InvalidAuth):
    """Okta authn transaction did not reach SUCCESS (e.g. MFA_REQUIRED).

    Carries the Okta transaction `status` and, when present, the enrolled
    MFA `factors` (list of dicts with id/factorType/provider).
    """

    def __init__(
        self,
        status: str | None,
        message: str | None = None,
        factors: list[dict] | None = None,
    ) -> None:
        self.status = status
        self.factors = factors or []
        if message is None:
            message = f"Okta authentication returned status {status}"
            if self.factors:
                factor_types = ", ".join(
                    str(f.get("factorType")) for f in self.factors
                )
                message += f" (factors: {factor_types})"
        super().__init__(message)


class MfaRequired(OktaAuthError):
    """MFA is enforced and a factor challenge has been triggered.

    Raised by OktaSamlAuth.async_login() when the Okta org requires MFA
    (verified live against id.myaccount.pseg.com, 2026-08-03). By the
    time this is raised the factor challenge has already been sent (e.g.
    an SMS code is on its way); `challenge` is the MfaChallenge handle
    to pass to async_complete_mfa() with the received passcode.
    """

    def __init__(self, challenge) -> None:
        self.challenge = challenge
        message = f"Okta MFA required ({challenge.factor_type} challenge sent"
        if challenge.phone_number:
            message += f" to {challenge.phone_number}"
        message += "); complete with async_complete_mfa(pass_code)"
        super().__init__(status="MFA_REQUIRED", message=message)


class MfaInvalidPasscode(OktaAuthError):
    """The passcode was rejected, but the challenge is still usable.

    **Retryable in place.** The in-flight MfaChallenge is deliberately
    NOT cleared, so the caller can prompt for the code again and call
    `async_complete_mfa()` with the same challenge. Re-running authn
    instead would send a *new* SMS and invalidate the code the user is
    holding, which is exactly the bug this exception exists to prevent.

    `challenge` is the challenge to retry with.
    """

    def __init__(self, challenge=None, message: str | None = None) -> None:
        self.challenge = challenge
        super().__init__(
            status="MFA_CHALLENGE",
            message=message or "Invalid verification code; try again",
        )


class MfaChallengeExpired(OktaAuthError):
    """The stateToken is expired or invalid; the challenge is dead.

    **Not retryable in place.** The caller must restart authentication
    from `async_start_mfa()`/`async_login()`, which triggers a fresh
    factor challenge (i.e. a new SMS is sent).
    """

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            status="EXPIRED",
            message=(
                message
                or "MFA session expired; restart the login (a new code will be sent)"
            ),
        )


class AccountLockedOut(OktaAuthError):
    """Okta returned LOCKED_OUT; retrying will not help.

    The account must be unlocked out-of-band (pseg.com) before any
    further login attempt.
    """

    def __init__(self, message: str | None = None) -> None:
        super().__init__(
            status="LOCKED_OUT",
            message=message or "The account is locked out at the identity provider",
        )


class SamlError(Exception):
    """Error to indicate the SAML SSO handshake failed."""
