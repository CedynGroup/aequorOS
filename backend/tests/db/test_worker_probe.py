"""The worker container's health probe: the same two questions, cheap to start.

The heartbeat query itself runs against PostgreSQL in
``tests/services/test_worker_lanes_integration.py``; these tests use no database.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import worker_probe

BACKEND = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
STALE_AFTER = timedelta(seconds=900)


def test_the_probe_does_not_load_the_job_handlers() -> None:
    """Docker starts a fresh interpreter per probe; ``app.worker`` cost ~9 CPU-seconds."""
    script = (
        "import sys, app.db.worker_probe; "
        "print(*sorted(m for m in sys.modules if m.startswith('app.')), sep='\\n')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=BACKEND,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    loaded = set(result.stdout.split())
    assert "app.db.worker_probe" in loaded
    outside_kernel = sorted(m for m in loaded if m.split(".")[1] not in {"core", "db"})
    assert outside_kernel == []


def test_a_missing_heartbeat_fails() -> None:
    with pytest.raises(RuntimeError, match="No heartbeat"):
        worker_probe.require_fresh_heartbeat(None, stale_after=STALE_AFTER, now=NOW)


def test_a_stale_heartbeat_fails_and_says_how_old() -> None:
    with pytest.raises(RuntimeError, match=r"901s old \(limit 900s\)"):
        worker_probe.require_fresh_heartbeat(
            NOW - timedelta(seconds=901), stale_after=STALE_AFTER, now=NOW
        )


def test_a_heartbeat_at_the_limit_passes() -> None:
    worker_probe.require_fresh_heartbeat(NOW - STALE_AFTER, stale_after=STALE_AFTER, now=NOW)


class _WorkerEngine:
    """Stands in for the worker engine: hands out one marker connection."""

    def __init__(self) -> None:
        self.connection = object()

    @contextmanager
    def connect(self) -> Iterator[object]:
        yield self.connection


def test_the_probe_checks_claim_access_then_this_workers_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    engine = _WorkerEngine()
    monkeypatch.setenv("WORKER_ID", "risk-worker")
    monkeypatch.setenv("WORKER_STALE_JOB_SECONDS", "900")
    monkeypatch.setattr(
        worker_probe, "assert_worker_database_access", lambda: calls.append("access")
    )
    # The probe reads only the worker engine from the sessionmaker.
    worker_sessionmaker = SimpleNamespace(kw={"bind": engine})
    monkeypatch.setattr(worker_probe, "get_worker_sessionmaker", lambda: worker_sessionmaker)
    monkeypatch.setattr(worker_probe, "utc_now", lambda: NOW)

    def latest(connection: object, worker_id: str | None) -> datetime:
        calls.append((connection is engine.connection, worker_id))
        return NOW - timedelta(seconds=901)

    monkeypatch.setattr(worker_probe, "latest_heartbeat", latest)

    with pytest.raises(RuntimeError, match="901s old"):
        worker_probe.healthcheck()
    assert calls == ["access", (True, "risk-worker")]
