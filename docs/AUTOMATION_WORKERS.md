# Automation workers

Automation jobs are loaded from a tenant's active, version-pinned
`AutomationPackManifest`. The worker revalidates the active manifest and its
content hash before every run; job payloads contain only pack/automation
references and trigger metadata, never executable code or replacement steps.
Every capability is dispatched through the existing tenant-aware MCP registry.

## Triggers and worker process

- `manual`: `POST /api/v1/automations/{pack_id}/{automation_id}/run` with a
  unique, caller-stable `Idempotency-Key` header
- `daily` and `weekly`: run every 24 or 168 hours in UTC, starting one interval
  after pack activation.
- `connector_event`: queue after a successful Drive or SharePoint delta sync
  for the same tenant. A metadata-only outbox pointer is persisted before the
  sync cursor advances. The event identity is derived from the connector's
  delta cursor so a repeated sync notification is idempotent and recoverable
  after a worker interruption.

The API starts an in-process worker outside Vercel. Deployments that run the
worker separately can use `python -m engine.orchestra.worker`; database leases
prevent two workers from claiming the same run. The durable worker index holds
only tenant/job pointers under an internal RLS tenant. Job records, effect
records, approval grants, and audit events remain under the owning tenant.

## Retries and side effects

Jobs use a tenant-bound deterministic idempotency key and atomic insertion.
Transient read-only failures retry with exponential delays (5 seconds, then
doubling, capped at one hour); after the configured retry limit, the job is
`dead_letter`. Dead-letter and `needs_reconciliation` jobs are visible through
`GET /api/v1/jobs/dlq`.

Every step has a durable effect key. Tools that accept an idempotency key
receive it. If a write-capability call has an uncertain outcome, the effect is
not automatically retried: the job moves to `needs_reconciliation` so an
operator can verify the provider state. This avoids duplicate side effects
when a provider does not offer a reliable idempotency API or a worker exits
after the provider acted but before the result was stored.

## Human approval

Automations marked `approval_required: true` are persisted as
`PENDING_APPROVAL` before execution. Tenant CEO, Administrator, or `admin`
accounts can inspect pending runs, then approve or reject them through
`GET /api/v1/automations/runs/pending-approval`,
`POST /api/v1/jobs/{job_id}/approve`, and
`POST /api/v1/jobs/{job_id}/reject`. Approval/rejection state changes and
tenant reviewer IDs are written atomically to the tenant's hash-chained audit
log. A write capability cannot run until approval is recorded.

Tenant CEO/admin accounts may opt in a SASTRAVA staff ID through
`POST /api/v1/automations/sastrava-reviewer-grants` and revoke it through
`DELETE /api/v1/automations/sastrava-reviewer-grants/{staff_id}`. These grants
are tenant-scoped and audited, but are **not usable yet**: FINESSE has no
trusted SASTRAVA staff identity provider. Staff approval attempts therefore
fail closed until a separately configured OIDC integration validates issuer,
audience, and staff subject claims. Tenant grants do not grant manifest-edit,
tenant-data, or general API access.

## Operations and verification

Apply migrations through the normal startup migration runner, including
`016_automation_worker_rls.sql`. For local verification, use the focused
automation worker and job tests, then run the OpenAPI route-auth inventory
check. Production PostgreSQL leases/RLS and provider-specific idempotency
still require live integration validation before production use.
