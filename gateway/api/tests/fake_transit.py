# pyright: standard
"""A Transit engine behind ``httpx.MockTransport``: real P-256 and AES-GCM, real AppRole
rules, and switches for the ways a key service goes wrong.

It stands in for OpenBao on every run. ``tests/test_key_service.py`` also runs the same
provider against a real server when ``GATEWAY_TEST_OPENBAO_ADDR`` is set (CI does).
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SIGNING_KEYS = ("gateway-receipt", "gateway-audit", "gateway-idp", "gateway-client-ca")


@dataclass
class FakeKey:
    type: str = "ecdsa-p256"
    versions: list[Any] = field(default_factory=list)
    flags: dict[str, bool] = field(
        default_factory=lambda: {
            "exportable": False,
            "allow_plaintext_backup": False,
            "deletion_allowed": False,
        }
    )

    def rotate(self) -> None:
        self.versions.append(
            ec.generate_private_key(ec.SECP256R1()) if self.type == "ecdsa-p256" else os.urandom(32)
        )


class FakeTransit:
    def __init__(self) -> None:
        self.role_id, self.secret_id = "role-1", "secret-1"
        self.tokens: set[str] = set()
        self.sign_ins = 0
        self.requests: list[str] = []
        self.unreachable = False
        self.sealed = False
        self.tamper = False
        self.keys = {name: FakeKey() for name in SIGNING_KEYS}
        self.keys["gateway-secrets"] = FakeKey(type="aes256-gcm96")
        for key in self.keys.values():
            key.rotate()

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def settings(self, directory: Path) -> dict[str, Any]:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "role-id").write_text(self.role_id + "\n")
        (directory / "secret-id").write_text(self.secret_id + "\n")
        return {
            "key_store": "transit",
            "transit_address": "https://keys.example:8200",
            "transit_role_id_file": directory / "role-id",
            "transit_secret_id_file": directory / "secret-id",
        }

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1/")
        self.requests.append(f"{request.method} {path}")
        if self.unreachable:
            raise httpx.ConnectError("refused", request=request)
        if self.sealed:
            return httpx.Response(503, json={"errors": ["Vault is sealed"]})
        body = json.loads(request.content) if request.content else {}
        if path == "auth/approle/login":
            if (body["role_id"], body["secret_id"]) != (self.role_id, self.secret_id):
                return httpx.Response(400, json={"errors": ["invalid role or secret ID"]})
            self.sign_ins += 1
            token = f"token-{self.sign_ins}"
            self.tokens.add(token)
            return httpx.Response(200, json={"auth": {"client_token": token, "lease_duration": 60}})
        if request.headers.get("X-Vault-Token") not in self.tokens:
            return httpx.Response(403, json={"errors": ["permission denied"]})
        _, operation, name, *rest = path.split("/")
        key = self.keys.get(name)
        if key is None:
            return httpx.Response(404, json={"errors": []})
        answer = getattr(self, f"_{operation}")(key, body, rest)
        if answer is None:
            return httpx.Response(400, json={"errors": ["invalid request"]})
        return httpx.Response(200, json={"data": answer})

    def _keys(self, key: FakeKey, _body: Any, _rest: list[str]) -> Any:
        if key.type != "ecdsa-p256":
            return {"type": key.type, **key.flags, "keys": {"1": 1764000000}}
        return {
            "type": key.type,
            **key.flags,
            "keys": {
                str(n): {
                    "public_key": private.public_key()
                    .public_bytes(
                        serialization.Encoding.PEM,
                        serialization.PublicFormat.SubjectPublicKeyInfo,
                    )
                    .decode()
                }
                for n, private in enumerate(key.versions, 1)
            },
        }

    def _sign(self, key: FakeKey, body: Any, rest: list[str]) -> Any:
        assert rest == ["sha2-256"]
        assert body["prehashed"] is True
        assert body["marshaling_algorithm"] == "jws"
        version = body["key_version"]
        digest = base64.b64decode(body["input"])
        assert len(digest) == 32
        if self.tamper:
            digest = bytes(32)
        der = key.versions[version - 1].sign(digest, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        r, s = utils.decode_dss_signature(der)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return {
            "signature": f"vault:v{version}:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")
        }

    def _encrypt(self, key: FakeKey, body: Any, _rest: list[str]) -> Any:
        nonce = os.urandom(12)
        sealed = AESGCM(key.versions[-1]).encrypt(
            nonce, base64.b64decode(body["plaintext"]), base64.b64decode(body["associated_data"])
        )
        version = len(key.versions)
        return {"ciphertext": f"vault:v{version}:" + base64.b64encode(nonce + sealed).decode()}

    def _decrypt(self, key: FakeKey, body: Any, _rest: list[str]) -> Any:
        _, version, text = body["ciphertext"].split(":")
        sealed = base64.b64decode(text)
        try:
            plain = AESGCM(key.versions[int(version[1:]) - 1]).decrypt(
                sealed[:12], sealed[12:], base64.b64decode(body["associated_data"])
            )
        except InvalidTag:
            return None
        return {"plaintext": base64.b64encode(plain).decode()}
