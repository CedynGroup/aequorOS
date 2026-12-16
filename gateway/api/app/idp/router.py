"""The gateway's own OpenID provider for supervisors (``/idp``, SPEC Part 4).

Authorization code flow with S256 PKCE for the portal, a public client: the portal
redirects here, the supervisor signs in with their email, password and authenticator code,
and the portal exchanges the authorization code for an ID token signed with the provider
key. The portal never sees a password. Mounted only when no external provider is federated
(``Settings.uses_builtin_idp``).

Two steps. ``/authorize`` checks the password and issues nothing: it starts a pending
sign-in, held on the server and reached only through a random token in this browser's
cookie. ``/second-step`` sets up or checks the authenticator and only then issues the
authorization code.

Every form carries a double-submit or server-held token, so a page elsewhere cannot sign a
supervisor into an account of its choosing.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import time
from datetime import timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Cookie, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.clock import utc
from app.core.context import AppContext, app_state, get_ctx
from app.core.encoding import b64url_encode
from app.core.errors import ApiError
from app.db.models import StaffAccount
from app.idp import pages, second_factor
from app.idp.accounts import SignInResult, check_password, complete_sign_in
from app.idp.state import AuthorizeRequest, IdpState, PendingCode, PendingSignIn
from app.idp.tokens import ID_TOKEN_SECONDS, AccountIdentity, mint_id_token
from app.idp.totp import matching_step, new_secret
from app.keys.provider import KeyConfigurationError, jwks_document

router = APIRouter(prefix="/idp", include_in_schema=False)
_log = logging.getLogger("srg.idp")

CODE_TTL_SECONDS = 120
CSRF_COOKIE = "aequoros_idp_csrf"
STEP_COOKIE = "aequoros_idp_step"
#: Time to enter a code; and to install an app, scan and confirm, or save recovery codes.
VERIFY_MINUTES = 5
SET_UP_MINUTES = 15
MAX_SET_UP_FAILURES = 10


def _state(request: Request) -> IdpState:
    state = app_state(request, "idp")
    if not isinstance(state, IdpState):
        raise ApiError("not_found")
    return state


def _check_client(ctx: AppContext, client_id: str, redirect_uri: str) -> None:
    if client_id != ctx.settings.oidc_audience:
        raise ApiError("invalid_request", "Unknown client_id.")
    if not ctx.settings.allows_redirect(redirect_uri):
        raise ApiError("invalid_request", "redirect_uri is not registered with this provider.")


@router.get("/.well-known/openid-configuration")
def discovery(request: Request) -> JSONResponse:
    issuer = get_ctx(request).settings.idp_issuer
    return JSONResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token",
            "jwks_uri": issuer + "/jwks",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["ES256"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": ["openid", "profile", "email", "groups"],
            "claims_supported": [
                "sub",
                "name",
                "given_name",
                "family_name",
                "email",
                "groups",
                "amr",
            ],
        }
    )


@router.get("/icon.svg")
def icon() -> Response:
    """The sign-in pages' favicon: the AequorOS mark, as on the portal."""
    return Response(
        pages.ICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/jwks")
def jwks(request: Request) -> JSONResponse:
    return JSONResponse(jwks_document(get_ctx(request).keys.public_keys("devidp")))


def _set_cookie(ctx: AppContext, response: Response, name: str, value: str, age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=age,
        httponly=True,
        secure=ctx.settings.secure_cookies,
        samesite="lax",
        path="/idp",
    )


def _password_page(
    ctx: AppContext,
    hidden: dict[str, str],
    *,
    email: str = "",
    error: str | None = None,
    status: int = 200,
) -> HTMLResponse:
    csrf = secrets.token_urlsafe(24)
    response = pages.password_page(
        {**hidden, "csrf": csrf}, email=email, error=error, status=status
    )
    _set_cookie(ctx, response, CSRF_COOKIE, csrf, 1800)
    return response


@router.get("/authorize", response_class=HTMLResponse)
def authorize_page(
    request: Request,
    client_id: Annotated[str, Query()],
    redirect_uri: Annotated[str, Query()],
    code_challenge: Annotated[str, Query()],
    response_type: Annotated[str, Query()] = "code",
    code_challenge_method: Annotated[str, Query()] = "S256",
    state: Annotated[str, Query()] = "",
    nonce: Annotated[str, Query()] = "",
    scope: Annotated[str, Query()] = "openid",
) -> HTMLResponse:
    ctx = get_ctx(request)
    _check_client(ctx, client_id, redirect_uri)
    if response_type != "code" or code_challenge_method != "S256" or not code_challenge:
        raise ApiError("invalid_request", "Only response_type=code with S256 PKCE is supported.")
    return _password_page(
        ctx,
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": code_challenge,
            "state": state,
            "nonce": nonce,
            "scope": scope,
        },
    )


def _refusal(result: SignInResult) -> str:
    """What the supervisor is told. Read inside the session: it touches the account."""
    if result.outcome == "locked" and result.account is not None:
        return _locked_message(result.account)
    if result.outcome == "disabled":
        return "This account is disabled. Ask your administrator."
    return "The email or password is incorrect."


def _locked_message(account: StaffAccount) -> str:
    until = account.locked_until
    when = f" after {utc(until):%H:%M} GMT" if until is not None else " later"
    return (
        "This account is locked after repeated failed sign-ins. Try again"
        f"{when}, or ask your administrator to unlock it."
    )


_UNAVAILABLE = "Sign-in is temporarily unavailable. Try again in a few minutes."


@router.post("/authorize", response_model=None)
def authorize_submit(
    request: Request,
    email: Annotated[str, Form(max_length=200)],
    password: Annotated[str, Form(max_length=1024)],
    csrf: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    redirect_uri: Annotated[str, Form()],
    code_challenge: Annotated[str, Form()],
    state: Annotated[str, Form()] = "",
    nonce: Annotated[str, Form()] = "",
    scope: Annotated[str, Form()] = "openid",
    csrf_cookie: Annotated[str | None, Cookie(alias=CSRF_COOKIE)] = None,
) -> Response:
    ctx = get_ctx(request)
    _check_client(ctx, client_id, redirect_uri)
    if not code_challenge:
        raise ApiError("invalid_request", "PKCE code_challenge is required.")
    hidden = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": code_challenge,
        "state": state,
        "nonce": nonce,
        "scope": scope,
    }
    if not csrf_cookie or not secrets.compare_digest(csrf.encode(), csrf_cookie.encode()):
        return _password_page(
            ctx,
            hidden,
            email=email,
            error="This sign-in form was already used or has expired. Enter your details again.",
            status=400,
        )
    asked = AuthorizeRequest(client_id, redirect_uri, code_challenge, state, nonce)
    now = ctx.clock.now()
    pending: PendingSignIn | None = None
    subject: str | None = None
    refusal = ""
    try:
        with ctx.db.session() as session:
            result = check_password(session, ctx, email, password)
            account = result.account
            if result.outcome != "password_accepted" or account is None:
                refusal = _refusal(result)
            else:
                subject = account.subject
                enrolled = second_factor.authenticator_of(session, subject) is not None
                if enrolled:
                    expires = now + timedelta(minutes=VERIFY_MINUTES)
                    pending = PendingSignIn(subject, account.email, asked, "verify", expires)
                elif ctx.settings.requires_mfa:
                    expires = now + timedelta(minutes=SET_UP_MINUTES)
                    pending = PendingSignIn(
                        subject, account.email, asked, "set_up", expires, secret=new_secret()
                    )
                else:
                    complete_sign_in(session, ctx, account, second_factor=None)
    except KeyConfigurationError:
        _log.exception("sign-in refused: key custody is unavailable")
        return _password_page(ctx, hidden, email=email, error=_UNAVAILABLE, status=503)
    if subject is None:
        return _password_page(ctx, hidden, email=email, error=refusal, status=401)
    if pending is None:
        return _return_to_portal(request, asked, subject, mfa=False)
    token = _state(request).begin(pending, now)
    response = RedirectResponse("/idp/second-step", status_code=303)
    response.delete_cookie(CSRF_COOKIE, path="/idp")
    _set_cookie(ctx, response, STEP_COOKIE, token, SET_UP_MINUTES * 60 * 2)
    return response


def _return_to_portal(
    request: Request, asked: AuthorizeRequest, subject: str, *, mfa: bool
) -> Response:
    """Issue the authorization code: the sign-in is complete."""
    code = _state(request).issue(
        PendingCode(
            subject=subject,
            client_id=asked.client_id,
            redirect_uri=asked.redirect_uri,
            code_challenge=asked.code_challenge,
            nonce=asked.nonce or None,
            mfa=mfa,
            expires=time.monotonic() + CODE_TTL_SECONDS,
        )
    )
    params = {"code": code}
    if asked.state:
        params["state"] = asked.state
    separator = "&" if "?" in asked.redirect_uri else "?"
    response = RedirectResponse(asked.redirect_uri + separator + urlencode(params), status_code=303)
    for cookie in (CSRF_COOKIE, STEP_COOKIE):
        response.delete_cookie(cookie, path="/idp")
    return response


# --- the second step ------------------------------------------------------------------


def _stopped(
    ctx: AppContext, title: str, message: str, *, status: int, asked: AuthorizeRequest | None = None
) -> Response:
    prefixes = ctx.settings.redirect_prefixes()
    back = asked.redirect_uri if asked is not None else (prefixes[0] if prefixes else "")
    response = pages.stopped_page(
        title, message, portal_origin=pages.origin_of(back), status=status
    )
    response.delete_cookie(STEP_COOKIE, path="/idp")
    return response


def _expired(ctx: AppContext) -> Response:
    return _stopped(
        ctx,
        "Start your sign-in again",
        "This sign-in took too long or was already completed. Nothing was changed.",
        status=400,
    )


def _step_page(
    pending: PendingSignIn, *, recovery: bool = False, error: str | None = None, status: int = 200
) -> Response:
    origin = pages.origin_of(pending.request.redirect_uri)
    if pending.stage == "set_up":
        return pages.set_up_page(
            pending.csrf,
            pending.secret,
            email=pending.email,
            return_origin=origin,
            error=error,
            status=status,
        )
    if pending.stage == "recovery_codes":
        return pages.recovery_codes_page(pending.csrf, pending.recovery_codes, return_origin=origin)
    if pending.stage == "recovered":
        return pages.recovered_page(pending.csrf, pending.recovery_codes_left, return_origin=origin)
    return pages.verify_page(
        pending.csrf, recovery=recovery, return_origin=origin, error=error, status=status
    )


@router.get("/second-step", response_model=None)
def second_step_page(
    request: Request,
    method: Annotated[str, Query(max_length=20)] = "totp",
    step: Annotated[str | None, Cookie(alias=STEP_COOKIE)] = None,
) -> Response:
    ctx = get_ctx(request)
    pending = _state(request).look(step, ctx.clock.now())
    if pending is None:
        return _expired(ctx)
    return _step_page(pending, recovery=method == "recovery_code")


@router.post("/second-step", response_model=None)
def second_step_submit(
    request: Request,
    csrf: Annotated[str, Form(max_length=200)],
    code: Annotated[str, Form(max_length=40)] = "",
    method: Annotated[str, Form(max_length=20)] = "totp",
    action: Annotated[str, Form(max_length=20)] = "continue",
    step: Annotated[str | None, Cookie(alias=STEP_COOKIE)] = None,
) -> Response:
    ctx = get_ctx(request)
    state = _state(request)
    pending = state.take(step, ctx.clock.now())
    if pending is None or step is None:
        return _expired(ctx)
    if not secrets.compare_digest(csrf.encode(), pending.csrf.encode()):
        state.put_back(step, pending)
        return _expired(ctx)
    recovery = method == "recovery_code"
    try:
        if pending.stage == "set_up":
            response = _confirm_set_up(ctx, pending, code)
        elif pending.stage == "verify":
            response = _verify(request, pending, code, recovery=recovery)
        elif pending.stage == "recovered" and action == "replace":
            response = _begin_replacement(ctx, pending)
        else:
            response = _finish(request, pending)
    except KeyConfigurationError:
        _log.exception("second step refused: key custody is unavailable")
        state.put_back(step, pending)
        if pending.stage in ("set_up", "verify"):
            return _step_page(pending, recovery=recovery, error=_UNAVAILABLE, status=503)
        return _stopped_keeping_sign_in(ctx)
    if response is None:
        state.put_back(step, pending)
        return RedirectResponse("/idp/second-step", status_code=303)
    if response.status_code == 422:
        # A wrong code: the same sign-in goes on, until its original expiry.
        state.put_back(step, pending)
    return response


def _stopped_keeping_sign_in(ctx: AppContext) -> Response:
    prefixes = ctx.settings.redirect_prefixes()
    return pages.stopped_page(
        "Sign-in is temporarily unavailable",
        "Go back and try again in a few minutes.",
        portal_origin=pages.origin_of(prefixes[0] if prefixes else ""),
        status=503,
    )


# The handlers below return ``None`` when the sign-in moved to its next stage, a 422 page
# when the same stage is to be tried again, and any other response when it is over.


def _confirm_set_up(ctx: AppContext, pending: PendingSignIn, code: str) -> Response | None:
    step = matching_step(pending.secret, code, ctx.clock.now())
    if step is None:
        # Not a guess at a secret (the page shows it), so it does not count towards a lock.
        pending.set_up_failures += 1
        if pending.set_up_failures >= MAX_SET_UP_FAILURES:
            return _expired(ctx)
        return _step_page(
            pending,
            error="That code does not match. Check that your phone sets its time automatically, "
            "then enter the code the app shows now.",
            status=422,
        )
    with ctx.db.session() as session:
        codes = second_factor.set_up(
            session, ctx, pending.subject, pending.secret, step, replaces=pending.replaces
        )
    if codes is None:
        return _expired(ctx)
    pending.secret = b""
    pending.recovery_codes = codes
    pending.second_factor = "totp"
    pending.stage = "recovery_codes"
    pending.expires = ctx.clock.now() + timedelta(minutes=SET_UP_MINUTES)
    return None


_WRONG_CODE = {
    "incorrect": "That code is incorrect. Enter the code your app shows now.",
    "replayed": "That code was already used. Wait for your app to show a new one.",
}


def _verify(
    request: Request, pending: PendingSignIn, code: str, *, recovery: bool
) -> Response | None:
    ctx = get_ctx(request)
    with ctx.db.session() as session:
        result = second_factor.check(
            session, ctx, pending.subject, code, "recovery_code" if recovery else "totp"
        )
        account = session.get(StaffAccount, pending.subject)
        locked = _locked_message(account) if account is not None else ""
        if result.outcome == "accepted" and not recovery and account is not None:
            complete_sign_in(session, ctx, account, second_factor="totp")
    if result.outcome == "accepted":
        if not recovery:
            return _return_to_portal(request, pending.request, pending.subject, mfa=True)
        pending.second_factor = "recovery_code"
        pending.recovery_codes_left = result.recovery_codes_left
        pending.stage = "recovered"
        return None
    if result.outcome == "locked":
        return _stopped(ctx, "Account locked", locked, status=401, asked=pending.request)
    if result.outcome == "blocked":
        return _stopped(
            ctx,
            "Account locked",
            "Too many incorrect codes were entered for this account. Ask your administrator to "
            "unlock it.",
            status=401,
            asked=pending.request,
        )
    if result.outcome == "gone":
        return _expired(ctx)
    error = (
        "That recovery code is incorrect or was already used."
        if recovery
        else _WRONG_CODE[result.outcome]
    )
    return _step_page(pending, recovery=recovery, error=error, status=422)


def _begin_replacement(ctx: AppContext, pending: PendingSignIn) -> Response | None:
    with ctx.db.session() as session:
        current = second_factor.authenticator_of(session, pending.subject)
        if current is None:
            return _expired(ctx)
        pending.replaces = current.id
    pending.secret = new_secret()
    pending.set_up_failures = 0
    pending.stage = "set_up"
    pending.expires = ctx.clock.now() + timedelta(minutes=SET_UP_MINUTES)
    return None


def _finish(request: Request, pending: PendingSignIn) -> Response:
    """After recovery codes were saved, or a recovery code was used: sign in."""
    ctx = get_ctx(request)
    with ctx.db.session() as session:
        account = _active_account(session, pending.subject)
        if account is None or pending.second_factor is None:
            return _expired(ctx)
        complete_sign_in(session, ctx, account, second_factor=pending.second_factor)
    return _return_to_portal(request, pending.request, pending.subject, mfa=True)


def _active_account(session: Session, subject: str) -> StaffAccount | None:
    account = session.get(StaffAccount, subject)
    return account if account is not None and account.status == "active" else None


@router.post("/token")
def token(
    request: Request,
    grant_type: Annotated[str, Form()],
    code: Annotated[str, Form()],
    redirect_uri: Annotated[str, Form()],
    client_id: Annotated[str, Form()],
    code_verifier: Annotated[str, Form()],
) -> JSONResponse:
    ctx = get_ctx(request)
    if grant_type != "authorization_code":
        raise ApiError("invalid_request", "Only the authorization_code grant is supported.")
    pending = _state(request).redeem(code)
    if pending is None:
        raise ApiError("invalid_request", "The code is unknown, used or expired.")
    if pending.client_id != client_id or pending.redirect_uri != redirect_uri:
        raise ApiError("invalid_request", "client_id or redirect_uri does not match the code.")
    if ctx.settings.requires_mfa and not pending.mfa:
        raise ApiError("invalid_request", "The sign-in has no second factor.")
    challenge = b64url_encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
    if not secrets.compare_digest(challenge, pending.code_challenge):
        raise ApiError("invalid_request", "PKCE verification failed.")
    with ctx.db.session() as session:
        account = _active_account(session, pending.subject)
        if account is None:
            raise ApiError("invalid_request", "The account is no longer active.")
        who = AccountIdentity(
            subject=account.subject,
            name=account.name,
            given_name=account.given_name,
            family_name=account.family_name,
            email=account.email,
        )
        id_token = mint_id_token(
            ctx, who, groups=list(account.groups), mfa=pending.mfa, nonce=pending.nonce
        )
    return JSONResponse(
        {
            "access_token": id_token,
            "id_token": id_token,
            "token_type": "Bearer",
            "expires_in": ID_TOKEN_SECONDS,
            "scope": "openid profile email groups",
        },
        headers={"Cache-Control": "no-store"},
    )
