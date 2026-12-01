"""enforce tenant RLS on every audit_log partition

Revision ID: 0002_audit_partition_rls
Revises: 0001_initial
Create Date: 2026-11-27

Why: 0001 enabled + forced RLS on the partitioned parent ``audit_log`` only.
Postgres applies a parent's policies only to rows reached *through the parent*;
a statement that names a partition directly (``SELECT/INSERT ... audit_log_2026_11``)
is checked against the partition's own RLS settings, which were off. The app
role (which owns the tables) could therefore read and write any tenant's audit
rows by addressing a partition.

What: for every leaf partition of ``audit_log`` (found from the catalog, so it
covers whatever partitions exist when this runs), ENABLE + FORCE row level
security and add the same tenant policy as the parent. Rows routed through the
parent are unaffected (only the parent's policy applies to them), so the app's
insert/read path does not change. No data is touched.

Any partition added later must get the same treatment;
``tests/integration/test_audit_partition_rls.py`` asserts this for every leaf
partition and fails if one is missing it.

Forward-only: downgrading would reopen a cross-tenant leak, so it is refused.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_audit_partition_rls"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Same predicate as the parent policy in 0001 (NULLIF: unset/empty org -> no rows).
_TENANT_PREDICATE = "org_id = NULLIF(current_setting('app.org_id', true), '')::uuid"


def upgrade() -> None:
    # Partition names come from the catalog (not user input); quote_ident keeps
    # them safe to interpolate as identifiers.
    partitions = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT quote_ident(c.relname) FROM pg_partition_tree('audit_log'::regclass) t "
                "JOIN pg_class c ON c.oid = t.relid WHERE t.isleaf ORDER BY 1"
            )
        )
        .scalars()
        .all()  # materialise before issuing DDL on the same connection
    )

    for partition in partitions:
        policy = f"{partition}_isolation"
        op.execute(f"ALTER TABLE {partition} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {partition} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS {policy} ON {partition}")
        op.execute(
            f"CREATE POLICY {policy} ON {partition} "
            f"USING ({_TENANT_PREDICATE}) WITH CHECK ({_TENANT_PREDICATE})"
        )


def downgrade() -> None:
    raise NotImplementedError(
        "0002_audit_partition_rls is forward-only: removing partition RLS would "
        "re-expose audit rows across tenants."
    )
