#!/usr/bin/env python3
"""Apply the AequorOS identity realm to a Keycloak server, idempotently.

The realm signs in three AequorOS surfaces, each as its own OIDC client:

  aequoros-console         staff console and operator API   confidential, PKCE
  aequoros-bank-<org>      bank app, one per organization   confidential, PKCE
  srg-portal               Reporting Gateway portal         public, PKCE
  aequoros-identity-admin  the bank API's invitations       service account only

Each organization that signs in here gets its own bank client (``--organization
OR-XXXXXXXX``, repeatable). AequorOS decides a sign-in's tenant from the token's
audience, so one client per organization is what keeps two organizations apart.
The older shared ``aequoros-bank`` client is still kept for an existing single
organization deployment.

The identity-admin service account lets the bank API create an invited person and
email them a link to verify their address, choose a password and set up an
authenticator. Keycloak sends that email, so ``--smtp-from-env`` configures the
realm's mail server from ``SMTP_HOST``, ``SMTP_PORT``, ``SMTP_STARTTLS``,
``SMTP_USERNAME``, ``SMTP_PASSWORD`` and ``SMTP_FROM`` (the bank API's own names).

``--theme`` switches the realm's sign-in screens and emails to the AequorOS theme
(``deploy/keycloak/theme/aequoros``). Install the theme on the server first: until
it is there, Keycloak keeps showing its own screens.

Everyone signs in with a password AND an authenticator code: the realm's browser
flow requires OTP unconditionally, so a user with no authenticator is made to set
one up before the first sign-in completes. Tokens carry ``amr`` (``pwd`` and ``otp``)
so each application can refuse a sign-in that skipped the second factor.

The portal's ID token carries ``groups`` (``srg-supervisors`` and so on, no leading
slash); the gateway maps those to roles. Console and bank decide authority from their
own databases, never from the token.

Usage (stdlib only; the admin password is read from the environment or prompted):

    KEYCLOAK_ADMIN_USER=admin python3 deploy/keycloak/aequoros_realm.py \\
        --server https://sso.cedynhq.com --hosts production [--hosts local] \\
        [--organization OR-XXXXXXXX ...] [--smtp-from-env] [--theme] \\
        [--secrets-out ~/.aequoros/keycloak-client-secrets.env]

    python3 deploy/keycloak/aequoros_realm.py --plan --hosts production   # print, change nothing

Re-running changes only what differs. Existing client secrets are never rotated;
``--secrets-out`` writes the current confidential-client secrets to a file (mode
600) for the application environments.
"""

from __future__ import annotations

import argparse
import email.utils
import getpass
import json
import os
import re
import stat
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

REALM: Final = "aequoros"
IDENTITY_ADMIN_CLIENT: Final = "aequoros-identity-admin"
#: What the bank API's invitations need: find a person, create them, send the email.
IDENTITY_ADMIN_ROLES: Final = ("query-users", "view-users", "manage-users")
ADMIN_API_SCOPE: Final = "kc-admin-api"
ORGANIZATION_ID: Final = re.compile(r"^OR-[0-9A-Z]{8}$")
BROWSER_FLOW: Final = "aequoros browser"
OTP_SUBFLOW: Final = "aequoros browser second factor"

#: Gateway groups and the roles the gateway maps them to (gateway/api/app/core/settings.py).
GATEWAY_GROUPS: Final = (
    "srg-supervisors",
    "srg-senior-supervisors",
    "srg-returns-policy",
    "srg-access-approvers",
    "srg-internal-audit",
)

#: Public origins per host profile. ``local`` matches each app's local dev port.
HOSTS: Final[dict[str, dict[str, tuple[str, ...]]]] = {
    "production": {
        "console": ("https://console.aequoros.com",),
        "bank": ("https://bank.aequoros.com",),
        "portal": ("https://portal.aequoros.com",),
    },
    "local": {
        "console": ("http://127.0.0.1:3002", "http://localhost:3002"),
        "bank": ("http://localhost:3001", "http://127.0.0.1:3001"),
        "portal": ("http://localhost:3100", "http://127.0.0.1:3100"),
    },
}

#: The ID token is the session for console and portal (neither uses refresh tokens),
#: so it lives as long as a Google Workspace ID token did. Keycloak's SSO session
#: (below) bounds how long a user stays signed in without re-entering credentials.
ID_TOKEN_SECONDS: Final = 3600


@dataclass(frozen=True)
class ClientSpec:
    client_id: str
    name: str
    public: bool
    callbacks: tuple[str, ...]  # paths appended to each origin
    after_logout: str  # path appended to each origin
    groups_claim: bool = False
    token_seconds: int | None = None
    origins: tuple[str, ...] = field(default=())
    #: A machine client: client credentials only, no browser sign-in.
    service_account: bool = False

    def representation(self) -> dict[str, Any]:
        attributes: dict[str, str] = {
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": "##".join(o + self.after_logout for o in self.origins),
            "backchannel.logout.session.required": "true",
            "frontchannel.logout": "false",
        }
        if self.service_account:
            # No browser sign-in, so nothing to return to; Keycloak drops an empty value.
            del attributes["post.logout.redirect.uris"]
        if self.token_seconds is not None:
            attributes["access.token.lifespan"] = str(self.token_seconds)
        # Name, root and base URL are set when the client is created and then left
        # to the realm's administrator: nothing here depends on them.
        return {
            "clientId": self.client_id,
            "protocol": "openid-connect",
            "enabled": True,
            "publicClient": self.public,
            "clientAuthenticatorType": "client-secret",
            "standardFlowEnabled": not self.service_account,
            "implicitFlowEnabled": False,
            "directAccessGrantsEnabled": False,
            "serviceAccountsEnabled": self.service_account,
            "frontchannelLogout": False,
            "consentRequired": False,
            # A browser client's token carries no roles. The service account's must
            # carry the three user-management roles it holds (and nothing else).
            "fullScopeAllowed": self.service_account,
            "redirectUris": [o + path for o in self.origins for path in self.callbacks],
            # Every flow is server-side; no browser script calls Keycloak cross-origin.
            "webOrigins": [],
            "attributes": attributes,
        }

    def creation(self) -> dict[str, Any]:
        return {**self.representation(), "name": self.name, "baseUrl": "/"}

    def mappers(self) -> list[dict[str, Any]]:
        if self.service_account:
            return []
        mappers: list[dict[str, Any]] = [
            {
                "name": "amr",
                "protocol": "openid-connect",
                "protocolMapper": "oidc-amr-mapper",
                "config": {"id.token.claim": "true", "access.token.claim": "true"},
            }
        ]
        if self.groups_claim:
            mappers.append(
                {
                    "name": "groups",
                    "protocol": "openid-connect",
                    "protocolMapper": "oidc-group-membership-mapper",
                    "config": {
                        "claim.name": "groups",
                        # Full paths: a nested /other/srg-supervisors must not read as the
                        # top-level srg-supervisors group (the gateway shortens only
                        # top-level paths).
                        "full.path": "true",
                        "id.token.claim": "true",
                        "access.token.claim": "true",
                        "userinfo.token.claim": "true",
                    },
                }
            )
        return mappers


def bank_client_id(organization_id: str) -> str:
    """The bank client of one organization: what its ``sso_connections.client_id`` holds."""
    return f"aequoros-bank-{organization_id.lower()}"


def _bank_client(client_id: str, name: str, origins: tuple[str, ...]) -> ClientSpec:
    return ClientSpec(
        client_id,
        name,
        public=False,
        # Sign-in, the re-authentication e-signature step-up asks for, and the sign-in
        # page an invitation email returns to (``/login?organization=...``).
        callbacks=("/api/auth/callback/sso", "/api/attestation/step-up/callback", "/login*"),
        after_logout="/login",
        origins=origins,
    )


def clients(profiles: list[str], organizations: tuple[str, ...] = ()) -> list[ClientSpec]:
    def origins(app: str) -> tuple[str, ...]:
        return tuple(o for profile in profiles for o in HOSTS[profile][app])

    bank_clients = [
        _bank_client(bank_client_id(org), f"AequorOS ({org})", origins("bank"))
        for org in organizations
    ]
    return [
        *bank_clients,
        ClientSpec(
            IDENTITY_ADMIN_CLIENT,
            "AequorOS invitations",
            public=False,
            callbacks=(),
            after_logout="",
            service_account=True,
        ),
        ClientSpec(
            "aequoros-console",
            "AequorOS Console",
            public=False,
            callbacks=("/api/auth/callback",),
            after_logout="/login",
            token_seconds=ID_TOKEN_SECONDS,
            origins=origins("console"),
        ),
        _bank_client("aequoros-bank", "AequorOS", origins("bank")),
        ClientSpec(
            "srg-portal",
            "AequorOS Portal",
            public=True,
            callbacks=("/auth/callback",),
            # Keycloak matches the whole address, query included. Without
            # ``signed_out=1`` the sign-in page would start a new sign-in at once.
            after_logout="/sign-in?signed_out=1",
            groups_claim=True,
            token_seconds=ID_TOKEN_SECONDS,
            origins=origins("portal"),
        ),
    ]


#: Realm-level settings. Brute-force protection and the password policy apply to every
#: client; registration is off (accounts are created by an administrator).
REALM_SETTINGS: Final[dict[str, Any]] = {
    "realm": REALM,
    "displayName": "AequorOS",
    "enabled": True,
    "sslRequired": "external",
    "registrationAllowed": False,
    "resetPasswordAllowed": True,
    "rememberMe": False,
    "loginWithEmailAllowed": True,
    "duplicateEmailsAllowed": False,
    "editUsernameAllowed": False,
    "verifyEmail": False,
    "bruteForceProtected": True,
    "permanentLockout": False,
    "failureFactor": 5,
    "waitIncrementSeconds": 60,
    "maxFailureWaitSeconds": 900,
    "maxDeltaTimeSeconds": 43200,
    "quickLoginCheckMilliSeconds": 1000,
    "minimumQuickLoginWaitSeconds": 60,
    "passwordPolicy": (
        "length(12) and notUsername(undefined) and notEmail(undefined) and passwordHistory(5)"
    ),
    "otpPolicyType": "totp",
    "otpPolicyAlgorithm": "HmacSHA1",
    "otpPolicyDigits": 6,
    "otpPolicyPeriod": 30,
    "otpPolicyLookAheadWindow": 1,
    "ssoSessionIdleTimeout": 1800,
    "ssoSessionMaxLifespan": 36000,
    "accessTokenLifespan": 300,
    "revokeRefreshToken": True,
    "refreshTokenMaxReuse": 0,
    "internationalizationEnabled": False,
}


class Keycloak:
    """Admin REST client confined to the ``aequoros`` realm.

    The admin login may be server-wide (it can change every realm on the server);
    ``call`` refuses any path outside ``/admin/realms/aequoros``. The one exception is
    creating that realm when it does not exist. With ``dry_run`` every write is
    printed and skipped, so the run reads the live realm and changes nothing.
    """

    def __init__(self, server: str, token: str, *, dry_run: bool = False) -> None:
        self.base = server.rstrip("/") + "/admin/realms"
        self.token = token
        self.dry_run = dry_run

    @staticmethod
    def _in_scope(method: str, path: str) -> bool:
        if method == "POST" and path == "":
            return True  # create the aequoros realm (body checked below)
        return path == f"/{REALM}" or path.startswith((f"/{REALM}/", f"/{REALM}?"))

    @classmethod
    def login(cls, server: str, user: str, password: str, *, dry_run: bool = False) -> Keycloak:
        """Sign in as a person (the master realm's admin-cli, password grant)."""
        return cls._token(
            server,
            {"grant_type": "password", "client_id": "admin-cli", "username": user, "password": password},
            dry_run=dry_run,
        )

    @classmethod
    def login_client(
        cls, server: str, client_id: str, secret: str, *, dry_run: bool = False
    ) -> Keycloak:
        """Sign in as the automation client (a master-realm service account)."""
        return cls._token(
            server,
            {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret},
            dry_run=dry_run,
        )

    @classmethod
    def from_environment(cls, server: str, *, dry_run: bool = False) -> Keycloak:
        """Sign in the way the environment says.

        ``KEYCLOAK_ADMIN_CLIENT_ID`` and ``KEYCLOAK_ADMIN_CLIENT_SECRET`` select the
        automation client (the usual way: a person's admin account has an authenticator,
        which a script cannot answer). Otherwise ``KEYCLOAK_ADMIN_USER`` and
        ``KEYCLOAK_ADMIN_PASSWORD``, prompting for whichever is missing.
        """
        client_id = os.environ.get("KEYCLOAK_ADMIN_CLIENT_ID")
        secret = os.environ.get("KEYCLOAK_ADMIN_CLIENT_SECRET")
        if client_id and secret:
            return cls.login_client(server, client_id, secret, dry_run=dry_run)
        user = os.environ.get("KEYCLOAK_ADMIN_USER") or input("Keycloak admin user: ")
        password = os.environ.get("KEYCLOAK_ADMIN_PASSWORD") or getpass.getpass(
            "Keycloak admin password: "
        )
        return cls.login(server, user, password, dry_run=dry_run)

    @classmethod
    def _token(cls, server: str, fields: dict[str, str], *, dry_run: bool) -> Keycloak:
        form = urllib.parse.urlencode(fields).encode()
        url = server.rstrip("/") + "/realms/master/protocol/openid-connect/token"
        with urllib.request.urlopen(urllib.request.Request(url, form), timeout=30) as response:
            return cls(server, json.load(response)["access_token"], dry_run=dry_run)

    def call(self, method: str, path: str, body: object | None = None) -> Any:
        if not self._in_scope(method, path) or (
            path == "" and (not isinstance(body, dict) or body.get("realm") != REALM)
        ):
            raise SystemExit(f"refused: {method} {path or '/'} is outside realm {REALM!r}")
        if self.dry_run and method != "GET":
            print(f"    (dry run: would {method} {path or '/'})")
            return None
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            self.base + path,
            data,
            method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise SystemExit(f"Keycloak {method} {path} failed: HTTP {exc.code} {detail}") from exc
        return json.loads(raw) if raw else None

    def exists(self, path: str) -> bool:
        try:
            self.call("GET", path)
        except SystemExit:
            return False
        return True


def _say(changed: list[str], line: str) -> None:
    changed.append(line)
    print(f"  {line}")


def _show(value: object) -> str:
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= 140 else text[:137] + "..."


def _diff(current: object, wanted: object) -> str:
    """One line a reviewer can check: what is there now and what replaces it."""
    if isinstance(current, list) and isinstance(wanted, list):
        added = sorted(set(map(str, wanted)) - set(map(str, current)))
        removed = sorted(set(map(str, current)) - set(map(str, wanted)))
        return f"add {_show(added)}, remove {_show(removed)}"
    return f"{_show(current)} -> {_show(wanted)}"


def apply_realm(kc: Keycloak, changed: list[str]) -> bool:
    """Bring the realm settings in line; False when the realm does not exist yet (dry run)."""
    if not kc.exists(f"/{REALM}"):
        kc.call("POST", "", {"realm": REALM, "enabled": True})
        _say(changed, f"created realm {REALM}")
        if kc.dry_run:
            return False
    current = kc.call("GET", f"/{REALM}")
    drift = {k: v for k, v in REALM_SETTINGS.items() if current.get(k) != v}
    if drift:
        kc.call("PUT", f"/{REALM}", {**current, **REALM_SETTINGS})
        _say(changed, "realm settings: " + ", ".join(sorted(drift)))
        for key in sorted(drift):
            print(f"      {key}: {_diff(current.get(key), drift[key])}")
    return True


#: The AequorOS theme (deploy/keycloak/theme/aequoros): sign-in screens and emails.
THEME_SETTINGS: Final[dict[str, str]] = {"loginTheme": "aequoros", "emailTheme": "aequoros"}


def apply_theme(kc: Keycloak, changed: list[str]) -> None:
    """Point the realm's sign-in screens and emails at the AequorOS theme."""
    current = kc.call("GET", f"/{REALM}")
    drift = {k: v for k, v in THEME_SETTINGS.items() if current.get(k) != v}
    if not drift:
        return
    kc.call("PUT", f"/{REALM}", {**current, **drift})
    _say(changed, "theme: " + ", ".join(sorted(drift)))
    for key in sorted(drift):
        print(f"      {key}: {_diff(current.get(key), drift[key])}")


def apply_groups(kc: Keycloak, changed: list[str]) -> None:
    present = {
        g["name"] for g in kc.call("GET", f"/{REALM}/groups?briefRepresentation=true&max=500")
    }
    for name in GATEWAY_GROUPS:
        if name not in present:
            kc.call("POST", f"/{REALM}/groups", {"name": name})
            _say(changed, f"created group {name}")


def _executions(kc: Keycloak, flow: str) -> list[dict[str, Any]]:
    return kc.call("GET", f"/{REALM}/authentication/flows/{urllib.parse.quote(flow)}/executions")


def _ensure_execution_config(
    kc: Keycloak, execution: dict[str, Any], reference: str, changed: list[str]
) -> None:
    config = {"default.reference.value": reference, "default.reference.maxAge": "36000"}
    provider = execution.get("providerId")
    if "authenticationConfig" not in execution:
        kc.call(
            "POST",
            f"/{REALM}/authentication/executions/{execution['id']}/config",
            {"alias": f"aequoros-amr-{reference}", "config": config},
        )
        _say(changed, f"{provider}: amr reference {reference}")
        return
    path = f"/{REALM}/authentication/config/{execution['authenticationConfig']}"
    current = kc.call("GET", path)
    if current.get("config") != config:
        kc.call("PUT", path, {**current, "config": config})
        _say(changed, f"{provider}: amr reference {reference}")


def apply_browser_flow(kc: Keycloak, changed: list[str]) -> None:
    """Password, then an authenticator code, for every user, every time.

    ``aequoros browser``: an existing Keycloak session cookie, OR the sub-flow
    ``aequoros browser second factor`` (password REQUIRED, then OTP REQUIRED). Keycloak's
    own ``browser`` flow makes OTP conditional on the user already having one; here an
    OTP step marked REQUIRED makes a user without an authenticator set one up before the
    sign-in completes. Each step records an ``amr`` reference (``pwd``, ``otp``).
    """
    flows = {f["alias"] for f in kc.call("GET", f"/{REALM}/authentication/flows")}
    top = f"/{REALM}/authentication/flows/{urllib.parse.quote(BROWSER_FLOW)}"
    sub = f"/{REALM}/authentication/flows/{urllib.parse.quote(OTP_SUBFLOW)}"
    if BROWSER_FLOW not in flows:
        kc.call(
            "POST",
            f"/{REALM}/authentication/flows",
            {
                "alias": BROWSER_FLOW,
                "description": "AequorOS: password and authenticator code for everyone",
                "providerId": "basic-flow",
                "topLevel": True,
                "builtIn": False,
            },
        )
        _say(changed, f"created flow '{BROWSER_FLOW}'")
        if kc.dry_run:
            _say(changed, "  (dry run: its steps, password then OTP with amr pwd/otp, follow)")
            _bind_browser_flow(kc, changed)
            return
    top_steps = _executions(kc, BROWSER_FLOW)
    if not any(e.get("providerId") == "auth-cookie" for e in top_steps):
        kc.call("POST", f"{top}/executions/execution", {"provider": "auth-cookie"})
        _say(changed, "flow step auth-cookie")
    if not any(e.get("displayName") == OTP_SUBFLOW for e in top_steps):
        kc.call(
            "POST",
            f"{top}/executions/flow",
            {
                "alias": OTP_SUBFLOW,
                "type": "basic-flow",
                "provider": "registration-page-form",
                "description": "Password, then authenticator code",
            },
        )
        _say(changed, f"created sub-flow '{OTP_SUBFLOW}'")
    for execution in _executions(kc, BROWSER_FLOW):
        if execution.get("level") == 0 and execution.get("requirement") != "ALTERNATIVE":
            kc.call("PUT", f"{top}/executions", {**execution, "requirement": "ALTERNATIVE"})
            _say(changed, f"{execution.get('displayName')}: ALTERNATIVE")
    present = {e.get("providerId") for e in _executions(kc, OTP_SUBFLOW)}
    for provider in ("auth-username-password-form", "auth-otp-form"):
        if provider not in present:
            kc.call("POST", f"{sub}/executions/execution", {"provider": provider})
            _say(changed, f"sub-flow step {provider}")
    references = {"auth-username-password-form": "pwd", "auth-otp-form": "otp"}
    for execution in _executions(kc, OTP_SUBFLOW):
        provider = execution.get("providerId")
        if provider not in references:
            continue
        if execution.get("requirement") != "REQUIRED":
            kc.call("PUT", f"{sub}/executions", {**execution, "requirement": "REQUIRED"})
            _say(changed, f"{provider}: REQUIRED")
        _ensure_execution_config(kc, execution, references[str(provider)], changed)
    _bind_browser_flow(kc, changed)


def _bind_browser_flow(kc: Keycloak, changed: list[str]) -> None:
    realm = kc.call("GET", f"/{REALM}")
    if realm.get("browserFlow") != BROWSER_FLOW:
        kc.call("PUT", f"/{REALM}", {**realm, "browserFlow": BROWSER_FLOW})
        _say(changed, f"browser flow '{realm.get('browserFlow')}' -> '{BROWSER_FLOW}'")
    # A user created without an authenticator is asked to set one up on first sign-in.
    action = kc.call("GET", f"/{REALM}/authentication/required-actions/CONFIGURE_TOTP")
    if not action.get("enabled") or not action.get("defaultAction"):
        kc.call(
            "PUT",
            f"/{REALM}/authentication/required-actions/CONFIGURE_TOTP",
            {**action, "enabled": True, "defaultAction": True},
        )
        _say(changed, "CONFIGURE_TOTP: enabled, default for new users")


def _same(current: object, wanted: object) -> bool:
    """Equal, treating lists as sets (Keycloak does not keep their order)."""
    if isinstance(current, list) and isinstance(wanted, list):
        return set(map(str, current)) == set(map(str, wanted))
    return current == wanted


def _subset(wanted: dict[str, str], current: dict[str, str]) -> bool:
    """Every key this script sets has its value; Keycloak's own defaults are left alone."""
    return all(current.get(key) == value for key, value in wanted.items())


def _print_client_drift(client: dict[str, Any], wanted: dict[str, Any], drift: list[str]) -> None:
    current_attributes: dict[str, Any] = client.get("attributes", {})
    for key in drift:
        if key not in wanted["attributes"]:
            print(f"      {key}: {_diff(client.get(key), wanted[key])}")
            continue
        before, after = current_attributes.get(key), wanted["attributes"][key]
        if key == "post.logout.redirect.uris":  # a "##"-joined list
            print(f"      {key}: {_diff(str(before or '').split('##'), after.split('##'))}")
        else:
            print(f"      {key}: {_diff(before, after)}")


def apply_clients(kc: Keycloak, specs: list[ClientSpec], changed: list[str]) -> dict[str, str]:
    secrets: dict[str, str] = {}
    for spec in specs:
        found = kc.call("GET", f"/{REALM}/clients?clientId={urllib.parse.quote(spec.client_id)}")
        wanted = spec.representation()
        if not found:
            kc.call("POST", f"/{REALM}/clients", spec.creation())
            _say(changed, f"created client {spec.client_id}")
            if kc.dry_run:
                continue
            found = kc.call(
                "GET", f"/{REALM}/clients?clientId={urllib.parse.quote(spec.client_id)}"
            )
        client = found[0]
        uuid = client["id"]
        drift = sorted(
            key
            for key, value in wanted.items()
            if key != "attributes" and not _same(client.get(key), value)
        )
        attributes = {**client.get("attributes", {}), **wanted["attributes"]}
        drift += sorted(
            key
            for key, value in wanted["attributes"].items()
            if client.get("attributes", {}).get(key) != value
        )
        if drift:
            # Never send a secret: Keycloak keeps the existing one.
            body = {**client, **wanted, "attributes": attributes}
            body.pop("secret", None)
            kc.call("PUT", f"/{REALM}/clients/{uuid}", body)
            _say(changed, f"{spec.client_id}: " + ", ".join(drift))
            _print_client_drift(client, wanted, drift)
        present = {
            m["name"]: m for m in kc.call("GET", f"/{REALM}/clients/{uuid}/protocol-mappers/models")
        }
        for mapper in spec.mappers():
            existing = present.get(mapper["name"])
            if existing is None:
                kc.call("POST", f"/{REALM}/clients/{uuid}/protocol-mappers/models", mapper)
                _say(changed, f"{spec.client_id}: claim {mapper['name']}")
            elif not _subset(mapper["config"], existing.get("config", {})) or (
                existing.get("protocolMapper") != mapper["protocolMapper"]
            ):
                kc.call(
                    "PUT",
                    f"/{REALM}/clients/{uuid}/protocol-mappers/models/{existing['id']}",
                    {**existing, **mapper},
                )
                _say(changed, f"{spec.client_id}: claim {mapper['name']} updated")
                print(f"      config: {_diff(existing.get('config'), mapper['config'])}")
        if not spec.public and not kc.dry_run:
            secrets[spec.client_id] = kc.call("GET", f"/{REALM}/clients/{uuid}/client-secret")[
                "value"
            ]
    return secrets


def smtp_from_env() -> dict[str, str]:
    """The realm's mail server, from the bank API's own SMTP settings."""
    host = os.environ.get("SMTP_HOST", "").strip()
    sender = os.environ.get("SMTP_FROM", "").strip()
    if not host or not sender:
        raise SystemExit("--smtp-from-env needs SMTP_HOST and SMTP_FROM in the environment")
    display, address = email.utils.parseaddr(sender)
    port = os.environ.get("SMTP_PORT", "").strip() or "587"
    starttls = os.environ.get("SMTP_STARTTLS", "true").strip().lower() not in {"0", "false", "no"}
    username = os.environ.get("SMTP_USERNAME", "").strip()
    server = {
        "host": host,
        "port": port,
        "from": address,
        "fromDisplayName": display or "AequorOS",
        "starttls": "true" if starttls else "false",
        "ssl": "true" if port == "465" else "false",
        "auth": "true" if username else "false",
    }
    if username:
        server["user"] = username
        server["password"] = os.environ.get("SMTP_PASSWORD", "")
    return server


def apply_smtp(kc: Keycloak, smtp: dict[str, str], changed: list[str]) -> None:
    """Set the realm's mail server. Keycloak never returns the password, so it is
    sent only when another setting differs or ``SMTP_PASSWORD`` is new to the realm."""
    current = kc.call("GET", f"/{REALM}") or {}
    present: dict[str, str] = current.get("smtpServer") or {}
    drift = sorted(k for k, v in smtp.items() if k != "password" and present.get(k) != v)
    if not drift and ("password" not in smtp or present.get("password")):
        return
    kc.call("PUT", f"/{REALM}", {**current, "smtpServer": smtp})
    _say(changed, "mail server: " + (", ".join(drift) or "password"))
    for key in drift:
        print(f"      {key}: {_diff(present.get(key), smtp[key])}")


def apply_identity_admin_roles(kc: Keycloak, changed: list[str]) -> None:
    """Give the invitation service account exactly the user-management roles it uses."""
    found = kc.call("GET", f"/{REALM}/clients?clientId={IDENTITY_ADMIN_CLIENT}")
    management = kc.call("GET", f"/{REALM}/clients?clientId=realm-management")
    if not found or not management:
        return  # dry run before the client exists
    client_uuid = found[0]["id"]
    # Keycloak 26.6+ only admits admin-API tokens that carry its audience, which
    # the realm's ``kc-admin-api`` scope adds. Older servers have no such scope.
    admin_scope = next(
        (
            scope
            for scope in kc.call("GET", f"/{REALM}/client-scopes")
            if scope["name"] == ADMIN_API_SCOPE
        ),
        None,
    )
    defaults = kc.call("GET", f"/{REALM}/clients/{client_uuid}/default-client-scopes")
    if admin_scope is not None and ADMIN_API_SCOPE not in {s["name"] for s in defaults}:
        kc.call("PUT", f"/{REALM}/clients/{client_uuid}/default-client-scopes/{admin_scope['id']}")
        _say(changed, f"{IDENTITY_ADMIN_CLIENT}: scope {ADMIN_API_SCOPE}")
    account = kc.call("GET", f"/{REALM}/clients/{client_uuid}/service-account-user")
    management_id = management[0]["id"]
    path = f"/{REALM}/users/{account['id']}/role-mappings/clients/{management_id}"
    held = {role["name"] for role in kc.call("GET", path)}
    missing = [name for name in IDENTITY_ADMIN_ROLES if name not in held]
    if missing:
        roles = [
            kc.call("GET", f"/{REALM}/clients/{management_id}/roles/{name}") for name in missing
        ]
        kc.call("POST", path, roles)
        _say(changed, f"{IDENTITY_ADMIN_CLIENT}: roles {', '.join(missing)}")


def write_secrets(path: Path, secrets: dict[str, str], server: str) -> None:
    issuer = f"{server.rstrip('/')}/realms/{REALM}"
    lines = [
        f"# AequorOS Keycloak clients ({issuer}). Keep private.",
        f"KEYCLOAK_ISSUER={issuer}",
        f"OPERATOR_OIDC_CLIENT_SECRET={secrets.get('aequoros-console', '')}",
        f"BANK_SSO_CLIENT_SECRET={secrets.get('aequoros-bank', '')}",
        f"IDENTITY_ADMIN_CLIENT_SECRET={secrets.get(IDENTITY_ADMIN_CLIENT, '')}",
    ]
    for client_id, secret in sorted(secrets.items()):
        if client_id.startswith("aequoros-bank-"):
            organization = client_id.removeprefix("aequoros-bank-").upper()
            lines.append(f"# {organization}: client {client_id}")
            lines.append(f"BANK_SSO_CLIENT_SECRET_{organization.replace('-', '_')}={secret}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    # The open mode applies only when the file is created: tighten an existing file
    # before any secret is written to it.
    os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w") as handle:
        handle.write("\n".join(lines) + "\n")
    print(f"wrote client secrets to {path} (mode 600)")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--server", default="http://localhost:8180")
    parser.add_argument("--hosts", action="append", choices=sorted(HOSTS), required=True)
    parser.add_argument("--plan", action="store_true", help="print the desired clients and exit")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="sign in, read the live realm and print every change it would make; write nothing",
    )
    parser.add_argument(
        "--organization",
        action="append",
        default=[],
        metavar="OR-XXXXXXXX",
        help="give this organization its own bank client (repeatable)",
    )
    parser.add_argument(
        "--smtp-from-env",
        action="store_true",
        help="set the realm's mail server from SMTP_* (invitation emails need it)",
    )
    parser.add_argument(
        "--theme",
        action="store_true",
        help="use the AequorOS sign-in screens and emails (install the theme first)",
    )
    parser.add_argument("--secrets-out", type=Path)
    args = parser.parse_args(argv)
    organizations = tuple(dict.fromkeys(org.strip().upper() for org in args.organization))
    for org in organizations:
        if not ORGANIZATION_ID.match(org):
            parser.error(f"--organization {org!r} is not an AequorOS organization id")
    specs = clients(args.hosts, organizations)
    smtp = smtp_from_env() if args.smtp_from_env else None
    if args.plan:
        print(
            json.dumps(
                {
                    "realm": {**REALM_SETTINGS, **(THEME_SETTINGS if args.theme else {})},
                    "groups": GATEWAY_GROUPS,
                    "clients": [
                        {**s.representation(), "protocolMappers": s.mappers()} for s in specs
                    ],
                },
                indent=2,
            )
        )
        return 0
    kc = Keycloak.from_environment(args.server, dry_run=args.dry_run)
    changed: list[str] = []
    verb = "Dry run (nothing is written) of" if args.dry_run else "Applying"
    print(f"{verb} realm '{REALM}' on {args.server} for {', '.join(args.hosts)}:")
    if not apply_realm(kc, changed):
        print("  (dry run: the realm does not exist; everything below would be created)")
        return 0
    apply_groups(kc, changed)
    apply_browser_flow(kc, changed)
    if smtp is not None:
        apply_smtp(kc, smtp, changed)
    if args.theme:
        apply_theme(kc, changed)
    secrets = apply_clients(kc, specs, changed)
    apply_identity_admin_roles(kc, changed)
    print("  no changes" if not changed else f"{len(changed)} change(s).")
    if args.secrets_out and not args.dry_run:
        write_secrets(args.secrets_out.expanduser(), secrets, args.server)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
