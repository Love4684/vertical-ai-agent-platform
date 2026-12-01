"""audit_log partitions are provisioned ahead of time (migration 0003).

Regression for the 2026-12-01 rollover: 0001 created a fixed Sep-Nov window and
nothing created December, so December rows fell into ``audit_log_default`` and the
December partition could no longer be created. These tests pin the rolling window
(current UTC month + ``AUDIT_PARTITION_MONTHS_AHEAD``), exact month boundaries,
that provisioning moves stranded DEFAULT rows without loss while keeping tenant
isolation, and that the API's startup hook never takes the process down.

All run as the real non-superuser app role. Tests that add/remove partitions do so
inside a transaction that is rolled back, so the shared test schema is unchanged.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from vsa_api.platform.db import partitions
from vsa_api.platform.db.engine import get_engine
from vsa_api.platform.db.partitions import (
    AUDIT_PARTITION_MONTHS_AHEAD,
    audit_partition_maintenance,
    ensure_audit_partitions,
)

_POLICY_QUAL = "(org_id = (NULLIF(current_setting('app.org_id'::text, true), ''::text))::uuid)"


def _add_months(month_start: datetime, months: int) -> datetime:
    index = month_start.year * 12 + (month_start.month - 1) + months
    return month_start.replace(year=index // 12, month=index % 12 + 1)


async def _db_month_start(conn: AsyncConnection) -> datetime:
    """Current UTC month start per the *database* clock (what routing uses)."""
    value = await conn.scalar(text("SELECT date_trunc('month', now() AT TIME ZONE 'UTC')"))
    assert isinstance(value, datetime)
    return value.replace(tzinfo=UTC)


_BOUND = re.compile(r"FOR VALUES FROM \('([^']+)'\) TO \('([^']+)'\)")


async def _partition_for(conn: AsyncConnection, created_at: datetime) -> str | None:
    """Name of the ranged leaf partition whose [from, to) contains ``created_at``."""
    rows = await conn.execute(
        text(
            "SELECT c.relname, pg_get_expr(c.relpartbound, c.oid) "
            "FROM pg_partition_tree('audit_log') t JOIN pg_class c ON c.oid = t.relid "
            "WHERE t.isleaf"
        )
    )
    for name, bound in rows:
        match = _BOUND.fullmatch(bound)
        if match and (
            datetime.fromisoformat(match[1]) <= created_at < datetime.fromisoformat(match[2])
        ):
            return str(name)
    return None


async def _insert_as(conn: AsyncConnection, org: uuid.UUID, created_at: datetime) -> None:
    await conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org)})
    await conn.execute(
        text(
            "INSERT INTO audit_log (org_id, action, resource_type, created_at) "
            "VALUES (:org, 'create', 'agent', :ts)"
        ),
        {"org": org, "ts": created_at},
    )


async def _count_as(conn: AsyncConnection, org: uuid.UUID, table: str) -> int:
    await conn.execute(text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org)})
    count = await conn.scalar(text(f"SELECT count(*) FROM {table}"))  # noqa: S608
    return int(count or 0)


async def test_schema_is_migrated_with_the_provisioning_function():
    async with get_engine().connect() as conn:
        exists = await conn.scalar(
            text("SELECT count(*) FROM pg_proc WHERE proname = 'ensure_audit_log_partitions'")
        )
    assert exists == 1, "test DB is behind: run `alembic upgrade head` against VSA_DB_URL"


async def test_current_and_next_months_have_partitions():
    async with get_engine().connect() as conn:
        month = await _db_month_start(conn)
        for offset in range(AUDIT_PARTITION_MONTHS_AHEAD + 1):
            start = _add_months(month, offset)
            expected = f"audit_log_{start:%Y_%m}"
            # First and last microsecond of the month both route to that month.
            assert await _partition_for(conn, start) == expected
            last = _add_months(month, offset + 1) - timedelta(microseconds=1)
            assert await _partition_for(conn, last) == expected


async def test_ensure_is_idempotent():
    assert await ensure_audit_partitions() == 0
    assert await ensure_audit_partitions() == 0


async def test_ensure_rejects_out_of_range_horizon():
    with pytest.raises(DBAPIError, match="months_ahead must be between 0 and 24"):
        await ensure_audit_partitions(months_ahead=25)


async def test_provisioning_moves_stranded_default_rows_without_loss(make_org):
    """Recreate the 2026-12-01 failure for the last month of the window, then heal it."""
    org_a, org_b = await make_org(), await make_org()

    async with get_engine().connect() as conn:
        tx = await conn.begin()
        try:
            month = await _db_month_start(conn)
            target_start = _add_months(month, AUDIT_PARTITION_MONTHS_AHEAD)
            target_end = _add_months(month, AUDIT_PARTITION_MONTHS_AHEAD + 1)
            target = f"audit_log_{target_start:%Y_%m}"

            # Simulate "nobody provisioned this month": remove its (empty) partition.
            await conn.execute(text(f"ALTER TABLE audit_log DETACH PARTITION {target}"))
            await conn.execute(text(f"DROP TABLE {target}"))

            # Rows for that month now strand in DEFAULT — exactly the production bug.
            in_month = (target_start, target_end - timedelta(microseconds=1))
            for org in (org_a, org_b):
                for ts in in_month:
                    await _insert_as(conn, org, ts)
                await _insert_as(conn, org, target_end)  # next month: out of window
            assert await _count_as(conn, org_a, "audit_log_default") == 3
            assert await _count_as(conn, org_b, "audit_log_default") == 3

            created = await conn.scalar(
                text("SELECT ensure_audit_log_partitions(:n)"),
                {"n": AUDIT_PARTITION_MONTHS_AHEAD},
            )
            assert created == 1

            # Moved, not copied or dropped: in-month rows now live in the new partition.
            for org in (org_a, org_b):
                assert await _count_as(conn, org, target) == 2
                assert await _count_as(conn, org, "audit_log_default") == 1
                assert await _count_as(conn, org, "audit_log") == 3
            assert await _partition_for(conn, target_start) == target

            # The new partition is tenant-isolated even when addressed directly.
            await conn.execute(
                text("SELECT set_config('app.org_id', :org, true)"), {"org": str(org_b)}
            )
            leaked = await conn.scalar(
                text(f"SELECT count(*) FROM {target} WHERE org_id = :a"),  # noqa: S608
                {"a": org_a},
            )
            assert leaked == 0
            rls = (
                await conn.execute(
                    text(
                        "SELECT c.relrowsecurity, c.relforcerowsecurity, "
                        "  (SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname "
                        "     AND p.qual = :qual AND p.with_check = :qual) "
                        "FROM pg_class c WHERE c.relname = :t"
                    ),
                    {"t": target, "qual": _POLICY_QUAL},
                )
            ).one()
            assert tuple(rls) == (True, True, 1)
        finally:
            await tx.rollback()

    # Rolled back: the shared schema still has the partition, untouched.
    async with get_engine().connect() as conn:
        assert await _partition_for(conn, target_start) == target


async def test_startup_hook_provisions_and_survives_failures(monkeypatch):
    async with audit_partition_maintenance(interval_s=3600):
        pass  # ensure ran against the real DB without raising

    async def boom(months_ahead: int = 0) -> int:
        raise RuntimeError("db down")

    monkeypatch.setattr(partitions, "ensure_audit_partitions", boom)
    async with audit_partition_maintenance(interval_s=3600):
        pass  # failure is logged, not raised: the API still starts
