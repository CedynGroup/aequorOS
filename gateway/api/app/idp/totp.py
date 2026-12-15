"""Time-based one-time passwords (RFC 6238) and recovery codes.

Six digits, 30-second steps and HMAC-SHA-1, the combination every authenticator app
supports. SHA-1 is sound here: HMAC does not rest on its collision resistance.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime
from urllib.parse import quote, urlencode

STEP_SECONDS = 30
DIGITS = 6
SECRET_BYTES = 20
#: Steps either side of now that are accepted, for a phone clock that is a little out.
WINDOW = 1
RECOVERY_CODES = 10
#: 80 random bits: far beyond guessing, so a plain SHA-256 is enough at rest.
RECOVERY_BYTES = 10


def new_secret() -> bytes:
    return secrets.token_bytes(SECRET_BYTES)


def step_at(moment: datetime) -> int:
    return int(moment.timestamp()) // STEP_SECONDS


def code_for(secret: bytes, step: int, digits: int = DIGITS) -> str:
    digest = hmac.new(secret, step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 10**digits:0{digits}d}"


def matching_step(secret: bytes, code: str, moment: datetime) -> int | None:
    """The step ``code`` belongs to within the window, newest first; every one is compared."""
    digits = re.sub(r"\s", "", code)
    if not re.fullmatch(rf"[0-9]{{{DIGITS}}}", digits):
        return None
    now = step_at(moment)
    found: int | None = None
    for step in range(now - WINDOW, now + WINDOW + 1):
        if hmac.compare_digest(code_for(secret, step), digits):
            found = step
    return found


def secret_text(secret: bytes) -> str:
    """Base32, as an authenticator app takes it when typed."""
    return base64.b32encode(secret).decode("ascii").rstrip("=")


def provisioning_uri(secret: bytes, *, account: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account}", safe="")
    parameters = urlencode(
        {
            "secret": secret_text(secret),
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": str(DIGITS),
            "period": str(STEP_SECONDS),
        },
        quote_via=quote,
    )
    return f"otpauth://totp/{label}?{parameters}"


def grouped(text: str, size: int = 4, separator: str = " ") -> str:
    return separator.join(text[i : i + size] for i in range(0, len(text), size))


def new_recovery_codes() -> list[str]:
    return [
        grouped(base64.b32encode(secrets.token_bytes(RECOVERY_BYTES)).decode("ascii"), 4, "-")
        for _ in range(RECOVERY_CODES)
    ]


def recovery_code_hash(subject: str, code: str) -> str:
    """Case, spaces and hyphens do not matter. The account is part of the hash."""
    plain = re.sub(r"[^A-Z0-9]", "", code.upper())
    return hashlib.sha256(f"{subject}:{plain}".encode()).hexdigest()
