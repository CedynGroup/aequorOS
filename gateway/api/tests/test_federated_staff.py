# pyright: standard
"""Staff sign-in through a federated provider (Keycloak), as the portal sends it.

Tokens here are RS256, signed the way Keycloak signs them, and carry Keycloak's claim
shapes: ``amr`` from the realm's AMR mapper and ``groups`` with or without a path.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app.auth.staff import SECOND_FACTOR_METHODS, has_second_factor
from tests.harness import Harness, make_harness

ISSUER = "https://sso.example/realms/aequoros"
KID = "keycloak-rs256"


class _Resolver:
    def __init__(self, key: rsa.RSAPublicKey) -> None:
        self.key = key

    def key_for(self, kid: str | None, alg: str) -> object | None:
        return self.key if kid == KID and alg == "RS256" else None


@pytest.fixture(scope="module")
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def federated(
    tmp_path: Path, keys_dir: Path, sqlite_template: Path, signing_key: rsa.RSAPrivateKey
) -> Harness:
    harness = make_harness(tmp_path, keys_dir, sqlite_template, oidc_issuer=ISSUER)
    harness.app.state.staff_resolver = _Resolver(signing_key.public_key())
    return harness


def _token(harness: Harness, key: rsa.RSAPrivateKey, **overrides: Any) -> str:
    now = harness.clock.now()
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": "srg-portal",
        "sub": "f6c1a6de-7b8a-4f43-9d61-1c1f0c3b9a10",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=1)).timestamp()),
        "name": "Ama Mensah",
        "given_name": "Ama",
        "family_name": "Mensah",
        "email": "ama.mensah@bog.example",
        "groups": ["srg-supervisors"],
        "amr": ["pwd", "otp"],
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


def _me(harness: Harness, token: str) -> Any:
    return harness.client.get("/portal/api/me", headers={"Authorization": f"Bearer {token}"})


def test_a_keycloak_token_with_password_and_authenticator_signs_in(
    federated: Harness, signing_key: rsa.RSAPrivateKey
) -> None:
    response = _me(federated, _token(federated, signing_key))
    assert response.status_code == 200, response.text
    assert "supervisor" in response.text


@pytest.mark.parametrize(
    "amr", [None, [], ["pwd"], ["pwd", "kba"], "otp", ["otp"], ["hwk"], ["swk"]]
)
def test_a_keycloak_token_without_a_second_factor_is_refused(
    federated: Harness, signing_key: rsa.RSAPrivateKey, amr: Any
) -> None:
    response = _me(federated, _token(federated, signing_key, amr=amr))
    assert response.status_code == 401
    assert "authenticator code" in response.text


def test_the_second_factor_cannot_be_waived_for_keycloak_in_production() -> None:
    from app.core.settings import Settings

    settings = Settings(env="production", oidc_issuer=ISSUER, idp_mfa_required=False)
    assert settings.requires_mfa
    assert not settings.uses_builtin_idp


def test_a_top_level_group_path_maps_and_a_nested_one_does_not(
    federated: Harness, signing_key: rsa.RSAPrivateKey
) -> None:
    path = _token(federated, signing_key, groups=["/srg-supervisors"])
    assert _me(federated, path).status_code == 200
    nested = _token(federated, signing_key, groups=["/other/srg-supervisors"])
    assert _me(federated, nested).status_code == 403


def test_tokens_for_another_client_or_issuer_or_key_are_refused(
    federated: Harness, signing_key: rsa.RSAPrivateKey
) -> None:
    assert _me(federated, _token(federated, signing_key, aud="aequoros-console")).status_code == 401
    assert _me(federated, _token(federated, signing_key, iss=ISSUER + "-other")).status_code == 401
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert _me(federated, _token(federated, stranger)).status_code == 401
    federated.clock.advance(hours=2)
    assert _me(federated, _token(federated, signing_key, exp=1)).status_code == 401


def test_second_factor_methods_follow_rfc_8176() -> None:
    assert {"otp", "hwk", "swk"} == SECOND_FACTOR_METHODS
    assert has_second_factor(("pwd", "otp"))
    assert has_second_factor(("pwd", "hwk"))
    assert has_second_factor(("pwd", "mfa"))
    assert has_second_factor(("mfa",))
    assert not has_second_factor(("hwk",))
    assert not has_second_factor(("otp",))
    assert not has_second_factor(("pwd",))
    assert not has_second_factor(())
