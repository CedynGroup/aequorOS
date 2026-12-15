#!/usr/bin/env python3
"""Move existing AequorOS sign-ins into the Keycloak ``aequoros`` realm, keeping passwords.

Every AequorOS password is an Argon2id hash, and Keycloak verifies Argon2id natively, so
each person keeps the password they use today. Nobody is sent a reset. What changes is
that everyone sets up an authenticator app at their first Keycloak sign-in, because the
realm requires one.

Two steps, so the databases and Keycloak are never touched by the same run:

1. ``roster`` reads the three databases (read-only) and writes one entry per email to a
   private file (mode 600; it holds password hashes). It needs ``psycopg``: run it with
   the backend's Python.

       TENANT_DATABASE_URL=... GATEWAY_DATABASE_URL=... \\
           backend/.venv/bin/python deploy/keycloak/migrate_users.py roster \\
           --out ~/.aequoros/keycloak/roster.json

   ``TENANT_DATABASE_URL`` must be a role that bypasses row-level security (the worker's
   role): the bank ``users`` table reads as empty otherwise, and the run stops.

2. ``apply`` creates the people in Keycloak (stdlib only). ``--dry-run`` prints every
   change and writes nothing.

       KEYCLOAK_ADMIN_USER=... python3 deploy/keycloak/migrate_users.py apply \\
           --roster ~/.aequoros/keycloak/roster.json --server https://sso.cedynhq.com --dry-run

Who is moved: active console staff (``operator_users``), active bank-app people
(``users``, skipping integration keys) and active portal staff (``staff_accounts``).
One Keycloak user per email serves every app that person uses. When a person has a
password in more than one app, the one used most recently is kept (``password_from``).

Re-running is safe. An existing Keycloak user keeps its password and authenticator; only
names, the verified-email flag and missing portal groups are brought in line. Nobody is
disabled or deleted, and a portal group added in Keycloak later is reported, not removed.
Authority still lives in each app's own database: a Keycloak account alone opens nothing.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
import stat
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parent))
from aequoros_realm import GATEWAY_GROUPS, REALM, Keycloak  # noqa: E402

# When two apps hold a password and neither was ever used, prefer this order.
SOURCE_ORDER: Final = ("portal", "console", "bank")

TENANT_SQL: Final = """
    select u.email, u.display_name, u.organization_id, u.password_hash, u.last_login_at
    from users u
    where u.is_active and u.auth_provider <> 'service' and u.email not like '%%.invalid'
"""
OPERATOR_SQL: Final = """
    select email, display_name, password_hash, last_login_at
    from operator_users where is_active
"""
GATEWAY_SQL: Final = """
    select email, name, given_name, family_name, groups, password_hash, last_sign_in_at
    from staff_accounts where status = 'active'
"""


# -- roster -------------------------------------------------------------------------


def _split_name(name: str) -> tuple[str, str]:
    first, _, rest = name.strip().partition(" ")
    return first, rest


def _entry(roster: dict[str, dict[str, Any]], email: str) -> dict[str, Any]:
    key = email.strip().lower()
    return roster.setdefault(
        key,
        {
            "email": key,
            "first_name": "",
            "last_name": "",
            "apps": [],
            "groups": [],
            "passwords": [],
        },
    )


def _password(entry: dict[str, Any], source: str, phc: str | None, used: datetime | None) -> None:
    if phc and phc.startswith("$argon2"):
        entry["passwords"].append(
            {"source": source, "hash": phc, "used": used.isoformat() if used else None}
        )


def _choose_password(entry: dict[str, Any]) -> None:
    def rank(p: dict[str, Any]) -> tuple[str, int]:
        return (p["used"] or "", -SOURCE_ORDER.index(p["source"]))

    candidates = entry.pop("passwords")
    best = max(candidates, key=rank) if candidates else None
    entry["password_hash"] = best["hash"] if best else None
    entry["password_from"] = best["source"] if best else None


def build_roster(tenant_url: str, gateway_url: str) -> list[dict[str, Any]]:
    import psycopg  # noqa: PLC0415 - only the roster step needs a database driver

    roster: dict[str, dict[str, Any]] = {}
    with psycopg.connect(tenant_url, connect_timeout=20) as db:
        db.read_only = True
        bank = db.execute(TENANT_SQL).fetchall()
        if not bank:
            raise SystemExit(
                "No bank-app users were readable: TENANT_DATABASE_URL must bypass row-level "
                "security (use the worker's role)."
            )
        for email, display, organization, phc, used in bank:
            entry = _entry(roster, email)
            entry["apps"].append(f"bank:{organization}")
            if not entry["first_name"]:
                entry["first_name"], entry["last_name"] = _split_name(display or "")
            _password(entry, "bank", phc, used)
        for email, display, phc, used in db.execute(OPERATOR_SQL).fetchall():
            entry = _entry(roster, email)
            entry["apps"].append("console")
            entry["first_name"], entry["last_name"] = _split_name(display or "")
            _password(entry, "console", phc, used)
    with psycopg.connect(gateway_url, connect_timeout=20) as db:
        db.read_only = True
        for email, name, given, family, groups, phc, used in db.execute(GATEWAY_SQL).fetchall():
            entry = _entry(roster, email)
            entry["apps"].append("portal")
            entry["groups"] = sorted(g for g in groups or [] if g in GATEWAY_GROUPS)
            if given or family:
                entry["first_name"], entry["last_name"] = given or "", family or ""
            else:
                entry["first_name"], entry["last_name"] = _split_name(name or "")
            _password(entry, "portal", phc, used)
    people = [roster[key] for key in sorted(roster)]
    for entry in people:
        _choose_password(entry)
    return people


def write_private(path: Path, people: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(people, handle, indent=2)
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)


def read_private(path: Path) -> list[dict[str, Any]]:
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SystemExit(f"{path} holds password hashes; make it private first (chmod 600).")
    people: list[dict[str, Any]] = json.loads(path.read_text())
    return people


# -- apply --------------------------------------------------------------------------


def _b64(text: str) -> str:
    """PHC strings use unpadded base64; Keycloak reads standard padded base64."""
    return base64.b64encode(base64.b64decode(text + "=" * (-len(text) % 4))).decode()


def keycloak_credential(phc: str) -> dict[str, Any]:
    """Turn ``$argon2id$v=19$m=..,t=..,p=..$salt$hash`` into a Keycloak password credential."""
    _, algorithm, version, params, salt, digest = phc.split("$")
    if algorithm not in {"argon2id", "argon2i", "argon2d"}:
        raise ValueError(f"not an Argon2 hash: {algorithm}")
    cost = dict(item.split("=", 1) for item in params.split(","))
    length = len(base64.b64decode(digest + "=" * (-len(digest) % 4)))
    return {
        "type": "password",
        "credentialData": json.dumps(
            {
                "hashIterations": int(cost["t"]),
                "algorithm": "argon2",
                "additionalParameters": {
                    "hashLength": [str(length)],
                    "memory": [cost["m"]],
                    "type": [algorithm.removeprefix("argon2")],
                    "version": ["1.3" if version == "v=19" else "1.0"],
                    "parallelism": [cost["p"]],
                },
            }
        ),
        "secretData": json.dumps({"value": _b64(digest), "salt": _b64(salt)}),
    }


def _group_ids(kc: Keycloak) -> dict[str, str]:
    groups = kc.call("GET", f"/{REALM}/groups?max=500&briefRepresentation=true") or []
    found = {g["name"]: g["id"] for g in groups if g.get("name") in GATEWAY_GROUPS}
    missing = sorted(set(GATEWAY_GROUPS) - set(found))
    if missing:
        raise SystemExit(f"Run aequoros_realm.py first; missing groups: {', '.join(missing)}")
    return found


def _find(kc: Keycloak, email: str) -> dict[str, Any] | None:
    query = urllib.parse.urlencode({"email": email, "exact": "true"})
    found = kc.call("GET", f"/{REALM}/users?{query}") or []
    return found[0] if found else None


def apply_person(kc: Keycloak, person: dict[str, Any], groups: dict[str, str]) -> list[str]:
    email = person["email"]
    wanted = {
        "firstName": person["first_name"],
        "lastName": person["last_name"],
        "email": email,
        "emailVerified": True,
    }
    notes: list[str] = []
    user = _find(kc, email)
    if user is None:
        body: dict[str, Any] = {"username": email, "enabled": True, **wanted}
        if person.get("password_hash"):
            body["credentials"] = [keycloak_credential(person["password_hash"])]
            notes.append(f"create, keeping the {person['password_from']} password")
        else:
            notes.append("create WITHOUT a password (none on file): set one before first use")
        kc.call("POST", f"/{REALM}/users", body)
        user = None if kc.dry_run else _find(kc, email)
        current_groups: set[str] = set()
    else:
        # Keycloak drops an empty name rather than storing "", so treat the two alike.
        drift = {k: v for k, v in wanted.items() if (user.get(k) or "") != (v or "")}
        if drift:
            notes.append("update " + ", ".join(sorted(drift)))
            kc.call("PUT", f"/{REALM}/users/{user['id']}", {**user, **wanted})
        credentials = kc.call("GET", f"/{REALM}/users/{user['id']}/credentials") or []
        if not any(c.get("type") == "password" for c in credentials):
            notes.append("exists without a password: set one in Keycloak (not overwritten here)")
        if not user.get("enabled", True):
            notes.append("exists but is DISABLED in Keycloak: left disabled")
        member = kc.call("GET", f"/{REALM}/users/{user['id']}/groups") or []
        current_groups = {g["name"] for g in member}
    for name in sorted(set(person["groups"]) - current_groups):
        notes.append(f"add group {name}")
        if user is not None:
            kc.call("PUT", f"/{REALM}/users/{user['id']}/groups/{groups[name]}")
    extra = sorted((current_groups & set(GATEWAY_GROUPS)) - set(person["groups"]))
    if extra:
        notes.append(f"keeps Keycloak-only group(s) {', '.join(extra)} (not removed)")
    return notes


def apply_roster(kc: Keycloak, people: list[dict[str, Any]]) -> int:
    groups = _group_ids(kc)
    changes = 0
    for person in people:
        notes = apply_person(kc, person, groups)
        apps = ", ".join(person["apps"])
        print(f"  {person['email']}  [{apps}]")
        for note in notes or ["no change"]:
            print(f"      {note}")
        changes += bool(notes) and not all("not removed" in n or "DISABLED" in n for n in notes)
    return changes


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    steps = parser.add_subparsers(dest="step", required=True)
    roster = steps.add_parser("roster", help="read the databases and write the roster file")
    roster.add_argument("--out", type=Path, required=True)
    apply = steps.add_parser("apply", help="create the roster's people in Keycloak")
    apply.add_argument("--roster", type=Path, required=True)
    apply.add_argument("--server", default="http://localhost:8180")
    apply.add_argument("--dry-run", action="store_true")
    apply.add_argument(
        "--only", action="append", default=[], help="apply just this email (repeatable)"
    )
    args = parser.parse_args(argv)

    if args.step == "roster":
        people = build_roster(os.environ["TENANT_DATABASE_URL"], os.environ["GATEWAY_DATABASE_URL"])
        out = args.out.expanduser()
        write_private(out, people)
        print(f"{len(people)} people written to {out} (mode 600):")
        for person in people:
            print(
                f"  {person['email']}  [{', '.join(person['apps'])}]  "
                f"password from {person['password_from'] or 'nowhere'}"
                + (f"  groups {', '.join(person['groups'])}" if person["groups"] else "")
            )
        return 0

    people = read_private(args.roster.expanduser())
    if args.only:
        wanted = {email.lower() for email in args.only}
        people = [p for p in people if p["email"] in wanted]
        if missing := wanted - {p["email"] for p in people}:
            raise SystemExit(f"not in the roster: {', '.join(sorted(missing))}")
    user = os.environ.get("KEYCLOAK_ADMIN_USER") or input("Keycloak admin user: ")
    password = os.environ.get("KEYCLOAK_ADMIN_PASSWORD") or getpass.getpass(
        "Keycloak admin password: "
    )
    kc = Keycloak.login(args.server, user, password, dry_run=args.dry_run)
    verb = "Dry run (nothing is written) of" if args.dry_run else "Applying"
    print(f"{verb} {len(people)} people to realm '{REALM}' on {args.server}:")
    changes = apply_roster(kc, people)
    print("  no changes" if not changes else f"{changes} people changed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
