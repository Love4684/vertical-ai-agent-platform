"""audit_log partitions must not bypass tenant isolation.

Postgres applies a partitioned table's RLS policies only when rows are reached
*through the parent*. A query that names a partition directly
(``SELECT * FROM audit_log_2026_11``) is checked against the partition's own
RLS settings, so every leaf partition needs RLS + FORCE RLS + the tenant policy
(migration 0002). These tests run as the real non-superuser application role.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from vsa_api.platform.audit import write_audit
from vsa_api.platform.db.engine import get_engine
from vsa_api.platform.db.session import TenantScopedSession

_LEAF_PARTITIONS = text(
    "SELECT relid::regclass::text FROM pg_partition_tree('audit_log') " "WHERE isleaf ORDER BY 1"
)
_POLICY_QUAL = "(org_id = (NULLIF(current_setting('app.org_id'::text, true), ''::text))::uuid)"


async def _leaf_partitions() -> list[str]:
    async with get_engine().connect() as conn:
        return list((await conn.execute(_LEAF_PARTITIONS)).scalars())


async def _seed_audit_rows(org_a: uuid.UUID, org_b: uuid.UUID) -> None:
    """One row per org in the current month, plus one per org in DEFAULT."""
    for org in (org_a, org_b):
        async with TenantScopedSession(str(org)) as session:
            await write_audit(
                session,
                org_id=org,
                actor_user_id=None,
                action="create",
                resource_type="agent",
                resource_id=uuid.uuid4(),
                after={"name": str(org)},
            )
            # Far-future timestamp routes into audit_log_default.
            await session.execute(
                text(
                    "INSERT INTO audit_log (org_id, action, resource_type, created_at) "
                    "VALUES (:org, 'create', 'agent', '2099-01-15')"
                ),
                {"org": org},
            )


async def test_runs_as_a_role_that_is_subject_to_rls():
    # Guard: as a superuser / BYPASSRLS role every test below would pass vacuously.
    async with get_engine().connect() as conn:
        row = (
            await conn.execute(
                text("SELECT rolsuper, rolbypassrls FROM pg_roles " "WHERE rolname = current_user")
            )
        ).one()
    assert row.rolsuper is False
    assert row.rolbypassrls is False


async def test_every_audit_partition_has_forced_rls_and_tenant_policy():
    async with get_engine().connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
                    "       (SELECT count(*) FROM pg_policies p "
                    "         WHERE p.tablename = c.relname AND p.cmd = 'ALL' "
                    "           AND p.qual = :qual AND p.with_check = :qual) AS policies "
                    "FROM pg_partition_tree('audit_log') t "
                    "JOIN pg_class c ON c.oid = t.relid WHERE t.isleaf"
                ),
                {"qual": _POLICY_QUAL},
            )
        ).all()
    assert rows, "audit_log has no partitions"
    for name, rls, force, policies in rows:
        assert rls, f"{name}: RLS not enabled"
        assert force, f"{name}: RLS not forced (table owner would bypass it)"
        assert policies == 1, f"{name}: missing tenant isolation policy"


async def test_parent_read_is_tenant_isolated(make_org):
    org_a, org_b = await make_org(), await make_org()
    await _seed_audit_rows(org_a, org_b)

    async with TenantScopedSession(str(org_b)) as session:
        orgs = (await session.execute(text("SELECT DISTINCT org_id FROM audit_log"))).scalars()
        assert set(orgs) == {org_b}


async def test_direct_partition_read_cannot_see_another_tenant(make_org):
    org_a, org_b = await make_org(), await make_org()
    await _seed_audit_rows(org_a, org_b)
    partitions = await _leaf_partitions()

    for partition in partitions:
        async with TenantScopedSession(str(org_b)) as session:
            leaked = await session.scalar(
                text(f"SELECT count(*) FROM {partition} WHERE org_id = :a"),  # noqa: S608
                {"a": org_a},
            )
            assert leaked == 0, f"org B read org A's rows directly from {partition}"

    # The seeded rows really are in the partitions (the check above is not vacuous).
    async with TenantScopedSession(str(org_a)) as session:
        own = await session.scalar(
            text("SELECT count(*) FROM audit_log_default WHERE org_id = :a"), {"a": org_a}
        )
        assert own == 1


async def test_unscoped_direct_partition_read_sees_nothing(make_org):
    org_a, org_b = await make_org(), await make_org()
    await _seed_audit_rows(org_a, org_b)

    async with get_engine().connect() as conn:  # no app.org_id set at all
        for partition in await _leaf_partitions():
            count = await conn.scalar(text(f"SELECT count(*) FROM {partition}"))  # noqa: S608
            assert count == 0, f"unscoped read of {partition} returned {count} rows"


async def test_direct_partition_write_into_another_tenant_is_rejected(make_org):
    org_a, org_b = await make_org(), await make_org()

    with pytest.raises(DBAPIError):
        async with TenantScopedSession(str(org_a)) as session:
            await session.execute(
                text(
                    "INSERT INTO audit_log_default (org_id, action, resource_type, created_at) "
                    "VALUES (:b, 'create', 'agent', '2099-01-15')"
                ),
                {"b": org_b},
            )
            await session.flush()
