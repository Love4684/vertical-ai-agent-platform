"""provision audit_log monthly partitions ahead of time (+ move DEFAULT rows)

Revision ID: 0003_audit_partitions_ahead
Revises: 0002_audit_partition_rls
Create Date: 2026-12-01

Why: 0001 created a fixed window of monthly partitions (2026-09..2026-11) plus a
DEFAULT catch-all, and nothing ever created the next month. From 2026-12-01 every
audit row landed in ``audit_log_default``; once any December row sits there,
``CREATE TABLE ... PARTITION OF audit_log FOR VALUES ...`` for December fails
("updated partition constraint for default partition would be violated").

What:
* ``ensure_audit_log_partitions(months_ahead)`` — idempotent SQL function that
  guarantees a partition for the current UTC month and the next ``months_ahead``
  months. For each missing month it:
    1. creates a standalone table shaped like ``audit_log``;
    2. enables + FORCEs RLS and adds the tenant policy (same as 0002), so the
       partition is never readable across tenants, not even for an instant;
    3. moves that month's rows out of ``audit_log_default`` one tenant at a time
       (``app.org_id`` set per org, so FORCE RLS stays in effect throughout —
       nothing is disabled or bypassed);
    4. ``ATTACH``es it. Postgres re-validates DEFAULT during ATTACH with an
       internal scan that RLS does not filter, so if any row were left behind the
       ATTACH fails and the whole transaction rolls back — rows cannot be lost or
       duplicated silently.
  Serialised with a transaction-scoped advisory lock, so concurrent callers
  (several API instances starting at once) are safe.
* upgrade() calls it for the current month + 3 ahead. The API calls it again at
  startup and once a day (``vsa_api.platform.db.partitions``), so the window
  keeps rolling forward.

Downgrade (to 0002): every partition this revision (or the function) created is
detached, its rows are moved back through the parent into ``audit_log_default``
(per tenant, RLS in force), the now-empty table is verified empty and dropped,
and the function is dropped. Row count is preserved; 0001's partitions are not
touched.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_audit_partitions_ahead"
down_revision: str | None = "0002_audit_partition_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Months beyond the current one to provision at migration time (startup keeps rolling).
_MONTHS_AHEAD = 3

# Partitions created by 0001; downgrade leaves these alone.
_BASELINE_PARTITIONS = frozenset(
    {"audit_log_2026_09", "audit_log_2026_10", "audit_log_2026_11", "audit_log_default"}
)

_ENSURE_FUNCTION = r"""
CREATE OR REPLACE FUNCTION ensure_audit_log_partitions(months_ahead integer DEFAULT 3)
RETURNS integer
LANGUAGE plpgsql
SET search_path = public, pg_temp
AS $fn$
DECLARE
    base_month  timestamp := date_trunc('month', now() AT TIME ZONE 'UTC');
    month_start timestamp;
    lo          timestamptz;
    hi          timestamptz;
    part        text;
    prev_org    text := current_setting('app.org_id', true);
    tenant      uuid;
    created     integer := 0;
BEGIN
    IF months_ahead IS NULL OR months_ahead < 0 OR months_ahead > 24 THEN
        RAISE EXCEPTION 'months_ahead must be between 0 and 24 (got %)', months_ahead;
    END IF;

    -- One provisioner at a time (several API instances may start together).
    PERFORM pg_advisory_xact_lock(hashtext('vsa.audit_log_partitions'));

    FOR i IN 0..months_ahead LOOP
        month_start := base_month + make_interval(months => i);
        lo := month_start AT TIME ZONE 'UTC';
        hi := (month_start + interval '1 month') AT TIME ZONE 'UTC';
        part := 'audit_log_' || to_char(month_start, 'YYYY_MM');

        IF to_regclass(format('public.%I', part)) IS NOT NULL THEN
            IF NOT EXISTS (
                SELECT 1 FROM pg_inherits
                WHERE inhrelid = to_regclass(format('public.%I', part))
                  AND inhparent = 'audit_log'::regclass
            ) THEN
                RAISE EXCEPTION 'table % exists but is not a partition of audit_log', part;
            END IF;
            CONTINUE;
        END IF;

        -- 1-2. Standalone table, tenant-isolated before it holds any row.
        EXECUTE format('CREATE TABLE %I (LIKE audit_log INCLUDING DEFAULTS)', part);
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', part);
        EXECUTE format('ALTER TABLE %I FORCE ROW LEVEL SECURITY', part);
        EXECUTE format(
            'CREATE POLICY %I ON %I '
            'USING (org_id = NULLIF(current_setting(''app.org_id'', true), '''')::uuid) '
            'WITH CHECK (org_id = NULLIF(current_setting(''app.org_id'', true), '''')::uuid)',
            part || '_isolation', part
        );

        -- 3. Move this month's DEFAULT rows, one tenant at a time (RLS stays forced).
        --    audit_log.org_id is NOT NULL REFERENCES org(id), so this covers every row.
        FOR tenant IN SELECT id FROM org LOOP
            PERFORM set_config('app.org_id', tenant::text, true);
            EXECUTE format(
                'WITH moved AS ('
                '  DELETE FROM audit_log_default'
                '  WHERE created_at >= $1 AND created_at < $2 RETURNING *'
                ') INSERT INTO %I SELECT * FROM moved',
                part
            ) USING lo, hi;
        END LOOP;
        PERFORM set_config('app.org_id', coalesce(prev_org, ''), true);

        -- 4. Attach. Fails (and rolls everything back) if DEFAULT still holds a row
        --    in [lo, hi); clones the parent's PK, index and FK onto the partition.
        EXECUTE format(
            'ALTER TABLE audit_log ATTACH PARTITION %I FOR VALUES FROM (%L) TO (%L)',
            part, lo, hi
        );
        created := created + 1;
    END LOOP;

    RETURN created;
END
$fn$
"""

# Fold one detached partition back into the parent (rows route to DEFAULT), per tenant.
_FOLD_BACK = r"""
DO $fold$
DECLARE
    prev_org text := current_setting('app.org_id', true);
    tenant   uuid;
    leftover bigint;
BEGIN
    FOR tenant IN SELECT id FROM org LOOP
        PERFORM set_config('app.org_id', tenant::text, true);
        WITH moved AS (DELETE FROM {part} RETURNING *)
        INSERT INTO audit_log SELECT * FROM moved;
    END LOOP;
    PERFORM set_config('app.org_id', coalesce(prev_org, ''), true);

    -- The table is detached and about to be dropped: let its owner see every row
    -- so emptiness is checked for real, and refuse to drop anything non-empty.
    ALTER TABLE {part} NO FORCE ROW LEVEL SECURITY;
    SELECT count(*) INTO leftover FROM {part};
    IF leftover <> 0 THEN
        RAISE EXCEPTION '% still holds % rows; refusing to drop', '{part}', leftover;
    END IF;
END
$fold$
"""


def upgrade() -> None:
    op.execute(_ENSURE_FUNCTION)
    op.execute(sa.text("SELECT ensure_audit_log_partitions(:n)").bindparams(n=_MONTHS_AHEAD))


def downgrade() -> None:
    # Names come from the catalog (not user input); quote_ident keeps them safe.
    partitions = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT c.relname, quote_ident(c.relname) "
                "FROM pg_partition_tree('audit_log'::regclass) t "
                "JOIN pg_class c ON c.oid = t.relid WHERE t.isleaf ORDER BY 1"
            )
        )
        .all()  # materialise before issuing DDL on the same connection
    )
    for name, quoted in partitions:
        if name in _BASELINE_PARTITIONS:
            continue
        op.execute(f"ALTER TABLE audit_log DETACH PARTITION {quoted}")
        op.execute(_FOLD_BACK.replace("{part}", quoted))
        op.execute(f"DROP TABLE {quoted}")
    op.execute("DROP FUNCTION IF EXISTS ensure_audit_log_partitions(integer)")
