-- Preserve existing jobs while removing the old tenant boundary.
--
-- Apply once to a database created before the per-user auth change:
--
--   docker compose -f deploy/small/docker-compose.yml exec -T postgres \
--     psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
--     < deploy/small/migrations/0001_drop_tenant_id.sql
--
-- Fresh deployments do not need this file: the runtime schema already creates
-- jobs without tenant_id. Old job payload JSON is still readable because
-- Job.from_dict ignores unknown fields.

BEGIN;

DROP INDEX IF EXISTS jobs_tenant_created_idx;
ALTER TABLE jobs DROP COLUMN IF EXISTS tenant_id;
CREATE INDEX IF NOT EXISTS jobs_user_created_idx
    ON jobs (user_id, created_at, id);

COMMIT;
