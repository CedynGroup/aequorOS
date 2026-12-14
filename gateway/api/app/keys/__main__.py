"""``python -m app.keys``: move a gateway from key files to a key service.

python -m app.keys export-public > retired-keys.json
    The public half of every key now in use or retired, in the format of
    GATEWAY_RETIRED_KEYS_FILE. Run it BEFORE the switch: receipts, audit entries and
    filed packages signed until now verify against these for ever. Nothing private is
    written.

python -m app.keys complete-move
    Run AFTER the switch, with the old GATEWAY_KEYS_DIR still mounted: re-encrypt the
    authenticator secrets from the file key to the key service, so nobody has to set up
    their authenticator again, and record the move in the audit log. Safe to repeat.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys

from pydantic import JsonValue
from sqlalchemy import select

from app.audit.chain import Actor, append
from app.core.certs import certificate_thumbprint
from app.core.context import AppContext, app_context
from app.core.settings import Settings, get_settings
from app.db.models import AuditEntry, StaffAuthenticator
from app.enrolment.ca import require_ca
from app.keys.cipher import FILE_PREFIX, LocalFileCipher
from app.keys.provider import KEY_PURPOSES, KeyConfigurationError, jwks_document
from app.main import create_app


class Args(argparse.Namespace):
    command: str = ""


def export_public(ctx: AppContext) -> dict[str, JsonValue]:
    return {
        purpose: jwks_document(ctx.keys.public_keys(purpose))
        for purpose in KEY_PURPOSES
        if purpose != "devidp"  # ID tokens live an hour; nothing lasting is signed with it
    }


MOVED = "Moved gateway keys to the key service"


def complete_move(ctx: AppContext, settings: Settings) -> int:
    """Re-encrypt every secret still under the key file, all of them or none, and record
    the move: the keys now in use and the CA certificate made for it."""
    ctx.keys.check()
    old = LocalFileCipher(settings.keys_dir, settings.secrets_key_id, create=False)
    with ctx.db.session() as session:
        rows = session.scalars(
            select(StaffAuthenticator)
            .where(
                StaffAuthenticator.revoked_at.is_(None),
                StaffAuthenticator.secret.startswith(FILE_PREFIX, autoescape=True),
            )
            .with_for_update()
        ).all()
        for row in rows:
            row.secret = ctx.cipher.encrypt(old.decrypt(row.secret, row.subject), row.subject)
        recorded = session.scalar(select(AuditEntry.seq).where(AuditEntry.action == MOVED).limit(1))
        if rows or recorded is None:
            append(
                session,
                ctx.keys,
                ctx.clock,
                actor=Actor(
                    "system",
                    f"cli:{getpass.getuser()}",
                    "Deployment administrator",
                    "Gateway command line",
                ),
                category="credential",
                action=MOVED,
                object_type="gateway_keys",
                object_ref=ctx.keys.current("receipt").kid,
                detail={
                    "receipt_key": ctx.keys.current("receipt").kid,
                    "audit_key": ctx.keys.current("audit").kid,
                    "ca_certificate_sha256": certificate_thumbprint(
                        require_ca(ctx.ca).certificate()
                    ),
                    "authenticators": len(rows),
                },
            )
        return len(rows)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.keys",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("export-public")
    commands.add_parser("complete-move")
    args = parser.parse_args(argv, namespace=Args())
    settings = get_settings()
    try:
        ctx = app_context(create_app(settings, run_scheduler=False))
        if args.command == "export-public":
            print(json.dumps(export_public(ctx), indent=2))
            return 0
        if settings.key_store != "transit":
            print("refusing: GATEWAY_KEY_STORE is not transit", file=sys.stderr)
            return 2
        print(f"move recorded; {complete_move(ctx, settings)} authenticator secrets re-encrypted")
        return 0
    except KeyConfigurationError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
