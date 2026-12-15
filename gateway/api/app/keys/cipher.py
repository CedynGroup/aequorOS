"""Encryption at rest for the few secrets the gateway must be able to read back.

Today those are authenticator (TOTP) secrets: a code can only be checked against the secret
itself, so a hash will not do. ``context`` binds a ciphertext to the record it belongs to;
one copied onto another account does not decrypt.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import threading
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.keys.provider import KeyConfigurationError

#: Marks a ciphertext made with a key file.
FILE_PREFIX = "file:v1"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class SecretCipher(Protocol):
    def encrypt(self, plaintext: bytes, context: str) -> str: ...

    def decrypt(self, ciphertext: str, context: str) -> bytes: ...

    def check(self) -> None:
        """Raise ``KeyConfigurationError`` or ``OSError`` when the key cannot be used now."""
        ...


class LocalFileCipher:
    """AES-256-GCM under a key file beside the signing keys (local, test, sandbox).

    The ciphertext carries the key's fingerprint, so a gateway started with a different key
    says so instead of reporting a tampered record.
    """

    def __init__(self, directory: Path, key_id: str, *, create: bool = True) -> None:
        self._path: Path = directory / f"{key_id}.key"
        self._create: bool = create
        self._lock: threading.Lock = threading.Lock()
        self._key: bytes | None = None

    def _load(self) -> bytes:
        with self._lock:
            if self._key is None:
                if not self._path.exists():
                    if not self._create:
                        raise KeyConfigurationError(f"key file {self._path} is missing")
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(base64.b64encode(secrets.token_bytes(_KEY_BYTES)) + b"\n")
                try:
                    key = base64.b64decode(self._path.read_bytes().strip(), validate=True)
                except ValueError as exc:
                    raise KeyConfigurationError(f"{self._path.name} is not a key file") from exc
                if len(key) != _KEY_BYTES:
                    raise KeyConfigurationError(f"{self._path.name} is not a 256-bit key")
                self._key = key
            return self._key

    @staticmethod
    def _fingerprint(key: bytes) -> str:
        return hashlib.sha256(b"gateway-secrets-key:" + key).hexdigest()[:16]

    def encrypt(self, plaintext: bytes, context: str) -> str:
        key = self._load()
        nonce = os.urandom(_NONCE_BYTES)
        sealed = nonce + AESGCM(key).encrypt(nonce, plaintext, context.encode("utf-8"))
        return f"{FILE_PREFIX}:{self._fingerprint(key)}:{base64.b64encode(sealed).decode('ascii')}"

    def decrypt(self, ciphertext: str, context: str) -> bytes:
        key = self._load()
        prefix, _, rest = ciphertext.rpartition(":")
        if prefix != f"{FILE_PREFIX}:{self._fingerprint(key)}":
            raise KeyConfigurationError(
                f"this secret was encrypted with a different key from the one in {self._path.name}"
            )
        try:
            sealed = base64.b64decode(rest, validate=True)
            return AESGCM(key).decrypt(
                sealed[:_NONCE_BYTES], sealed[_NONCE_BYTES:], context.encode("utf-8")
            )
        except (ValueError, InvalidTag) as exc:
            raise KeyConfigurationError("a stored secret failed its integrity check") from exc

    def check(self) -> None:
        self._load()
