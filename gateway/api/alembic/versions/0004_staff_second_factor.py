# pyright: standard
"""second factor for staff accounts: authenticators and recovery codes

Adds two tables and changes none, so the previous release keeps working on this schema.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "staff_authenticators",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("subject", sa.String(length=120), nullable=False),
        sa.Column("secret", sa.Text(), nullable=False),
        sa.Column("last_step", sa.BigInteger(), nullable=False),
        sa.Column("failed_codes", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["subject"],
            ["staff_accounts.subject"],
            name=op.f("fk_staff_authenticators_subject_staff_accounts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_staff_authenticators")),
    )
    op.create_index(
        op.f("ix_staff_authenticators_subject"), "staff_authenticators", ["subject"], unique=False
    )
    op.create_index(
        "uq_staff_authenticators_in_use",
        "staff_authenticators",
        ["subject"],
        unique=True,
        sqlite_where=sa.text("revoked_at IS NULL"),
        postgresql_where=sa.text("revoked_at IS NULL"),
    )
    op.create_table(
        "staff_recovery_codes",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("authenticator_id", sa.String(length=36), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["authenticator_id"],
            ["staff_authenticators.id"],
            name=op.f("fk_staff_recovery_codes_authenticator_id_staff_authenticators"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_staff_recovery_codes")),
        sa.UniqueConstraint("code_hash", name=op.f("uq_staff_recovery_codes_code_hash")),
    )
    op.create_index(
        op.f("ix_staff_recovery_codes_authenticator_id"),
        "staff_recovery_codes",
        ["authenticator_id"],
        unique=False,
    )
    if op.get_bind().dialect.name == "postgresql":
        role = _app_role()
        if role:
            # Revoked, never deleted: the audit log's references stay resolvable.
            for table in ("staff_authenticators", "staff_recovery_codes"):
                op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {role}")


def _app_role() -> str | None:
    """The API's database role, as 0001 reads it: ``-x app_role=`` or ``GATEWAY_DB_APP_ROLE``."""
    import os
    import re

    from alembic import context

    role = context.get_x_argument(as_dictionary=True).get("app_role") or os.environ.get(
        "GATEWAY_DB_APP_ROLE"
    )
    if role and not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
        raise ValueError("app_role must be a plain lower-case identifier")
    return role or None


def downgrade() -> None:
    op.drop_table("staff_recovery_codes")
    op.drop_table("staff_authenticators")
