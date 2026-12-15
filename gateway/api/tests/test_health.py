# pyright: standard
"""Readiness tells the truth about the schema."""

from __future__ import annotations

from sqlalchemy import text

from app.db.migrate import schema_state
from tests.harness import Harness


def test_ready_only_on_a_schema_this_release_can_use(harness: Harness) -> None:
    ready = harness.client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json()["checks"]["schema"] == "ok (0004)"
    # A database left behind: the tables this release reads are not there.
    with harness.engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '0003'"))
    behind = harness.client.get("/health/ready")
    assert behind.status_code == 503
    assert behind.json()["checks"]["schema"] == "behind (0003, needs 0004)"
    # One migrated by the next release, while this one is still serving.
    with harness.engine.begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '0099'"))
    assert harness.client.get("/health/ready").status_code == 200
    assert schema_state(None) == "not migrated"
