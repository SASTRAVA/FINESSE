# Database migration safety

FINESSE currently applies ordered SQL files from `migrations/` on startup after
checking the PostgreSQL role and forced tenant RLS policies. This is not yet an
Alembic expand/contract framework.

Connector onboarding adds forced tenant-RLS policies for OAuth callback state
and the scheduler's metadata-only queue (`014_connector_oauth_state_rls.sql`
and `015_connector_sync_schedules_rls.sql`). The scheduler queue uses a
dedicated internal tenant context and must not be queried from user-facing
routes; connector credentials and business content remain in each tenant's
own records.

Automation workers add tenant-RLS policies for step-effect records and reviewer
grants, plus a metadata-only worker index (`016_automation_worker_rls.sql`).
The index uses an internal tenant context for opaque tenant/job pointers only;
job payloads, approval state, step outcomes, and audit records stay in the
owning tenant's RLS scope.

Personal Intelligence adds forced tenant-RLS policies for business KPI records,
advisor recommendations, and recommendation outcomes
(`017_personal_intelligence_rls.sql`). All three records are stored and queried
under the authenticated tenant; outcome changes are committed with their
tenant-scoped audit events.

For schema changes that may take locks, use an expand/backfill/switch/contract
sequence: add compatible nullable structures first, backfill in bounded batches,
deploy code that supports both schemas, switch reads/writes, and only remove old
structures in a separately reviewed contract migration. Production destructive
DDL must wait until the Alembic safety checker, lock/statement timeout policy,
and live PostgreSQL validation are available. Do not claim zero downtime from
SQLite or source inspection alone.
