"""AequorOS' identity service (Keycloak), reached through its admin API to invite people.

The bank app keeps authority in its own database; the identity service holds only the
sign-in: password, authenticator and verified email. Inviting someone therefore takes
two writes. The account and its membership are written here; the identity service
gets a user and sends the person a link to verify their email, choose a password and
set up an authenticator. Their first sign-in through the organization's SSO connection
then links the two by email, exactly as for anyone else.

The service account used here holds the realm's user-management roles and nothing
else. Every call is confined to the configured realm, and the base URL passes the
egress guard before any credential is sent to it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, cast
from urllib.parse import quote

import httpx
from loguru import logger

from app.core.config import IdentitySettings, is_undeployed_environment
from app.core.outbound import DEFAULT_ALLOWED_SCHEMES, OutboundTargetBlocked, check_url

TIMEOUT_SECONDS: Final = 15.0
#: What the invitation link asks the person to do, in order.
SETUP_ACTIONS: Final = ("VERIFY_EMAIL", "UPDATE_PASSWORD", "CONFIGURE_TOTP")


class IdentityServiceError(RuntimeError):
    """The identity service could not do what was asked. ``message`` is safe to show."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message: str = message


@dataclass(frozen=True)
class IdentityUser:
    id: str
    email: str
    has_password: bool


def _base_url(settings: IdentitySettings) -> str:
    schemes = (
        frozenset({"https", "http"}) if is_undeployed_environment() else DEFAULT_ALLOWED_SCHEMES
    )
    try:
        _ = check_url(settings.base_url, field="identity service address", allowed_schemes=schemes)
    except OutboundTargetBlocked as exc:
        logger.warning("identity service blocked by the egress guard ({})", exc.reason)
        raise IdentityServiceError("The identity service address is not allowed.") from exc
    return settings.base_url


class IdentityService:
    """A short-lived admin session against one realm."""

    def __init__(self, settings: IdentitySettings, client: httpx.Client | None = None) -> None:
        if not settings.configured or settings.admin_client_secret is None:
            raise IdentityServiceError("Inviting people is not set up on this deployment.")
        self._settings: IdentitySettings = settings
        self._base: str = _base_url(settings)
        self._http: httpx.Client = client or httpx.Client(
            timeout=TIMEOUT_SECONDS, follow_redirects=False
        )
        self._token: str = self._fetch_token(settings.admin_client_secret)

    @property
    def _admin(self) -> str:
        return f"{self._base}/admin/realms/{quote(self._settings.realm, safe='')}"

    def _fetch_token(self, secret: str) -> str:
        realm = quote(self._settings.realm, safe="")
        url = f"{self._base}/realms/{realm}/protocol/openid-connect/token"
        try:
            response = self._http.post(
                url,
                data={
                    "grant_type": "client_credentials",
                    "client_id": self._settings.admin_client_id,
                    "client_secret": secret,
                },
            )
        except httpx.HTTPError as exc:
            raise IdentityServiceError("The identity service could not be reached.") from exc
        if response.status_code != int(httpx.codes.OK):
            logger.warning("identity service refused the admin sign-in: {}", response.status_code)
            raise IdentityServiceError("The identity service refused AequorOS' sign-in.")
        token = cast(dict[str, object], response.json()).get("access_token")
        if not isinstance(token, str) or not token:
            raise IdentityServiceError("The identity service returned no admin session.")
        return token

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: object | None = None,
    ) -> httpx.Response:
        try:
            response = self._http.request(
                method,
                f"{self._admin}{path}",
                params=params,
                json=json,
                headers={"Authorization": f"Bearer {self._token}"},
            )
        except httpx.HTTPError as exc:
            raise IdentityServiceError("The identity service could not be reached.") from exc
        if response.status_code >= int(httpx.codes.BAD_REQUEST):
            logger.warning(
                "identity service {} {} answered {}",
                method,
                path.split("/")[1],
                response.status_code,
            )
            raise IdentityServiceError("The identity service refused the request.")
        return response

    def find_user(self, email: str) -> IdentityUser | None:
        found = cast(
            list[dict[str, object]],
            self._call("GET", "/users", params={"email": email, "exact": "true"}).json(),
        )
        match = next((u for u in found if str(u.get("email", "")).lower() == email.lower()), None)
        if match is None:
            return None
        user_id = str(match["id"])
        credentials = cast(
            list[dict[str, object]],
            self._call("GET", f"/users/{quote(user_id, safe='')}/credentials").json(),
        )
        return IdentityUser(
            id=user_id,
            email=email,
            has_password=any(c.get("type") == "password" for c in credentials),
        )

    def create_user(self, email: str, *, first_name: str, last_name: str) -> IdentityUser:
        """A new, enabled user with an unverified email and no password yet."""
        _ = self._call(
            "POST",
            "/users",
            json={
                "username": email,
                "email": email,
                "emailVerified": False,
                "enabled": True,
                "firstName": first_name,
                "lastName": last_name,
            },
        )
        created = self.find_user(email)
        if created is None:
            raise IdentityServiceError("The identity service did not keep the new user.")
        return created

    def send_setup_email(self, user: IdentityUser, *, client_id: str, redirect_uri: str) -> None:
        """Email the person a link to verify their email, set a password and an authenticator."""
        _ = self._call(
            "PUT",
            f"/users/{quote(user.id, safe='')}/execute-actions-email",
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "lifespan": str(self._settings.invitation_lifespan_seconds),
            },
            json=list(SETUP_ACTIONS),
        )

    def close(self) -> None:
        self._http.close()
