from __future__ import annotations

import re
from collections.abc import Mapping

from pydantic import BaseModel, Field

from title_mcp.sources.pacer.common import PacerClientError, PacerNotSentError
from title_mcp.sources.pacer.totp import totp

#: Request headers a caller sends to search under its own PACER account.
PACER_USERNAME_HEADER = "x-pacer-username"
PACER_PASSWORD_HEADER = "x-pacer-password"
PACER_CLIENT_CODE_HEADER = "x-pacer-client-code"
#: A current one-time passcode, for an account that uses multi-factor authentication.
PACER_OTP_HEADER = "x-pacer-otp"
#: The account's base32 secret key, from which the current passcode is computed.
PACER_TOTP_SECRET_HEADER = "x-pacer-totp-secret"
#: "1" for a filer account, which must send the redaction flag when it signs in.
PACER_FILER_HEADER = "x-pacer-filer"

_TRUE = {"1", "true", "yes"}
_FALSE = {"0", "false", "no"}
# An authenticator's code is six digits; a backup code may be longer and carry letters.
_ONE_TIME_CODE = re.compile(r"[A-Za-z0-9-]{6,32}")


class PacerCredentials(BaseModel):
    """A PACER account a caller supplied for one search.

    The search is run and billed under it instead of the server's own account. It is
    used for that call only: never kept, and never written to a log or a result.
    """

    username: str
    password: str = Field(repr=False)
    client_code: str | None = None
    otp_code: str | None = Field(default=None, repr=False)
    totp_secret: str | None = Field(default=None, repr=False)
    #: Whether this is a filer account. ``None`` leaves the client's default in place.
    filer: bool | None = None


def one_time_code(otp_code: str | None, totp_secret: str | None) -> str | None:
    """The passcode to sign in with: the one given, else the one the secret yields now.

    Raises before anything is sent when either is malformed, so a typing mistake does
    not cost the account a failed sign-in. The error names neither value.
    """

    if otp_code:
        if not _ONE_TIME_CODE.fullmatch(otp_code):
            raise PacerNotSentError(
                "The one-time passcode is not in a form PACER issues; nothing was sent."
            )
        return otp_code
    if totp_secret:
        try:
            return totp(totp_secret)
        except ValueError as problem:
            raise PacerNotSentError(f"{problem} Nothing was sent.") from None
    return None


def credentials_from_headers(headers: Mapping[str, str] | None) -> PacerCredentials | None:
    """The PACER account in a request's headers, or ``None`` when it names none.

    A request that gives a username without a password, or a password without a
    username, is refused: falling back to the server's account would bill the wrong one.
    So is one that sends a passcode, a secret or the filer flag with no account.
    """

    if not headers:
        return None
    found = {str(key).lower(): str(value).strip() for key, value in headers.items()}
    username = found.get(PACER_USERNAME_HEADER, "")
    password = found.get(PACER_PASSWORD_HEADER, "")
    client_code = found.get(PACER_CLIENT_CODE_HEADER, "")
    otp_code = found.get(PACER_OTP_HEADER, "")
    totp_secret = found.get(PACER_TOTP_SECRET_HEADER, "")
    filer = found.get(PACER_FILER_HEADER, "")
    if not username and not password:
        if otp_code or totp_secret or filer:
            raise PacerClientError(
                "X-PACER-OTP, X-PACER-TOTP-Secret and X-PACER-Filer describe the account in "
                "X-PACER-Username and X-PACER-Password; send those with them."
            )
        return None
    if not username or not password:
        raise PacerClientError(
            "A PACER account in the request needs both X-PACER-Username and X-PACER-Password."
        )
    return PacerCredentials(
        username=username,
        password=password,
        client_code=client_code or None,
        otp_code=otp_code or None,
        totp_secret=totp_secret or None,
        filer=_flag(filer),
    )


def _flag(value: str) -> bool | None:
    if not value:
        return None
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise PacerClientError("X-PACER-Filer is 1 for a filer account and 0 otherwise.")
