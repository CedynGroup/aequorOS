"""What the identity provider remembers between one request and the next.

Held in memory: the gateway runs one API process (``deploy/README.md``), and a restart only
means starting a sign-in again. Nothing here is ever written down, the secret of an
authenticator being set up least of all.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

Stage = Literal["set_up", "verify", "recovery_codes", "recovered"]


@dataclass(frozen=True, slots=True)
class AuthorizeRequest:
    """The portal's request, checked when the sign-in began."""

    client_id: str
    redirect_uri: str
    code_challenge: str
    state: str
    nonce: str


@dataclass(frozen=True)
class PendingCode:
    subject: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    nonce: str | None
    #: True only when an authenticator or recovery code was checked in this sign-in.
    mfa: bool
    expires: float


@dataclass(slots=True)
class PendingSignIn:
    """A sign-in whose password was right and which is not complete."""

    subject: str
    email: str
    request: AuthorizeRequest
    stage: Stage
    expires: datetime
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    #: Setting up: the secret shown, wrong confirmations so far, the authenticator replaced.
    secret: bytes = b""
    set_up_failures: int = 0
    replaces: str | None = None
    #: How the second factor was checked, once it was.
    second_factor: str | None = None
    recovery_codes: list[str] = field(default_factory=lambda: [])
    recovery_codes_left: int = 0


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class IdpState:
    """Authorization codes (single use, two minutes) and sign-ins between their steps.

    A pending sign-in is found only through the random token in the browser's cookie.
    ``take`` removes it, so two requests can never work on one at the same time; a step that
    did not finish puts it back with its original expiry.
    """

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._codes: dict[str, PendingCode] = {}
        self._sign_ins: dict[str, PendingSignIn] = {}

    def issue(self, pending: PendingCode) -> str:
        code = secrets.token_urlsafe(24)
        with self._lock:
            now = time.monotonic()
            self._codes = {k: v for k, v in self._codes.items() if v.expires > now}
            self._codes[code] = pending
        return code

    def redeem(self, code: str) -> PendingCode | None:
        with self._lock:
            pending = self._codes.pop(code, None)
        if pending is None or pending.expires < time.monotonic():
            return None
        return pending

    def begin(self, pending: PendingSignIn, now: datetime) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._sign_ins = {k: v for k, v in self._sign_ins.items() if v.expires > now}
            self._sign_ins[_hash(token)] = pending
        return token

    def look(self, token: str | None, now: datetime) -> PendingSignIn | None:
        with self._lock:
            pending = self._sign_ins.get(_hash(token)) if token else None
        return pending if pending is not None and pending.expires > now else None

    def take(self, token: str | None, now: datetime) -> PendingSignIn | None:
        with self._lock:
            pending = self._sign_ins.pop(_hash(token), None) if token else None
        return pending if pending is not None and pending.expires > now else None

    def put_back(self, token: str, pending: PendingSignIn) -> None:
        with self._lock:
            self._sign_ins[_hash(token)] = pending
