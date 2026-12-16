# AequorOS identity on Keycloak

One Keycloak realm, `aequoros`, signs people in to the staff console, the bank app and the
Reporting Gateway portal. It runs on AequorOS' own server, `https://id.aequoros.com`
(`docker-compose.keycloak.yml`, a Coolify Docker Compose application built from this
directory). `aequoros_realm.py` creates the realm or brings it into line. It is
idempotent and uses only the Python standard library. It was tested end to end against
Keycloak 26.8.2.

## What the realm enforces

| Setting | Value |
| --- | --- |
| Sign-in | Password **and** authenticator code (TOTP, 6 digits, 30 s) on every new session. A user without an authenticator must set one up before the first sign-in completes. |
| `amr` claim | `["pwd", "otp"]` on every client's ID token, so each application can refuse a sign-in that skipped the code |
| Passwords | At least 12 characters, not the username or email, not one of the last 5 |
| Brute force | Temporary lockout after 5 failures |
| Keycloak session | 30 min idle, 10 h maximum |
| Registration | Off; an administrator creates accounts |

| Client | Type | Callback | After sign-out | ID token |
| --- | --- | --- | --- | --- |
| `aequoros-console` | confidential, PKCE S256 | `/api/auth/callback` | `/login` | 1 h (it is the console session) |
| `aequoros-bank-<org>` | confidential, PKCE S256, one per organization | `/api/auth/callback/sso`, `/api/attestation/step-up/callback` and `/login*` (the invitation return) | `/login` | realm default (exchanged once at sign-in) |
| `aequoros-bank` | as above; kept for an existing single-organization deployment | as above | `/login` | realm default |
| `aequoros-identity-admin` | service account only, no browser sign-in | none | none | holds `query-users`, `view-users`, `manage-users` and the `kc-admin-api` scope |
| `srg-portal` | public, PKCE S256 | `/auth/callback` | `/sign-in?signed_out=1` | 1 h (it is the portal session); carries `groups` |

Gateway roles come from these groups: `srg-supervisors`, `srg-senior-supervisors`,
`srg-returns-policy`, `srg-access-approvers` and `srg-internal-audit`. The console and the
bank app take authority from their own databases, never from the token.

## The AequorOS sign-in screens and emails

`theme/aequoros` replaces Keycloak's own screens and emails. The `Dockerfile` builds
Keycloak 26.8.2 with the theme inside, and the compose file builds that image, so a
theme change ships with a redeploy of the application.

- **One theme, three looks.** The page frame (`login/template.ftl`) draws the sign-in
  page of the application that sent the person: the dark editorial page for the bank
  app (`aequoros-bank*`, and any page with no application) and the staff console
  (`aequoros-console`), and the navy panel with a white card for the portal
  (`srg-portal`). Every other page template comes from Keycloak's `keycloak.v2`
  theme, so new Keycloak screens still render.
- **Wording** lives in `login/messages/messages_en.properties` and
  `email/messages/messages_en.properties`. Keys named `aq*` belong to the AequorOS
  templates; the rest reword Keycloak's own.
- **Emails** (`email/`) use the look of the platform's notification emails
  (`backend/app/notifications/templates/base.html`): invitation, password reset and
  email confirmation, each with a plain-text version.
- **Fonts** are Inter and Fraunces, the same files as the bank app, with their licences.

To work on it locally, link the theme into a Keycloak started with `start-dev`
(theme caching is off there, so a reload shows each edit) and switch the realm to it:

```bash
ln -s "$PWD/deploy/keycloak/theme/aequoros" <keycloak>/themes/aequoros
KEYCLOAK_ADMIN_USER=<admin> python3 deploy/keycloak/aequoros_realm.py \
  --server http://localhost:8180 --hosts local --theme
```

`--theme` sets the realm's login and email themes. Run it against a server only after
that server runs the image with the theme; before that, Keycloak keeps its own screens.

### Deploying on Coolify

The application is a Coolify **Docker Compose** application from this repository:
base directory `/deploy/keycloak`, compose file `/docker-compose.keycloak.yml`, the
keycloak service on `https://id.aequoros.com:8080`, no environment rows.

The database and secrets volumes are external
(`etge5vhozu1xy14ls46mmqj5_keycloak-db`, `etge5vhozu1xy14ls46mmqj5_keycloak-secrets`,
named after the Coolify service that first created them). Users, credentials and the
admin password therefore survive replacing the Coolify resource. Never tick "delete
volumes" when deleting an identity resource, and only one resource may run against
these volumes at a time: stop the old one before the new one starts.

## Apply it

The scripts sign in as the `aequoros-automation` client of the `master` realm: a
service account that holds the master realm's `aequoros-realm` roles (and the
`kc-admin-api` scope Keycloak 26.6+ needs), so it can manage the `aequoros` realm and
nothing else on the server. Put `KEYCLOAK_ADMIN_CLIENT_ID` and
`KEYCLOAK_ADMIN_CLIENT_SECRET` in the environment (they live in
`~/.aequoros/keycloak/aequoros-idp-admin.env`). Without them the scripts fall back to
`KEYCLOAK_ADMIN_USER` / `KEYCLOAK_ADMIN_PASSWORD`, which only works for an admin
account without an authenticator. People's admin accounts should have one, so use the
client.

Run the script with a realm administrator's login. It reads the login from
`KEYCLOAK_ADMIN_USER` and `KEYCLOAK_ADMIN_PASSWORD`, and prompts for the password if it is
not set. Never paste the password into a chat or a file in the repository.

```bash
# See what would be sent; changes nothing.
python3 deploy/keycloak/aequoros_realm.py --plan --hosts production

# Sign in, read the live realm and print every change it would make; writes nothing.
KEYCLOAK_ADMIN_USER=<admin> python3 deploy/keycloak/aequoros_realm.py \
  --server https://id.aequoros.com --hosts production --dry-run

# Apply. Add --hosts local to also allow the local dev origins (3001, 3002, 3100).
# --organization gives an organization its own bank client (repeat it per organization).
# --smtp-from-env sets the mail server invitations are sent through from SMTP_*.
KEYCLOAK_ADMIN_USER=<admin> python3 deploy/keycloak/aequoros_realm.py \
  --server https://id.aequoros.com --hosts production \
  --organization OR-XXXXXXXX --smtp-from-env \
  --secrets-out ~/.aequoros/keycloak-client-secrets.env
```

`--secrets-out` also writes `IDENTITY_ADMIN_CLIENT_SECRET` and one
`BANK_SSO_CLIENT_SECRET_<ORG>` line per organization.

Running it again changes only what differs. It never rotates an existing client secret.
`--secrets-out` writes the current confidential-client secrets to a mode-600 file.

The admin login may be server-wide, so the script refuses any request outside the
`aequoros` realm before sending it (other realms, `master`, `..` paths). A client's name,
root URL and base URL are set only when the script creates the client; later runs leave
changes made in the admin console alone.

Users who already exist in the realm are asked to set up an authenticator at their next
sign-in.

## Move existing users in

`migrate_users.py` creates one Keycloak user per email for everyone who can sign in today:
active console staff, active bank-app people (integration keys skipped) and active portal
staff. Every AequorOS password is an Argon2id hash, which Keycloak verifies natively, so
people keep their current password. Nobody is sent a reset. A person with a password in
more than one app keeps the one they used most recently. Portal staff get their `srg-*`
groups. Everyone sets up an authenticator at their first Keycloak sign-in.

```bash
# 1. Read the databases (read-only) into a private roster (mode 600; it holds hashes).
#    TENANT_DATABASE_URL must bypass row-level security (the worker's role).
TENANT_DATABASE_URL=... GATEWAY_DATABASE_URL=... \
  backend/.venv/bin/python deploy/keycloak/migrate_users.py roster \
  --out ~/.aequoros/keycloak/roster.json

# 2. Preview, then apply. --only <email> limits the run to named people.
KEYCLOAK_ADMIN_USER=<admin> python3 deploy/keycloak/migrate_users.py apply \
  --roster ~/.aequoros/keycloak/roster.json --server https://id.aequoros.com --dry-run
```

Re-running is safe. An existing Keycloak user keeps its password and authenticator; only
names, the verified-email flag and missing portal groups are brought in line. Nobody is
disabled or deleted. Delete the roster file once the migration is done.

## Point each application at it

The issuer is `https://id.aequoros.com/realms/aequoros` everywhere.

| Application | Settings |
| --- | --- |
| Operator API (`backend/.env`) | `OPERATOR_OIDC_ISSUER`, `OPERATOR_OIDC_CLIENT_ID=aequoros-console`. `OPERATOR_OIDC_REQUIRE_SECOND_FACTOR` defaults to `true` and cannot be turned off outside `local`/`test`. |
| Console (`console/.env`) | The same issuer and client id, plus `OPERATOR_OIDC_CLIENT_SECRET`. |
| Gateway API (`gateway/.env`) | `GATEWAY_OIDC_ISSUER`, `GATEWAY_OIDC_AUDIENCE=srg-portal`. Federating switches the gateway's own `/idp` off. |
| Portal | `GATEWAY_OIDC_ISSUER` (the same value) and `GATEWAY_OIDC_CLIENT_ID=srg-portal`; no secret. |
| Bank app | The organization's connection is not set in `.env`: an account admin enters the issuer, `aequoros-bank-<org>` and its secret under Access → Authentication, which stores a row in `sso_connections` with the organization's email domains. |
| Bank API invitations (`backend/.env`) | `IDENTITY_BASE_URL=https://id.aequoros.com`, `IDENTITY_REALM=aequoros`, `IDENTITY_ADMIN_CLIENT_SECRET`, and `BANK_APP_BASE_URL` (where the invitation email returns, e.g. `https://bank.aequoros.com`). |

An operator still needs an active `operator_users` row whose email is in
`OPERATOR_OIDC_ALLOWED_DOMAIN`. A bank user must already be provisioned, or be approved
through the just-in-time access request flow. Keycloak never creates accounts in AequorOS.
At a bank user's first Keycloak sign-in the bank app finds their account by email within
the organization and links it to the Keycloak subject; this also moves people over from a
previous provider such as Google. Portal staff get a new `staff_users` row under their
Keycloak subject; audit entries under their old gateway subject stay as they were.

## Inviting people and routing each organization

An account owner opens Access → Members → **Invite** and enters a work email. The bank
API creates the AequorOS account (active, single sign-on, baseline membership, no
grants) and asks Keycloak, through `aequoros-identity-admin`, to create the person and
email them a link. The link asks them to verify their email, choose a password and set
up an authenticator, then returns them to `/login?organization=OR-…`, which starts that
organization's sign-in. Their first sign-in links the Keycloak account by email. Until
then Members shows them as **Invited** with **Resend invitation**. Someone who already
has a Keycloak password gets no email; they can sign in at once. Inviting grants no
authority: the owner adds grants as for anyone else.

Only an organization whose enabled connection is this realm can invite. The invite must
use one of the connection's email domains. If Keycloak refuses or cannot be reached,
nothing is kept.

Afterwards a person signs in by typing their work email and choosing **Sign in with SSO**.
The dashboard asks the bank API which organization's connection admits that email
domain (`POST /auth/sso/discover`), remembers it in an httpOnly cookie, and starts that
organization's client. The choice only decides where the browser is sent: the bank API
still decides the tenant from the verified token's issuer and audience. So no two
enabled connections may share an issuer and client id, or an email domain; saving such a
connection is refused.

## The first sign-in after setting up an authenticator

Keycloak does not count the code typed while setting up an authenticator as a second
factor: the session it starts carries `amr: ["pwd"]`. The same happens once the session's
record of the code passes its 10-hour age. The console and the portal therefore check
`amr` at the callback. Without a second factor they send the person back to Keycloak
once with `prompt=login`, which asks for the password and the code. If that sign-in still
lacks a second factor, they stop with an error. So a new or migrated user enters their
password, sets up the authenticator, then enters the password and a code once more. The
bank app does not require the second factor in `amr`, so it signs them in straight away.

## Limits to know before switching over

- **The shared database runs older code in production.** Production's bank API refuses
  SSO when more than one connection is enabled. Enable a second organization's connection
  on the shared database only after production runs this code.
- **The service account can manage every user in the realm**, staff included, because
  Keycloak's user-management roles are realm-wide. The bank API uses it only to find,
  create and email invited people. Keep its secret only in the bank API's environment.
- **Switching an organization from Google.** The Demo Organization's enabled connection is
  Google today. Pointing it at Keycloak replaces Google for that organization; its people
  then sign in with their Keycloak account (same email) instead.
- **Signing out.** All three apps end the Keycloak session as well (RP-initiated logout),
  so the next sign-in asks for the password and code again.
- **Disabling a user.** A user disabled in Keycloak keeps console and portal access until
  their ID token expires, which is at most one hour.
- **Local testing.** Run Keycloak in dev mode on `http://localhost:8180`. Apply with
  `--server http://localhost:8180 --hosts local`. Use plain-HTTP issuers only for local
  development.
