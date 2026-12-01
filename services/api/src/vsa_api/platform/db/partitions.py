"""Keep ``audit_log``'s monthly partitions provisioned ahead of time.

The work is done by the ``ensure_audit_log_partitions(months_ahead)`` SQL function
(migration 0003): idempotent, advisory-locked, creates each partition tenant-
isolated (RLS forced + policy) before attaching it, and moves any rows for that
month out of ``audit_log_default`` first. Without it, rows for a month with no
partition land in DEFAULT and that month's partition can no longer be created.

The API calls it at startup and then daily, so the window rolls forward even on a
long-lived process. It runs as the app role, which owns ``audit_log``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import structlog
from sqlalchemy import text

from vsa_api.platform.db.engine import get_engine

# Current UTC month + this many ahead. A missed run leaves months of headroom.
AUDIT_PARTITION_MONTHS_AHEAD = 3
REFRESH_INTERVAL_S = 24 * 60 * 60

log = structlog.get_logger(__name__)


async def ensure_audit_partitions(months_ahead: int = AUDIT_PARTITION_MONTHS_AHEAD) -> int:
    """Create any missing partitions; return how many were created."""
    async with get_engine().begin() as conn:
        created = await conn.scalar(
            text("SELECT ensure_audit_log_partitions(:n)"), {"n": months_ahead}
        )
    return int(created or 0)


async def _ensure_logged() -> None:
    try:
        created = await ensure_audit_partitions()
    except Exception:
        # Not fatal for serving requests (rows still land in DEFAULT, tenant-
        # isolated), but it must be fixed before the headroom runs out.
        log.exception("audit.partition_provisioning_failed")
    else:
        log.info("audit.partitions_ensured", created=created)


async def _refresh_forever(interval_s: float) -> None:
    while True:
        await asyncio.sleep(interval_s)
        await _ensure_logged()


@contextlib.asynccontextmanager
async def audit_partition_maintenance(
    interval_s: float = REFRESH_INTERVAL_S,
) -> AsyncIterator[None]:
    """Ensure partitions now, then refresh every ``interval_s`` until exit."""
    await _ensure_logged()
    task = asyncio.create_task(_refresh_forever(interval_s))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
