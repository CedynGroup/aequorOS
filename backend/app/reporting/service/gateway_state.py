"""What a bank's stored gateway record proves about its connection.

Enrolling registers a bank on the gateway; it does not show the bank can file. The
connection counts as verified only once a test made *as the bank* has passed for the
client it now holds. A later failed test (the gateway was down for a minute) does not
take that away; enrolling again does, until its own test passes.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import cast

LAST_TEST = "last_connection_test"
VERIFIED_AT = "connection_verified_at"

NOT_VERIFIED = (
    "Your bank is registered on the AequorOS Reporting Gateway, but its connection has not "
    "passed a test yet, so it cannot file. Test the connection in Settings, or ask your "
    "AequorOS team."
)


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def registered(config: Mapping[str, object]) -> bool:
    """The gateway has registered this bank and issued it a client."""
    return bool(config.get("enrolled_at"))


def verified_at(config: Mapping[str, object]) -> datetime | None:
    """When the bank's present connection first passed a test, or ``None``.

    Records written before ``connection_verified_at`` existed prove it through their
    last test, when that test passed.
    """
    if not registered(config):
        return None
    stamped = _time(config.get(VERIFIED_AT))
    if stamped is not None:
        return stamped
    raw = config.get(LAST_TEST)
    test = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    return _time(test.get("at")) if test.get("ok") is True else None


def can_file(config: Mapping[str, object]) -> bool:
    return verified_at(config) is not None


def with_test_result(
    config: Mapping[str, object], *, at: datetime, ok: bool, new_connection: bool = False
) -> dict[str, object]:
    """``config`` with this test recorded. ``new_connection``: earlier passes do not count."""
    verified = None if new_connection else verified_at(config)
    if ok and verified is None:
        verified = at
    updated = dict(config)
    updated[LAST_TEST] = {"at": at.isoformat(), "ok": ok}
    if verified is None:
        updated.pop(VERIFIED_AT, None)
    else:
        updated[VERIFIED_AT] = verified.isoformat()
    return updated
