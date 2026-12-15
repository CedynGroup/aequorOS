# pyright: standard
"""Drive the identity provider's pages as a supervisor's browser does."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlparse

from app.db.models import StaffAccount
from app.idp.accounts import create_account
from app.idp.totp import code_for, step_at
from tests.harness import Harness

REDIRECT = "http://localhost:3100/auth/callback"
EMAIL = "ama.mensah@bog.example"
PASSWORD = "Correct-Horse-42"


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    return verifier, challenge


def make_account(harness: Harness, groups: tuple[str, ...] = ("srg-senior-supervisors",)) -> str:
    with harness.ctx.db.session() as session:
        account = create_account(
            session,
            harness.ctx,
            email=EMAIL,
            name="Ama Mensah",
            given_name="Ama",
            family_name="Mensah",
            groups=list(groups),
            password=PASSWORD,
            created_by="test",
        )
        return account.subject


def authorize_params(challenge: str) -> dict[str, str]:
    return {
        "client_id": "srg-portal",
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "response_type": "code",
        "state": "s1",
        "nonce": "n1",
    }


def csrf_of(page: Any) -> str:
    match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert match is not None, page.text
    return match.group(1)


def submit_password(harness: Harness, challenge: str, email: str, password: str) -> Any:
    page = harness.client.get("/idp/authorize", params=authorize_params(challenge))
    assert page.status_code == 200
    form = {k: v for k, v in authorize_params(challenge).items() if not k.startswith("code_ch")}
    form.pop("response_type")
    return harness.client.post(
        "/idp/authorize",
        data={
            **form,
            "code_challenge": challenge,
            "email": email,
            "password": password,
            "csrf": csrf_of(page),
        },
        follow_redirects=False,
    )


def step_page(harness: Harness, **params: str) -> Any:
    return harness.client.get("/idp/second-step", params=params)


def submit_step(harness: Harness, page: Any, **fields: str) -> Any:
    return harness.client.post(
        "/idp/second-step", data={"csrf": csrf_of(page), **fields}, follow_redirects=False
    )


def secret_on(page: Any) -> bytes:
    """The key as a person would type it from the set-up page."""
    match = re.search(r'<p class="mono">([A-Z2-7 ]+)</p>', page.text)
    assert match is not None, page.text
    text = match.group(1).replace(" ", "")
    return base64.b32decode(text + "=" * (-len(text) % 8))


def code_now(harness: Harness, secret: bytes, offset: int = 0) -> str:
    return code_for(secret, step_at(harness.clock.now()) + offset)


def wrong_code(harness: Harness, secret: bytes) -> str:
    """A code no step near now produces."""
    near = {code_now(harness, secret, offset) for offset in range(-3, 4)}
    return next(f"{n:06d}" for n in range(1000) if f"{n:06d}" not in near)


def begin(harness: Harness, email: str = EMAIL, password: str = PASSWORD) -> tuple[str, Any]:
    """Password accepted: the PKCE verifier and the second step's page."""
    verifier, challenge = pkce()
    answer = submit_password(harness, challenge, email, password)
    assert answer.status_code == 303, answer.text
    assert answer.headers["location"] == "/idp/second-step"
    page = step_page(harness)
    assert page.status_code == 200, page.text
    return verifier, page


def enrol(harness: Harness) -> tuple[str, bytes, list[str], Any]:
    """Sign in for the first time: verifier, secret, recovery codes, and the redirect back."""
    verifier, page = begin(harness)
    assert "Set up your authenticator" in page.text
    secret = secret_on(page)
    confirmed = submit_step(harness, page, code=code_now(harness, secret))
    assert confirmed.headers["location"] == "/idp/second-step", confirmed.text
    page = step_page(harness)
    codes = re.findall(r"<li>([A-Z2-7-]+)</li>", page.text)
    return verifier, secret, codes, submit_step(harness, page)


def redeem(harness: Harness, redirect: Any, verifier: str) -> Any:
    assert redirect.status_code == 303, redirect.text
    query = parse_qs(urlparse(redirect.headers["location"]).query)
    assert query["state"] == ["s1"]
    return harness.client.post(
        "/idp/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": REDIRECT,
            "client_id": "srg-portal",
            "code_verifier": verifier,
        },
    )


_SECRETS: dict[tuple[int, str], bytes] = {}


def sign_in(harness: Harness, email: str = EMAIL, password: str = PASSWORD) -> str:
    """A complete sign-in, setting up the authenticator the first time. The ID token."""
    with harness.ctx.db.session() as session:
        subject = session.query(StaffAccount).one().subject
    known = _SECRETS.get((id(harness), subject))
    if known is None:
        verifier, secret, _, redirect = enrol(harness)
        _SECRETS[(id(harness), subject)] = secret
    else:
        harness.clock.advance(seconds=30)  # a code is accepted once
        verifier, page = begin(harness, email, password)
        redirect = submit_step(harness, page, code=code_now(harness, known), method="totp")
    token = redeem(harness, redirect, verifier)
    assert token.status_code == 200, token.text
    return token.json()["id_token"]
