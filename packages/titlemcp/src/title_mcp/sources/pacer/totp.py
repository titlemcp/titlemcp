"""Time-based one-time passcodes (RFC 6238), for PACER accounts that use them.

The PACER Authentication API takes the passcode as ``otpCode``, and its guide notes
that one can be generated from the account's secret key ("MFA Configuration"):
six digits, a 30-second window, HMAC-SHA-1.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct
import time


def decode_base32_secret(secret: str) -> bytes:
    """The key bytes of a base32 secret as authenticator apps show it.

    Spaces and dashes are ignored, case does not matter and padding is optional.
    The error names no part of the secret.
    """

    cleaned = "".join(ch for ch in secret if ch not in " -\t\r\n").upper().rstrip("=")
    if not cleaned:
        raise ValueError("The one-time passcode secret is empty.")
    padded = cleaned + "=" * (-len(cleaned) % 8)
    try:
        return base64.b32decode(padded)
    except (binascii.Error, ValueError):
        raise ValueError("The one-time passcode secret is not valid base32.") from None


def hotp(key: bytes, counter: int, *, digits: int = 6, digest: str = "sha1") -> str:
    """An HMAC-based one-time passcode (RFC 4226) for one counter value."""

    mac = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, digest)).digest()
    offset = mac[-1] & 0x0F
    number = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % (10**digits)).zfill(digits)


def totp(
    secret: str,
    *,
    at: float | None = None,
    digits: int = 6,
    period: int = 30,
    digest: str = "sha1",
) -> str:
    """The passcode for a base32 ``secret`` at Unix time ``at`` (now, when omitted)."""

    moment = time.time() if at is None else at
    return hotp(decode_base32_secret(secret), int(moment // period), digits=digits, digest=digest)
