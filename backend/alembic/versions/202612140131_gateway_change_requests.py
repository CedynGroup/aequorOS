"""Two-person control over changes to the reporting gateway.

Adds ``operator_gateway_change_requests``: one member of staff asks for a change to who
may file (enrol a bank or an institution, issue a client, register a signature key, mark
an institution live) and another decides it. The table refuses an approval by the person
who asked, and refuses DELETE and TRUNCATE, so the record of each decision stays.

Staff control-plane table: no row-level security and no grants to the tenant roles,
like ``operator_audit_log``.

Revision ID: 202612140131
Revises: 202611230130
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "202612140131"
down_revision = "202611230130"
branch_labels = None
depends_on = None

_TABLE = "operator_gateway_change_requests"


def upgrade() -> None:
    op.create_table(
        _TABLE,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("institution_code", sa.String(4), nullable=False),
        sa.Column(
            "organization_id", sa.String(16), sa.ForeignKey("organizations.id"), nullable=True
        ),
        sa.Column("bank_id", sa.String(16), sa.ForeignKey("banks.id"), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("requested_by", sa.String(320), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_by", sa.String(320), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.String(500), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("last_error", sa.String(500), nullable=True),
        sa.CheckConstraint(
            "kind IN ('bank_enrolment', 'institution_enrolment', 'client_issue', "
            "'signing_key', 'go_live')",
            name="ck_operator_gateway_change_requests_kind",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'declined', 'withdrawn')",
            name="ck_operator_gateway_change_requests_status",
        ),
        sa.CheckConstraint(
            "status <> 'approved' OR "
            "(decided_by IS NOT NULL AND lower(decided_by) <> lower(requested_by))",
            name="ck_operator_gateway_change_requests_two_people",
        ),
        sa.CheckConstraint(
            "(kind = 'bank_enrolment') = (bank_id IS NOT NULL)",
            name="ck_operator_gateway_change_requests_bank",
        ),
        sa.CheckConstraint(
            "(organization_id IS NULL) = (bank_id IS NULL)",
            name="ck_operator_gateway_change_requests_org",
        ),
    )
    op.create_index(
        "uq_operator_gateway_change_requests_pending",
        _TABLE,
        ["kind", "institution_code"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )
    op.create_index("ix_operator_gateway_change_requests_requested_at", _TABLE, ["requested_at"])
    op.create_index("ix_operator_gateway_change_requests_bank", _TABLE, ["bank_id", "requested_at"])
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(f"""
        CREATE TRIGGER {_TABLE}_retained BEFORE DELETE ON {_TABLE}
          FOR EACH ROW EXECUTE FUNCTION aequoros_append_only_guard();
        CREATE TRIGGER {_TABLE}_no_truncate BEFORE TRUNCATE ON {_TABLE}
          FOR EACH STATEMENT EXECUTE FUNCTION aequoros_append_only_guard();
    """)


def downgrade() -> None:
    op.drop_table(_TABLE)
