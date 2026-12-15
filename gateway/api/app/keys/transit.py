"""Keys held in an OpenBao or Vault Transit engine.

The private keys are created inside the engine, marked non-exportable, and never reach the
gateway: it sends a SHA-256 digest and receives a signature. The gateway signs in with
AppRole over verified TLS, and everything fails closed: if the service is unreachable,
sealed, refuses, or answers with a signature that does not verify, nothing is signed.

Transit is software custody. What makes it hardware-backed is the seal of the OpenBao
server, described in ``deploy/README.md``.
"""

from __future__ import annotations

import base64
import re
import ssl
import threading
import time
from collections.abc import Buffer, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from pydantic import JsonValue

from app.core.encoding import b64url_decode
from app.core.jsonvalue import NotJsonError, loads_object
from app.keys.jwk import verify_raw
from app.keys.provider import (
    GatewayKey,
    KeyConfigurationError,
    KeyPurpose,
    KeyServiceError,
    RetiredKeys,
    find_key,
    with_retired,
)

if TYPE_CHECKING:
    from app.core.settings import Settings

_KEY_REFERENCE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]{0,127})@([1-9][0-9]{0,8})")
_KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_MOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,127}")
#: How long public keys are reused before the engine is asked again. A rotated key is
#: published within this time.
KEY_CACHE_SECONDS = 300.0
#: How long a successful readiness check stands.
CHECK_CACHE_SECONDS = 30.0
_PROBE = b"aequoros-reporting-gateway readiness"


@dataclass(frozen=True)
class KeyReference:
    name: str
    version: int


def parse_reference(value: str, setting: str) -> KeyReference:
    match = _KEY_REFERENCE.fullmatch(value.strip())
    if match is None:
        raise KeyConfigurationError(f"{setting} must be a key name and version, like name@1")
    return KeyReference(match.group(1), int(match.group(2)))


def _read_credential(path: Path, what: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise KeyServiceError(f"the key service {what} file cannot be read") from exc
    if not value:
        raise KeyServiceError(f"the key service {what} file is empty")
    return value


def _object(value: JsonValue | None, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise KeyServiceError(f"the key service answered without {what}")
    return value


def _text(value: JsonValue | None, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise KeyServiceError(f"the key service answered without {what}")
    return value


class TransitClient:
    """The HTTP side: AppRole sign-in, token reuse and Transit calls."""

    def __init__(
        self,
        address: str,
        *,
        role_id_file: Path,
        secret_id_file: Path,
        ca_file: Path | None = None,
        mount: str = "transit",
        approle_mount: str = "approle",
        namespace: str = "",
        timeout: float = 5.0,
        allow_plaintext: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        parts = urlsplit(address)
        if parts.scheme != "https" and not (allow_plaintext and parts.scheme == "http"):
            raise KeyConfigurationError("GATEWAY_TRANSIT_ADDRESS must be an https:// address")
        if not parts.hostname or parts.username or parts.password or parts.query:
            raise KeyConfigurationError("GATEWAY_TRANSIT_ADDRESS is not a plain server address")
        for value, setting in (
            (mount, "GATEWAY_TRANSIT_MOUNT"),
            (approle_mount, "GATEWAY_TRANSIT_APPROLE_MOUNT"),
        ):
            if not _MOUNT.fullmatch(value) or ".." in value:
                raise KeyConfigurationError(f"{setting} is not a mount path")
        try:
            verify = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
        except (OSError, ssl.SSLError) as exc:
            raise KeyConfigurationError("GATEWAY_TRANSIT_CA_FILE cannot be read") from exc
        self._mount: str = mount.strip("/")
        self._approle_mount: str = approle_mount.strip("/")
        self._role_id_file: Path = role_id_file
        self._secret_id_file: Path = secret_id_file
        # trust_env=False: neither a proxy nor a CA override from the environment may come
        # between the gateway and its keys. Redirects are never followed, for the same reason.
        self._http: httpx.Client = httpx.Client(
            base_url=address.rstrip("/") + "/v1/",
            verify=verify,
            timeout=httpx.Timeout(timeout, connect=min(timeout, 3.0)),
            headers={"X-Vault-Namespace": namespace} if namespace else {},
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )
        self._lock: threading.Lock = threading.Lock()
        self._token: str = ""
        self._token_expires: float = 0.0

    def _send(
        self, method: str, path: str, body: dict[str, JsonValue] | None, token: str | None
    ) -> httpx.Response:
        headers = {"X-Vault-Request": "true"}
        if token:
            headers["X-Vault-Token"] = token
        try:
            return self._http.request(method, path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            # The exception's own text can hold the address; name only its kind.
            raise KeyServiceError(
                f"the key service cannot be reached ({type(exc).__name__})"
            ) from exc

    @staticmethod
    def _body(response: httpx.Response, what: str) -> dict[str, JsonValue]:
        if response.status_code != 200:
            state = "is sealed or unavailable" if response.status_code == 503 else "refused"
            raise KeyServiceError(f"the key service {state}: {what} ({response.status_code})")
        try:
            return loads_object(response.content)
        except NotJsonError as exc:
            raise KeyServiceError(f"the key service answer to {what} is not JSON") from exc

    def _sign_in(self) -> str:
        """Both credentials are read from disk each time, so a replaced one is picked up."""
        body: dict[str, JsonValue] = {
            "role_id": _read_credential(self._role_id_file, "role id"),
            "secret_id": _read_credential(self._secret_id_file, "secret id"),
        }
        path = f"auth/{self._approle_mount}/login"
        answer = self._body(self._send("POST", path, body, None), "sign-in")
        auth = _object(answer.get("auth"), "a token")
        self._token = _text(auth.get("client_token"), "a token")
        lease = auth.get("lease_duration")
        seconds = lease if isinstance(lease, int) and not isinstance(lease, bool) else 0
        # Renewed by signing in again well before expiry. A lease of 0 never expires.
        self._token_expires = time.monotonic() + (seconds * 2 / 3 if seconds > 0 else 3600)
        return self._token

    def _current_token(self, *, rejected: str | None = None) -> str:
        with self._lock:
            usable = self._token and time.monotonic() < self._token_expires
            if usable and self._token != rejected:
                return self._token
            return self._sign_in()

    def call(
        self, method: str, path: str, what: str, body: dict[str, JsonValue] | None = None
    ) -> dict[str, JsonValue]:
        """One Transit call, returning its ``data``."""
        full = f"{self._mount}/{path}"
        token = self._current_token()
        response = self._send(method, full, body, token)
        if response.status_code == 403:
            # The token may have been revoked or expired early: sign in again, once.
            response = self._send(method, full, body, self._current_token(rejected=token))
        return _object(self._body(response, what).get("data"), "data")


@dataclass(frozen=True)
class TransitKey:
    """One version of one Transit key."""

    client: TransitClient
    name: str
    version: int
    public_key: ec.EllipticCurvePublicKey

    @property
    def kid(self) -> str:
        return f"{self.name}-v{self.version}"

    def sign(self, data: bytes) -> bytes:
        digest = hashes.Hash(hashes.SHA256())
        digest.update(data)
        answer = self.client.call(
            "POST",
            f"sign/{self.name}/sha2-256",
            f"signing with {self.name}",
            {
                "input": base64.b64encode(digest.finalize()).decode("ascii"),
                "prehashed": True,
                "marshaling_algorithm": "jws",
                "key_version": self.version,
            },
        )
        parts = _text(answer.get("signature"), "a signature").split(":")
        if len(parts) != 3 or parts[1] != f"v{self.version}":
            raise KeyServiceError("the key service signed with a different key version")
        try:
            signature = b64url_decode(parts[2])
        except ValueError as exc:
            raise KeyServiceError("the key service returned a malformed signature") from exc
        # Nothing leaves the gateway under a signature it could not itself verify.
        if not verify_raw(self.public_key, data, signature):
            raise KeyServiceError("the key service returned a signature that does not verify")
        return signature


def _key_versions(client: TransitClient, name: str) -> dict[int, TransitKey]:
    info = client.call("GET", f"keys/{name}", f"reading key {name}")
    if info.get("type") != "ecdsa-p256":
        raise KeyConfigurationError(f"key {name} is not an ecdsa-p256 key")
    _refuse_removable(info, name)
    versions: dict[int, TransitKey] = {}
    for label, entry in _object(info.get("keys"), "key versions").items():
        pem = _text(_object(entry, "a key version").get("public_key"), "a public key")
        try:
            public_key = serialization.load_pem_public_key(pem.encode("ascii"))
            version = int(label)
        except ValueError as exc:
            raise KeyServiceError(f"key {name} has an unreadable version") from exc
        if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
            public_key.curve, ec.SECP256R1
        ):
            raise KeyConfigurationError(f"key {name} is not a P-256 key")
        versions[version] = TransitKey(client, name, version, public_key)
    return versions


def _refuse_removable(info: Mapping[str, JsonValue], name: str) -> None:
    """A key that can be exported, backed up in the clear or deleted is not in custody."""
    for flag in ("exportable", "allow_plaintext_backup", "deletion_allowed"):
        if info.get(flag) is not False:
            raise KeyConfigurationError(f"key {name} must have {flag}=false")


class TransitKeyRing:
    """Transit keys by reference, with their public halves cached."""

    def __init__(self, client: TransitClient) -> None:
        self._client: TransitClient = client
        self._lock: threading.Lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[int, TransitKey]]] = {}

    def versions(self, name: str) -> dict[int, TransitKey]:
        with self._lock:
            cached = self._cache.get(name)
        if cached is not None and cached[0] > time.monotonic():
            return cached[1]
        try:
            versions = _key_versions(self._client, name)
        except KeyServiceError:
            # Public keys do not go stale: verification carries on through an outage.
            # Signing still has to ask the service, so it still fails closed.
            if cached is not None:
                return cached[1]
            raise
        with self._lock:
            self._cache[name] = (time.monotonic() + KEY_CACHE_SECONDS, versions)
        return versions

    def key(self, reference: KeyReference) -> TransitKey:
        key = self.versions(reference.name).get(reference.version)
        if key is None:
            raise KeyConfigurationError(
                f"key {reference.name} has no version {reference.version} in the key service"
            )
        return key


class TransitKeyProvider:
    def __init__(
        self,
        ring: TransitKeyRing,
        references: Mapping[KeyPurpose, KeyReference],
        *,
        retired: RetiredKeys | None = None,
    ) -> None:
        self._ring: TransitKeyRing = ring
        self._references: Mapping[KeyPurpose, KeyReference] = references
        self._retired: RetiredKeys = retired or {}
        self._checked_until: float = 0.0

    def _reference(self, purpose: KeyPurpose) -> KeyReference:
        reference = self._references.get(purpose)
        if reference is None:
            raise KeyConfigurationError(f"no key is configured for {purpose}")
        return reference

    def current(self, purpose: KeyPurpose) -> TransitKey:
        return self._ring.key(self._reference(purpose))

    def public_keys(self, purpose: KeyPurpose) -> list[GatewayKey]:
        current = self.current(purpose)
        others = self._ring.versions(current.name)
        active: list[GatewayKey] = [current]
        active.extend(others[v] for v in sorted(others, reverse=True) if v != current.version)
        return with_retired(active, self._retired.get(purpose, []))

    def find(self, purpose: KeyPurpose, kid: str) -> GatewayKey | None:
        return find_key(self, purpose, kid)

    def check(self) -> None:
        """Sign with every configured key. A success is remembered briefly."""
        if time.monotonic() < self._checked_until:
            return
        for purpose in self._references:
            self.current(purpose).sign(_PROBE)
        self._checked_until = time.monotonic() + CHECK_CACHE_SECONDS


class TransitCipher:
    """``SecretCipher`` on a Transit ``aes256-gcm96`` key."""

    def __init__(self, client: TransitClient, name: str) -> None:
        if not _KEY_NAME.fullmatch(name):
            raise KeyConfigurationError("GATEWAY_TRANSIT_SECRETS_KEY is not a key name")
        self._client: TransitClient = client
        self._name: str = name
        self._verified: bool = False
        self._checked_until: float = 0.0

    def _verify_key(self) -> None:
        if self._verified:
            return
        info = self._client.call("GET", f"keys/{self._name}", f"reading key {self._name}")
        if info.get("type") != "aes256-gcm96":
            raise KeyConfigurationError(f"key {self._name} is not an aes256-gcm96 key")
        _refuse_removable(info, self._name)
        self._verified = True

    @staticmethod
    def _b64(value: bytes) -> str:
        return base64.b64encode(value).decode("ascii")

    def encrypt(self, plaintext: bytes, context: str) -> str:
        self._verify_key()
        answer = self._client.call(
            "POST",
            f"encrypt/{self._name}",
            "encrypting",
            {"plaintext": self._b64(plaintext), "associated_data": self._b64(context.encode())},
        )
        return _text(answer.get("ciphertext"), "a ciphertext")

    def decrypt(self, ciphertext: str, context: str) -> bytes:
        answer = self._client.call(
            "POST",
            f"decrypt/{self._name}",
            "decrypting",
            {"ciphertext": ciphertext, "associated_data": self._b64(context.encode())},
        )
        try:
            return base64.b64decode(_text(answer.get("plaintext"), "a plaintext"), validate=True)
        except ValueError as exc:
            raise KeyServiceError("the key service returned a malformed plaintext") from exc

    def check(self) -> None:
        if time.monotonic() < self._checked_until:
            return
        if self.decrypt(self.encrypt(_PROBE, "readiness"), "readiness") != _PROBE:
            raise KeyServiceError("the key service did not return what it encrypted")
        self._checked_until = time.monotonic() + CHECK_CACHE_SECONDS


class TransitPrivateKey(ec.EllipticCurvePrivateKey):
    """Lets ``cryptography`` build and sign a certificate with a key it never sees."""

    def __init__(self, key: TransitKey) -> None:
        self._key: TransitKey = key

    def sign(self, data: Buffer, signature_algorithm: ec.EllipticCurveSignatureAlgorithm) -> bytes:
        algorithm = signature_algorithm.algorithm
        if not isinstance(signature_algorithm, ec.ECDSA) or not isinstance(
            algorithm, hashes.SHA256
        ):
            raise KeyConfigurationError("the key service signs ECDSA with SHA-256 only")
        raw = self._key.sign(bytes(data))
        return utils.encode_dss_signature(
            int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")
        )

    def public_key(self) -> ec.EllipticCurvePublicKey:
        return self._key.public_key

    @property
    def curve(self) -> ec.EllipticCurve:
        return ec.SECP256R1()

    @property
    def key_size(self) -> int:
        return 256

    def exchange(self, algorithm: ec.ECDH, peer_public_key: ec.EllipticCurvePublicKey) -> bytes:
        raise KeyConfigurationError("the key service does not exchange keys")

    def private_numbers(self) -> ec.EllipticCurvePrivateNumbers:
        raise KeyConfigurationError("the private key cannot leave the key service")

    def private_bytes(
        self,
        encoding: serialization.Encoding,
        format: serialization.PrivateFormat,
        encryption_algorithm: serialization.KeySerializationEncryption,
    ) -> bytes:
        raise KeyConfigurationError("the private key cannot leave the key service")

    def __copy__(self) -> TransitPrivateKey:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> TransitPrivateKey:
        return self


def transit_client(
    settings: Settings, *, transport: httpx.BaseTransport | None = None
) -> TransitClient:
    missing = [
        name
        for name, value in (
            ("GATEWAY_TRANSIT_ADDRESS", settings.transit_address),
            ("GATEWAY_TRANSIT_ROLE_ID_FILE", settings.transit_role_id_file),
            ("GATEWAY_TRANSIT_SECRET_ID_FILE", settings.transit_secret_id_file),
        )
        if not value
    ]
    if missing or settings.transit_role_id_file is None or settings.transit_secret_id_file is None:
        raise KeyConfigurationError("the key service is not configured: set " + ", ".join(missing))
    return TransitClient(
        settings.transit_address,
        role_id_file=settings.transit_role_id_file,
        secret_id_file=settings.transit_secret_id_file,
        ca_file=settings.transit_ca_file,
        mount=settings.transit_mount,
        approle_mount=settings.transit_approle_mount,
        namespace=settings.transit_namespace,
        timeout=settings.transit_timeout_seconds,
        allow_plaintext=settings.is_dev,
        transport=transport,
    )
