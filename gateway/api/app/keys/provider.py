"""Gateway signing keys behind a ``KeyProvider`` interface.

``LocalFileKeyProvider`` serves ``local``, ``test`` and ``sandbox``: it keeps ES256 keys as
PKCS#8 PEM files in a gitignored directory and generates missing ones on first use.
Production uses ``app.keys.transit``: the private keys stay inside an OpenBao or Vault
Transit engine and the gateway asks it to sign. The interface only ever asks a key to sign
bytes, so a private key never needs to leave its store.

Signatures outlive the key that made them. ``RetiredKeys`` holds the public halves of keys
that no longer sign, from ``GATEWAY_RETIRED_KEYS_FILE``, beside either provider.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import JsonValue

from app.core.jsonvalue import NotJsonError, loads_object
from app.keys.jwk import (
    JwkError,
    jwk_kid,
    jwks_keys,
    public_jwk,
    public_key_from_jwk,
    sign_raw,
)

if TYPE_CHECKING:
    from app.core.settings import Settings

KeyPurpose = Literal["receipt", "audit", "devidp"]
KEY_PURPOSES: tuple[KeyPurpose, ...] = ("receipt", "audit", "devidp")


class KeyConfigurationError(RuntimeError):
    pass


class KeyServiceError(KeyConfigurationError):
    """The key service could not be reached, or refused. Nothing was signed."""


class GatewayKey(Protocol):
    @property
    def kid(self) -> str: ...

    @property
    def public_key(self) -> ec.EllipticCurvePublicKey: ...

    def sign(self, data: bytes) -> bytes:
        """Raw ES256 ``R || S`` signature over ``data``."""
        ...


class KeyProvider(Protocol):
    def current(self, purpose: KeyPurpose) -> GatewayKey: ...

    def public_keys(self, purpose: KeyPurpose) -> list[GatewayKey]:
        """Current and retired-but-valid keys for verification."""
        ...

    def find(self, purpose: KeyPurpose, kid: str) -> GatewayKey | None: ...

    def check(self) -> None:
        """Raise ``KeyConfigurationError`` or ``OSError`` when a key cannot sign now."""
        ...


@dataclass(frozen=True)
class LocalKey:
    kid: str
    private_key: ec.EllipticCurvePrivateKey

    @property
    def public_key(self) -> ec.EllipticCurvePublicKey:
        return self.private_key.public_key()

    def sign(self, data: bytes) -> bytes:
        return sign_raw(self.private_key, data)

    def jwk(self) -> dict[str, JsonValue]:
        return public_jwk(self.public_key, self.kid)


@dataclass(frozen=True)
class RetiredKey:
    """The public half of a key that no longer signs."""

    kid: str
    public_key: ec.EllipticCurvePublicKey

    def sign(self, data: bytes) -> bytes:
        raise KeyConfigurationError(f"key {self.kid} is retired: it verifies and never signs")


RetiredKeys = Mapping[KeyPurpose, list[RetiredKey]]


def load_retired_keys(path: Path | None) -> dict[KeyPurpose, list[RetiredKey]]:
    """Read the retired public keys. A configured file that cannot be read is an error:
    skipping it would report genuine old receipts and audit entries as forged."""
    if path is None:
        return {}
    try:
        document = loads_object(path.read_bytes())
    except (OSError, NotJsonError) as exc:
        raise KeyConfigurationError(f"the retired keys file {path} cannot be read") from exc
    unknown = sorted(set(document) - set(KEY_PURPOSES))
    if unknown:
        raise KeyConfigurationError(f"the retired keys file names unknown purposes: {unknown}")
    retired: dict[KeyPurpose, list[RetiredKey]] = {}
    for purpose in KEY_PURPOSES:
        jwks = document.get(purpose)
        if jwks is None:
            continue
        if not isinstance(jwks, dict):
            raise KeyConfigurationError(f"the retired {purpose} keys are not a JWKS")
        try:
            keys = [(jwk_kid(jwk), public_key_from_jwk(jwk)) for jwk in jwks_keys(jwks)]
        except JwkError as exc:
            raise KeyConfigurationError(f"a retired {purpose} key is not valid: {exc}") from exc
        retired[purpose] = []
        for kid, public_key in keys:
            if not kid:
                raise KeyConfigurationError(f"a retired {purpose} key has no kid")
            retired[purpose].append(RetiredKey(kid, public_key))
    return retired


def with_retired(active: list[GatewayKey], retired: list[RetiredKey]) -> list[GatewayKey]:
    """Active keys first. A retired entry never replaces an active key of the same id."""
    known = {key.kid for key in active}
    return [*active, *(key for key in retired if key.kid not in known)]


def load_or_create_private_key(path: Path, *, create: bool) -> ec.EllipticCurvePrivateKey:
    if path.exists():
        loaded = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey) or not isinstance(
            loaded.curve, ec.SECP256R1
        ):
            raise KeyConfigurationError(f"{path.name} is not an EC P-256 private key")
        return loaded
    if not create:
        raise KeyConfigurationError(f"key file {path} is missing")
    path.parent.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    return key


class LocalFileKeyProvider:
    def __init__(
        self,
        directory: Path,
        kids: dict[KeyPurpose, str],
        *,
        retired: dict[KeyPurpose, list[str]] | None = None,
        retired_public: RetiredKeys | None = None,
        create: bool = True,
    ) -> None:
        self._directory: Path = directory
        self._kids: dict[KeyPurpose, str] = kids
        self._retired: dict[KeyPurpose, list[str]] = retired or {}
        self._retired_public: RetiredKeys = retired_public or {}
        self._create: bool = create
        self._lock: threading.Lock = threading.Lock()
        self._cache: dict[str, LocalKey] = {}

    def _load(self, kid: str, *, create: bool) -> LocalKey:
        with self._lock:
            cached = self._cache.get(kid)
            if cached is not None:
                return cached
            key = LocalKey(
                kid, load_or_create_private_key(self._directory / f"{kid}.pem", create=create)
            )
            self._cache[kid] = key
            return key

    def current(self, purpose: KeyPurpose) -> LocalKey:
        return self._load(self._kids[purpose], create=self._create)

    def public_keys(self, purpose: KeyPurpose) -> list[GatewayKey]:
        keys: list[GatewayKey] = [self.current(purpose)]
        for kid in self._retired.get(purpose, []):
            if (self._directory / f"{kid}.pem").exists():
                keys.append(self._load(kid, create=False))
        return with_retired(keys, self._retired_public.get(purpose, []))

    def find(self, purpose: KeyPurpose, kid: str) -> GatewayKey | None:
        return find_key(self, purpose, kid)

    def check(self) -> None:
        self.current("receipt")
        self.current("audit")


def find_key(provider: KeyProvider, purpose: KeyPurpose, kid: str) -> GatewayKey | None:
    for key in provider.public_keys(purpose):
        if key.kid == kid:
            return key
    return None


def jwks_document(keys: list[GatewayKey]) -> dict[str, JsonValue]:
    return {"keys": [public_jwk(key.public_key, key.kid) for key in keys]}


def local_key_provider(settings: Settings) -> LocalFileKeyProvider:
    retired = [k.strip() for k in settings.retired_receipt_key_ids.split(",") if k.strip()]
    return LocalFileKeyProvider(
        settings.keys_dir,
        {
            "receipt": settings.receipt_key_id,
            "audit": settings.audit_key_id,
            "devidp": settings.dev_oidc_key_id,
        },
        retired={"receipt": retired},
        retired_public=load_retired_keys(settings.retired_keys_file),
        create=True,
    )
