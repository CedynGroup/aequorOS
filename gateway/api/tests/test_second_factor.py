# pyright: standard
"""The second factor of the gateway's own identity provider.

What is being protected: a stolen password alone must never open the portal, whichever way
it is tried: skipping the step, guessing codes, replaying one, using another browser, or
presenting an ID token that never saw a second factor.
"""

from __future__ import annotations

import re
import threading
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.core.settings import Settings
from app.db.models import AuditEntry, StaffAccount, StaffAuthenticator, StaffRecoveryCode
from app.idp import second_factor, totp
from app.idp.__main__ import main as idp_cli
from app.idp.tokens import mint_id_token
from app.keys.provider import KeyServiceError
from app.seed.synthetic_staff import DevStaff
from tests.harness import Harness, make_harness
from tests.sign_in import (
    EMAIL,
    PASSWORD,
    begin,
    code_now,
    csrf_of,
    enrol,
    make_account,
    pkce,
    redeem,
    secret_on,
    step_page,
    submit_password,
    submit_step,
    wrong_code,
)


def _actions(harness: Harness) -> list[tuple[str, dict[str, object]]]:
    with harness.ctx.db.session() as session:
        rows = session.scalars(select(AuditEntry).order_by(AuditEntry.seq)).all()
        return [(row.action, dict(row.detail)) for row in rows]


def _restore(harness: Harness, cookies: list[Cookie]) -> None:
    """Make the client the browser that held ``cookies``."""
    harness.client.cookies.clear()
    for cookie in cookies:
        harness.client.cookies.jar.set_cookie(cookie)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _amr(token: str) -> list[str]:
    import jwt

    return jwt.decode(token, options={"verify_signature": False})["amr"]


# --- RFC 6238 -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ],
)
def test_codes_match_the_rfc_6238_vectors(seconds: int, expected: str) -> None:
    assert totp.code_for(b"12345678901234567890", seconds // 30, digits=8) == expected


# --- setting up ---------------------------------------------------------------------


def test_a_password_alone_gets_a_set_up_page_and_no_code(harness: Harness) -> None:
    make_account(harness)
    _, challenge = pkce()
    answer = submit_password(harness, challenge, EMAIL, PASSWORD)
    assert answer.status_code == 303
    assert answer.headers["location"] == "/idp/second-step"  # not the portal
    cookie = answer.headers["set-cookie"]
    assert "HttpOnly" in cookie
    page = step_page(harness)
    assert "QR code for your authenticator app" in page.text
    assert 'role="img"' in page.text
    assert page.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    with harness.ctx.db.session() as session:
        account = session.query(StaffAccount).one()
        assert account.last_sign_in_at is None
        assert session.query(StaffAuthenticator).count() == 0
    assert [action for action, _ in _actions(harness)][-1] == "Password accepted"


def test_set_up_then_sign_in_carries_mfa_and_opens_the_portal(harness: Harness) -> None:
    subject = make_account(harness)
    verifier, secret, codes, redirect = enrol(harness)
    token = redeem(harness, redirect, verifier).json()["id_token"]
    assert _amr(token) == ["pwd", "mfa"]
    assert harness.client.get("/portal/api/me", headers=_bearer(token)).status_code == 200
    assert len(codes) == len(set(codes)) == 10

    with harness.ctx.db.session() as session:
        stored = session.query(StaffAuthenticator).one()
        assert totp.secret_text(secret) not in stored.secret
        assert harness.ctx.cipher.decrypt(stored.secret, subject) == secret
        with pytest.raises(Exception, match="integrity"):
            harness.ctx.cipher.decrypt(stored.secret, "another-account")
        hashes = {row.code_hash for row in session.query(StaffRecoveryCode)}
        assert len(hashes) == 10
        assert not any(code.replace("-", "") in h.upper() for code in codes for h in hashes)
    # Nothing secret reached the audit log.
    log = str(_actions(harness))
    assert totp.secret_text(secret) not in log
    assert not any(code in log for code in codes)

    harness.clock.advance(seconds=30)
    verifier, page = begin(harness)
    assert "Enter your code" in page.text
    assert "QR code for your authenticator app" not in page.text  # never shown again
    redirect = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert _amr(redeem(harness, redirect, verifier).json()["id_token"]) == ["pwd", "mfa"]


def test_a_wrong_confirmation_stores_nothing_and_can_be_retried(harness: Harness) -> None:
    make_account(harness)
    _, page = begin(harness)
    secret = secret_on(page)
    wrong = submit_step(harness, page, code=wrong_code(harness, secret))
    assert wrong.status_code == 422
    assert "does not match" in wrong.text
    assert secret_on(wrong) == secret  # the phone's entry stays good
    with harness.ctx.db.session() as session:
        assert session.query(StaffAuthenticator).count() == 0
        assert session.query(StaffAccount).one().failed_attempts == 0
    right = submit_step(harness, wrong, code=code_now(harness, secret))
    assert right.status_code == 303


def test_two_set_ups_at_once_leave_the_first(harness: Harness) -> None:
    make_account(harness)
    _, first = begin(harness)
    first_cookies = list(harness.client.cookies.jar)
    harness.client.cookies.clear()
    _, second = begin(harness)
    assert (
        submit_step(harness, second, code=code_now(harness, secret_on(second))).status_code == 303
    )
    _restore(harness, first_cookies)
    late = submit_step(harness, first, code=code_now(harness, secret_on(first)))
    assert late.status_code == 400
    with harness.ctx.db.session() as session:
        stored = session.query(StaffAuthenticator).one()
        assert harness.ctx.cipher.decrypt(stored.secret, stored.subject) == secret_on(second)


# --- checking codes -----------------------------------------------------------------


def test_a_code_is_accepted_once(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    _, page = begin(harness)
    replay = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert replay.status_code == 422
    assert "already used" in replay.text
    # An older step than the last accepted one is a replay too.
    older = submit_step(harness, page, code=code_now(harness, secret, -1), method="totp")
    assert "already used" in older.text
    # A phone one step ahead is accepted, and moves the mark forward.
    ahead = submit_step(harness, page, code=code_now(harness, secret, 1), method="totp")
    assert ahead.status_code == 303
    harness.clock.advance(seconds=30)
    _, page = begin(harness)
    again = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert again.status_code == 422


def test_codes_outside_the_window_are_refused(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(minutes=10)
    _, page = begin(harness)
    for offset in (-2, 2):
        refused = submit_step(harness, page, code=code_now(harness, secret, offset), method="totp")
        assert "incorrect" in refused.text


def test_wrong_codes_lock_the_account_and_the_password_does_not_clear_the_count(
    harness: Harness,
) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(minutes=1)
    for _ in range(4):
        # The right password each time: it must not start the count again.
        _, page = begin(harness)
        wrong = submit_step(harness, page, code=wrong_code(harness, secret), method="totp")
        assert wrong.status_code == 422
    _, page = begin(harness)
    locked = submit_step(harness, page, code=wrong_code(harness, secret), method="totp")
    assert locked.status_code == 401
    assert "locked after repeated failed sign-ins" in locked.text
    # Locked means locked: the right code in a sign-in already under way is refused as well,
    # and the password step refuses too.
    _, challenge = pkce()
    assert submit_password(harness, challenge, EMAIL, PASSWORD).status_code == 401
    assert "Account locked" in [action for action, _ in _actions(harness)]


def test_a_lock_stops_a_sign_in_already_at_its_second_step(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(minutes=1)
    _, page = begin(harness)
    held = list(harness.client.cookies.jar)
    _, challenge = pkce()
    for _ in range(5):
        submit_password(harness, challenge, EMAIL, "Not-The-Password-1")
    _restore(harness, held)
    refused = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert refused.status_code == 401


def test_endless_wrong_codes_need_an_administrator(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    wrong = 0
    answer: Any = None
    while wrong < second_factor.MAX_WRONG_CODES:
        harness.clock.advance(minutes=16)  # wait out each lock
        _, page = begin(harness)
        answer = submit_step(harness, page, code=wrong_code(harness, secret), method="totp")
        wrong += 1
        while answer.status_code == 422 and wrong < second_factor.MAX_WRONG_CODES:
            answer = submit_step(harness, page, code=wrong_code(harness, secret), method="totp")
            wrong += 1
    assert "Ask your administrator" in answer.text
    harness.clock.advance(minutes=16)
    _, page = begin(harness)
    blocked = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert blocked.status_code == 401
    with harness.ctx.db.session() as session:
        second_factor.clear_wrong_codes(session, session.query(StaffAccount).one().subject)
    _, page = begin(harness)
    opened = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert opened.status_code == 303


# --- the pending sign-in ------------------------------------------------------------


def test_the_second_step_belongs_to_one_browser_once_and_for_minutes(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(seconds=30)

    # Another browser, with the form but not the cookie.
    _, page = begin(harness)
    cookies = list(harness.client.cookies.jar)
    harness.client.cookies.clear()
    stolen = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert stolen.status_code == 400

    # The right browser, with a form from elsewhere.
    _restore(harness, cookies)
    forged = harness.client.post(
        "/idp/second-step",
        data={"csrf": "made-up", "code": code_now(harness, secret), "method": "totp"},
        follow_redirects=False,
    )
    assert forged.status_code == 400

    # Finished: the same request again goes nowhere.
    _restore(harness, cookies)
    done = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert done.status_code == 303
    _restore(harness, cookies)
    again = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert again.status_code == 400
    assert "Start again" in again.text
    assert 'href="http://localhost:3100/"' in again.text

    # Left too long.
    harness.clock.advance(minutes=1)
    _, page = begin(harness)
    harness.clock.advance(minutes=6)
    late = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert late.status_code == 400


def test_an_account_disabled_between_the_steps_gets_nothing(harness: Harness) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(seconds=30)
    _, page = begin(harness)
    with harness.ctx.db.session() as session:
        session.query(StaffAccount).one().status = "disabled"
    refused = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert refused.status_code == 400
    assert "location" not in refused.headers


# --- recovery codes and reset -------------------------------------------------------


def test_a_recovery_code_signs_in_once(harness: Harness) -> None:
    make_account(harness)
    _, _, codes, _ = enrol(harness)
    verifier, _ = begin(harness)
    page = step_page(harness, method="recovery_code")
    # Typed by hand: lower case, no hyphens.
    used = submit_step(
        harness, page, code=codes[0].lower().replace("-", " "), method="recovery_code"
    )
    assert used.headers["location"] == "/idp/second-step", used.text
    page = step_page(harness)
    assert "You have 9 recovery codes left" in page.text
    redirect = submit_step(harness, page, action="continue")
    assert _amr(redeem(harness, redirect, verifier).json()["id_token"]) == ["pwd", "mfa"]
    assert ("Used recovery code", {"recovery_codes_left": 9}) in _actions(harness)

    begin(harness)
    page = step_page(harness, method="recovery_code")
    again = submit_step(harness, page, code=codes[0], method="recovery_code")
    assert again.status_code == 422
    assert "already used" in again.text
    with harness.ctx.db.session() as session:
        assert session.query(StaffAccount).one().failed_attempts == 1


def test_a_recovery_code_can_replace_a_lost_authenticator(harness: Harness) -> None:
    make_account(harness)
    _, old_secret, codes, _ = enrol(harness)
    verifier, _ = begin(harness)
    page = step_page(harness, method="recovery_code")
    submit_step(harness, page, code=codes[0], method="recovery_code")
    submit_step(harness, step_page(harness), action="replace")
    page = step_page(harness)
    new_secret = secret_on(page)
    assert new_secret != old_secret
    submit_step(harness, page, code=code_now(harness, new_secret))
    page = step_page(harness)
    new_codes = re.findall(r"<li>([A-Z2-7-]+)</li>", page.text)
    assert not set(new_codes) & set(codes)
    assert redeem(harness, submit_step(harness, page), verifier).status_code == 200

    # The lost phone and the old codes are worth nothing now.
    harness.clock.advance(minutes=1)
    _, page = begin(harness)
    assert (
        submit_step(harness, page, code=code_now(harness, old_secret), method="totp").status_code
        == 422
    )
    assert submit_step(harness, page, code=codes[1], method="recovery_code").status_code == 422
    assert (
        submit_step(harness, page, code=code_now(harness, new_secret), method="totp").status_code
        == 303
    )
    with harness.ctx.db.session() as session:
        revoked = session.query(StaffAuthenticator).filter(
            StaffAuthenticator.revoked_at.is_not(None)
        )
        assert [row.secret for row in revoked] == [""]


def test_reset_mfa_command(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import app.idp.__main__ as command

    make_account(harness)
    enrol(harness)
    monkeypatch.setattr(command, "get_settings", lambda: harness.ctx.settings)
    monkeypatch.setattr(command, "create_app", lambda *_args, **_kwargs: harness.app)
    assert idp_cli(["list"]) == 0
    assert "authenticator set up" in capsys.readouterr().out
    assert idp_cli(["reset-mfa", "--email", EMAIL]) == 0
    assert _actions(harness)[-1][0] == "Reset staff account authenticator"
    assert idp_cli(["reset-mfa", "--email", EMAIL]) == 0
    assert "no authenticator to reset" in capsys.readouterr().out
    assert idp_cli(["reset-mfa", "--email", "nobody@bog.example"]) == 1
    _, page = begin(harness)
    assert "Set up your authenticator" in page.text


# --- the portal API and the settings ------------------------------------------------


def test_the_portal_api_refuses_a_token_without_the_second_factor(harness: Harness) -> None:
    staff = DevStaff(
        "kowusu", "Kofi Owusu", "Kofi", "Owusu", "k@bog.example", ("srg-supervisors",), ""
    )
    weak = mint_id_token(harness.ctx, staff, groups=staff.groups, mfa=False)
    refused = harness.client.get("/portal/api/me", headers=_bearer(weak))
    assert refused.status_code == 401
    assert "authenticator" in refused.json()["detail"]
    strong = mint_id_token(harness.ctx, staff, groups=staff.groups, mfa=True)
    assert harness.client.get("/portal/api/me", headers=_bearer(strong)).status_code == 200


def test_the_second_factor_cannot_be_switched_off_outside_local_and_test() -> None:
    for env in ("sandbox", "production"):
        assert Settings(env=env, idp_mfa_required=False).requires_mfa
    for env in ("local", "test"):
        assert Settings(env=env).requires_mfa
        assert not Settings(env=env, idp_mfa_required=False).requires_mfa


def test_where_it_is_optional_amr_stays_honest(
    tmp_path: Path, keys_dir: Path, sqlite_template: Path
) -> None:
    harness = make_harness(tmp_path, keys_dir, sqlite_template, idp_mfa_required=False)
    make_account(harness)
    verifier, challenge = pkce()
    redirect = submit_password(harness, challenge, EMAIL, PASSWORD)
    assert _amr(redeem(harness, redirect, verifier).json()["id_token"]) == ["pwd"]


def test_cookies_are_secure_over_https(
    tmp_path: Path, keys_dir: Path, sqlite_template: Path
) -> None:
    harness = make_harness(tmp_path, keys_dir, sqlite_template, env="sandbox")
    harness.ctx.settings.base_url = "https://gateway.example"
    _, challenge = pkce()
    from tests.sign_in import authorize_params

    page = harness.client.get("/idp/authorize", params=authorize_params(challenge))
    assert "Secure" in page.headers["set-cookie"]


def test_a_key_outage_signs_nobody_in_and_keeps_the_step(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(seconds=30)
    _, page = begin(harness)

    def down(_ciphertext: str, _context: str) -> bytes:
        raise KeyServiceError("down")

    with monkeypatch.context() as outage:
        outage.setattr(harness.ctx.cipher, "decrypt", down)
        refused = submit_step(harness, page, code=code_now(harness, secret), method="totp")
    assert refused.status_code == 503
    assert "temporarily unavailable" in refused.text
    assert csrf_of(refused) == csrf_of(page)
    assert (
        submit_step(harness, page, code=code_now(harness, secret), method="totp").status_code == 303
    )


def test_one_code_sent_many_times_at_once_is_accepted_once(pg_harness: Harness) -> None:
    """Postgres: each request holds its own pending sign-in, as separate browsers would."""
    harness = pg_harness
    subject = make_account(harness)
    _, secret, _, _ = enrol(harness)
    harness.clock.advance(seconds=30)
    code = code_now(harness, secret)
    outcomes: list[str] = []
    barrier = threading.Barrier(4)

    def attempt() -> None:
        barrier.wait()
        with harness.ctx.db.session() as session:
            outcomes.append(
                second_factor.check(session, harness.ctx, subject, code, "totp").outcome
            )

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["accepted", "replayed", "replayed", "replayed"]
    with harness.ctx.db.session() as session:
        assert session.query(StaffAccount).one().failed_attempts == 3  # none lost to the race
