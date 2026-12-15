"""The second factor of a staff account: set up, check, recover, reset.

A wrong code counts towards the same lockout as a wrong password. Because a lock ends by
itself, wrong codes are also counted across locks: after ``MAX_WRONG_CODES`` without a right
one, whoever is trying knows the password and not the code, and only an administrator can
open the account again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit.chain import append
from app.core.context import AppContext
from app.db.models import StaffAccount, StaffAuthenticator, StaffRecoveryCode
from app.idp.accounts import IDENTITY_PROVIDER, account_actor, is_locked, record_failure
from app.idp.totp import matching_step, new_recovery_codes, recovery_code_hash

MAX_WRONG_CODES = 30

Method = Literal["totp", "recovery_code"]
CheckOutcome = Literal["accepted", "incorrect", "replayed", "locked", "blocked", "gone"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    outcome: CheckOutcome
    recovery_codes_left: int = 0


def locked_account(session: Session, subject: str) -> StaffAccount | None:
    """The account, its row held until commit so parallel attempts are counted one by one."""
    return session.scalars(
        select(StaffAccount).where(StaffAccount.subject == subject).with_for_update()
    ).first()


def authenticator_of(session: Session, subject: str) -> StaffAuthenticator | None:
    return session.scalars(
        select(StaffAuthenticator).where(
            StaffAuthenticator.subject == subject, StaffAuthenticator.revoked_at.is_(None)
        )
    ).first()


def set_up(
    session: Session,
    ctx: AppContext,
    subject: str,
    secret: bytes,
    step: int,
    *,
    replaces: str | None,
) -> list[str] | None:
    """Store a confirmed authenticator and return its recovery codes, this once.

    ``None`` when the account changed since the set-up began: it was disabled or locked, or
    its authenticator is no longer the one (or none) this set-up was to replace.
    """
    account = locked_account(session, subject)
    if account is None or account.status != "active" or is_locked(ctx, account):
        return None
    existing = authenticator_of(session, subject)
    if (existing.id if existing is not None else None) != replaces:
        return None
    if existing is not None:
        _revoke(session, ctx, existing)
    authenticator = StaffAuthenticator(
        subject=subject,
        secret=ctx.cipher.encrypt(secret, subject),
        last_step=step,
        failed_codes=0,
        created_at=ctx.clock.now(),
        revoked_at=None,
    )
    session.add(authenticator)
    session.flush()
    codes = new_recovery_codes()
    session.add_all(
        StaffRecoveryCode(
            authenticator_id=authenticator.id,
            code_hash=recovery_code_hash(subject, code),
            used_at=None,
        )
        for code in codes
    )
    append(
        session,
        ctx.keys,
        ctx.clock,
        actor=account_actor(account),
        category="credential",
        action="Replaced authenticator" if replaces else "Set up authenticator",
        object_type="staff_account",
        object_ref=subject,
        detail={"recovery_codes": len(codes)},
    )
    return codes


def check(
    session: Session, ctx: AppContext, subject: str, code: str, method: Method
) -> CheckResult:
    """Check one code and record the attempt. The caller commits."""
    account = locked_account(session, subject)
    if account is None or account.status != "active":
        return CheckResult("gone")
    authenticator = authenticator_of(session, subject)
    if authenticator is None:
        return CheckResult("gone")
    if is_locked(ctx, account):
        return _refused(session, ctx, account, "locked", "locked")
    if authenticator.failed_codes >= MAX_WRONG_CODES:
        return _refused(session, ctx, account, "blocked", "too_many_incorrect_codes")
    if method == "recovery_code":
        return _check_recovery_code(session, ctx, account, authenticator, code)
    step = matching_step(ctx.cipher.decrypt(authenticator.secret, subject), code, ctx.clock.now())
    if step is None:
        return _wrong(session, ctx, account, authenticator, "incorrect_code")
    if step <= authenticator.last_step:
        result = _wrong(session, ctx, account, authenticator, "replayed_code")
        return CheckResult("replayed") if result.outcome == "incorrect" else result
    authenticator.last_step = step
    authenticator.failed_codes = 0
    return CheckResult("accepted")


def _check_recovery_code(
    session: Session,
    ctx: AppContext,
    account: StaffAccount,
    authenticator: StaffAuthenticator,
    code: str,
) -> CheckResult:
    stored = session.scalars(
        select(StaffRecoveryCode).where(
            StaffRecoveryCode.authenticator_id == authenticator.id,
            StaffRecoveryCode.code_hash == recovery_code_hash(account.subject, code),
        )
    ).first()
    if stored is None or stored.used_at is not None:
        reason = "incorrect_recovery_code" if stored is None else "used_recovery_code"
        return _wrong(session, ctx, account, authenticator, reason)
    stored.used_at = ctx.clock.now()
    authenticator.failed_codes = 0
    session.flush()
    left = session.scalar(
        select(func.count())
        .select_from(StaffRecoveryCode)
        .where(
            StaffRecoveryCode.authenticator_id == authenticator.id,
            StaffRecoveryCode.used_at.is_(None),
        )
    )
    remaining = int(left or 0)
    append(
        session,
        ctx.keys,
        ctx.clock,
        actor=account_actor(account),
        category="credential",
        action="Used recovery code",
        object_type="staff_account",
        object_ref=account.subject,
        detail={"recovery_codes_left": remaining},
    )
    return CheckResult("accepted", remaining)


def _wrong(
    session: Session,
    ctx: AppContext,
    account: StaffAccount,
    authenticator: StaffAuthenticator,
    reason: str,
) -> CheckResult:
    authenticator.failed_codes += 1
    locked = record_failure(session, ctx, account, reason)
    if authenticator.failed_codes >= MAX_WRONG_CODES:
        return CheckResult("blocked")
    return CheckResult("locked" if locked else "incorrect")


def _refused(
    session: Session, ctx: AppContext, account: StaffAccount, outcome: CheckOutcome, reason: str
) -> CheckResult:
    append(
        session,
        ctx.keys,
        ctx.clock,
        actor=account_actor(account),
        category="sign_in",
        action="Sign-in refused",
        object_type="staff_account",
        object_ref=account.subject,
        detail={"reason": reason},
    )
    return CheckResult(outcome)


def _revoke(session: Session, ctx: AppContext, authenticator: StaffAuthenticator) -> None:
    authenticator.revoked_at = ctx.clock.now()
    authenticator.secret = ""
    session.flush()


def clear_wrong_codes(session: Session, subject: str) -> None:
    authenticator = authenticator_of(session, subject)
    if authenticator is not None:
        authenticator.failed_codes = 0


def reset(session: Session, ctx: AppContext, account: StaffAccount, *, by: str) -> bool:
    """Remove the account's authenticator and recovery codes; the next sign-in sets up a
    new one. ``False`` when there was none."""
    authenticator = authenticator_of(session, account.subject)
    if authenticator is None:
        return False
    _revoke(session, ctx, authenticator)
    append(
        session,
        ctx.keys,
        ctx.clock,
        actor=IDENTITY_PROVIDER,
        category="credential",
        action="Reset staff account authenticator",
        object_type="staff_account",
        object_ref=account.subject,
        detail={"email": account.email, "by": by},
    )
    return True
