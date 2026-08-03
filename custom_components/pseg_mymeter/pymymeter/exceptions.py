"""Exceptions."""


class DataException(Exception):
    """Error to indicate no returned data."""


class TokenErrorException(Exception):
    """Error to indicate no __RequestVerificationToken found."""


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


class SamlError(Exception):
    """Error to indicate the SAML SSO handshake failed."""
