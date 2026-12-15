"""Liveness and readiness."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.context import get_ctx
from app.db.migrate import schema_state
from app.keys.provider import KeyConfigurationError

_log = logging.getLogger("srg.health")

router = APIRouter(prefix="/health", tags=["Health"], include_in_schema=False)


class Health(BaseModel):
    status: Literal["ok", "unavailable"]
    checks: dict[str, str]


@router.get("/live")
def live() -> Health:
    return Health(status="ok", checks={})


@router.get("/ready")
def ready(request: Request) -> JSONResponse:
    ctx = get_ctx(request)
    checks: dict[str, str] = {}
    try:
        with ctx.db.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            version = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one_or_none()  # pyright: ignore[reportAny]
        checks["database"] = "ok"
        checks["schema"] = schema_state(version)
    except SQLAlchemyError:
        checks.setdefault("database", "unreachable")
        checks.setdefault("schema", "not migrated")
    custody: list[tuple[str, Callable[[], object]]] = [("keys", ctx.keys.check)]
    if ctx.settings.key_store == "transit" and ctx.ca is not None:
        custody.append(("certificate_authority", ctx.ca.certificate))
    if ctx.settings.uses_builtin_idp:
        custody.append(("secrets", ctx.cipher.check))
    for name, check in custody:
        if checks.get("keys", "ok") != "ok":
            break  # one key store: when it is down, do not wait for it again
        try:
            check()
            checks[name] = "ok"
        except (KeyConfigurationError, OSError) as exc:
            _log.error("readiness: %s unavailable: %s", name, exc)
            checks[name] = "unavailable"
    healthy = all(value.startswith("ok") for value in checks.values())
    body = Health(status="ok" if healthy else "unavailable", checks=checks)
    return JSONResponse(body.model_dump(), status_code=200 if healthy else 503)
