"""The operator API's second-factor rule for non-Google providers (Keycloak)."""

from __future__ import annotations

import pytest

from app.core.config import OperatorSettings
from app.operator.services import workforce
from app.operator.services.workforce import WorkforceDenied, has_second_factor, verify_claims


def _settings(**overrides: object) -> OperatorSettings:
    values: dict[str, object] = {
        "OPERATOR_OIDC_ISSUER": "https://sso.example.test/realms/aequoros",
        "OPERATOR_OIDC_CLIENT_ID": "aequoros-console",
    }
    values.update(overrides)
    return OperatorSettings.model_validate(values)


@pytest.mark.parametrize(
    ("amr", "expected"),
    [
        (["pwd", "otp"], True),
        (["mfa"], True),
        (["hwk", "pwd"], True),
        (["swk", "pwd"], True),
        (["otp"], False),  # one factor alone is not two
        (["hwk"], False),
        (["swk"], False),
        (["pwd"], False),
        ([], False),
        ("otp", False),  # a string is not the RFC 8176 array
        ([1, None], False),
        (None, False),
    ],
)
def test_second_factor_is_read_from_amr(amr: object, expected: bool) -> None:
    claims: dict[str, object] = {} if amr is None else {"amr": amr}
    assert has_second_factor(claims) is expected  # pyright: ignore[reportArgumentType]


def test_a_keycloak_sign_in_without_a_second_factor_is_denied() -> None:
    with pytest.raises(WorkforceDenied, match="second factor"):
        verify_claims({"amr": ["pwd"]}, _settings())


def test_a_keycloak_sign_in_with_a_code_passes() -> None:
    verify_claims({"amr": ["pwd", "otp"]}, _settings())


def test_the_methods_are_the_rfc_8176_second_factors() -> None:
    assert frozenset({"otp", "hwk", "swk"}) == workforce.SECOND_FACTOR_METHODS
