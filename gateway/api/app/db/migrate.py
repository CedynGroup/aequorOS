"""Programmatic Alembic: upgrade and reset the gateway's own migration chain."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from alembic import command

API_ROOT = Path(__file__).resolve().parents[2]


def alembic_config(url: str, *, schema: str | None = None, app_role: str | None = None) -> Config:
    config = Config(str(API_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(API_ROOT / "alembic"))
    args = [f"url={url}"]
    if schema:
        args.append(f"schema={schema}")
    if app_role:
        args.append(f"app_role={app_role}")
    config.cmd_opts = Namespace(x=args)
    return config


def schema_state(version: str | None) -> str:
    """A database's revision against this release's: ``ok (0004)`` or what is wrong.

    A revision this release does not know was made by a newer one. That is accepted: the
    database is migrated before the API is replaced, and revisions only add.
    """
    if not version:
        return "not migrated"
    script = ScriptDirectory(str(API_ROOT / "alembic"))
    head = script.get_current_head()
    if version == head:
        return f"ok ({version})"
    if any(revision.revision == version for revision in script.walk_revisions()):
        return f"behind ({version}, needs {head})"
    return f"ok ({version}, newer than this release)"


def upgrade(url: str, *, schema: str | None = None, app_role: str | None = None) -> None:
    command.upgrade(alembic_config(url, schema=schema, app_role=app_role), "head")


def reset(url: str, *, schema: str | None = None) -> None:
    config = alembic_config(url, schema=schema)
    command.downgrade(config, "base")
    command.upgrade(config, "head")
