# FINESSE current architecture and production-readiness analysis

**Reviewed:** 2026-12-02  
**Baseline repository snapshot:** `3763a82`; the current worktree also contains uncommitted Phase 1 tenant-isolation changes.
**Scope:** Static review of the current source, deployment configuration, CI, and readiness documentation. The production-contract suite and evidence verifier were run locally. No deployed environment, customer data, provider, or external security-testing target was accessed.

## Executive assessment

FINESSE is a substantial, security-conscious prototype with real foundations for tenant isolation, governed automation, retrieval, and deployment hardening. It is **not yet ready for internet-facing, regulated, or hard-multi-tenant production use**. The baseline review found inconsistent tenant/policy propagation; the active worktree now addresses those paths, while production-topology evidence and user acceptance remain outstanding.

### Active Phase 1 checkpoint

The current worktree implements tenant-scoped conversation memory, metrics, model/embedding egress, and MCP audit handling, plus rejection of authenticated tokens without a valid tenant claim. Focused tenant, audit, Qdrant-filter, MFA, and enterprise tests pass. These changes are still uncommitted and Phase 1 remains **pending the user's confirmation of the test results and commit**. No customer-file onboarding or Phase 2 work has been started.

The strongest parts of the current implementation include PostgreSQL row-level security (RLS) checks, tenant-aware platform storage, sensitivity-filtered RAG, approval-gated tool writes, MFA, short-lived WebSocket tickets, bounded upload validation, generated route-auth inventory, and restrictive container profiles. These source-level controls should not be treated as proof that the deployed topology, data lifecycle, or recovery process is production-safe.

## Current snapshot and verification

| Area | Finding |
| --- | --- |
| HTTP surface | 165 operations in the route-auth inventory; `scripts/export_openapi.py --check` passes. |
| Production contract tests | 15/15 local suites passed with isolated data and synthetic credentials. These are contract checks, not live PostgreSQL, Redis, Qdrant, or provider acceptance tests. |
| Readiness evidence | `scripts/verify_production_gates.py` reports 0/20 gates and pillars passed. `docs/readiness/production_evidence.json` is intentionally absent until reviewers submit evidence. This is an evidence gap, not a claim that every control is absent. |
| CI | Builds the frontend, runs Python tests/eval-smoke/red-team/compliance/contract checks, and runs lint/type/dependency/security checks. It does not start production-like PostgreSQL, Redis, or remote Qdrant services for live multi-service acceptance. |
| Unverified | Live RLS with the deployed app role and pooled tenant switching; Redis/multi-replica behavior; remote Qdrant isolation; backup/restore and rollback; production load/chaos; real-model quality; independent security and privacy review. |

At review start, the worktree already contained uncommitted README and Kaggle/Colab changes from the preceding task. This report updates the README pointer and supersedes the older `PROJECT_REPORT.md`; it does not assess the notebook/bootstrap changes as production controls.

## Architecture at a glance

1. A React 19 operator workspace and legacy browser surfaces call a FastAPI application rooted in `engine/main.py`.
2. Authenticated requests enter direct routes or JARVIS intent routing, then the orchestrator selects permitted agents and bounded workflows.
3. Agents retrieve tenant-, lane-, owner-, and sensitivity-scoped context from the vault/vector store, call a local or hosted model, and may use lane-allowed tools.
4. Tool writes are proposed for approval; actions are dispatched through the MCP registry, while deliverables and selected memory are persisted.
5. Local/test storage can use SQLite. Production storage is designed for PostgreSQL 16+ with transaction-local tenant context and forced RLS. Redis and remote Qdrant are optional in development and required by production Vercel validation.
6. Docker Compose provides hardened server and host-assisted portable profiles. The portable profile is not a bootable operating system or hardware security certification.

## What is working well

- **Tenant-aware persistence:** `engine/db/storage.py` binds the tenant in each PostgreSQL transaction, rejects an application role with `SUPERUSER` or `BYPASSRLS`, applies numbered migrations, and verifies forced RLS/policy coverage for platform and audit tables. The local SQLite path enables WAL and durable commits.
- **RAG and prompt boundaries:** retrieval filters tenant, lane, owner, and sensitivity; retrieved material is treated as untrusted; citation validation removes unknown citation markers. Hosted model calls include secret/PII scrubbing and sensitivity checks.
- **Identity controls:** MFA, recovery codes, session revocation/JWKS support, tenant-bound challenges, and scoped SCIM controls are implemented in source. OIDC/SAML federation and several enterprise identity integrations remain outstanding.
- **Governed tools:** the MCP registry enforces lane allowlists, emergency stop, proposal-only writes by default, taint checks, and action-bound approvals. Sales effects default to dry-run and require explicit configuration/authorization.
- **HTTP and container hygiene:** route authorization is generated and checked in CI. Docker server and portable profiles use non-root users, read-only filesystems, dropped capabilities, and loopback-bound host ports.
- **Production caveats are documented:** the README labels the product as a prototype, explains hosted-model data egress, and distinguishes portable deployment from bootable hardware or certification.

## Prioritized findings

### P1 - Fix before multi-tenant production

1. **Addressed in the active worktree — JARVIS conversation history.** `engine/main.py` now keys `_CONVO` by tenant, subject, role, and lane. A regression test verifies the same subject cannot see another tenant's in-memory conversation.

2. **Addressed in the active worktree — tenant model egress.** JARVIS, reflection, agent, Hermes, lead-generation, and quarantined-extraction calls now carry tenant identity. Hosted embeddings are also tenant-scoped and batch separately by tenant. Missing `cloud_llm_egress_enabled` policy now defaults to disabled; local/hash inference remains available and configured hosted calls fail closed.

3. **Addressed in the active worktree — tenant metrics.** `/api/command/overview`, `/api/status`, and JARVIS status now pass the authenticated tenant to CRM/vector counts. Qdrant and in-memory vector counts apply the same tenant filter.

4. **Addressed in the active worktree — tenant MCP audit.** MCP tool events now use the tenant-keyed hash-chained audit store, record only a hash of arguments, and propagate audit failures. An execution-start record is persisted before a tool runs. `/api/audit` and the platform-audit tally read only the caller's tenant records.

The patch also rejects signed access tokens without a valid `tenant_id` claim and binds Gatekeeper approvals to the authenticated tenant. The changes are not a production signoff: PostgreSQL RLS, remote Qdrant, multi-replica behavior, and live provider policy still require deployment-level verification.

### P2 - Required for enterprise operations

5. **Important runtime state remains process-local.** Voice history, swarm sessions, and the event ring are in-memory. Redis event fan-out is pub/sub, not durable event storage; a worker restart loses local history and multiple replicas may show incomplete session/event state. Define which state must survive restart, then move durable state to the database/queue and validate behavior across at least two workers.

6. **Persistence is a generic record store, not a normalized identity/domain model.** `engine/db/storage.py` stores tenant-keyed JSON records. The security baseline identifies normalized identity schema and a live legacy-user migration as incomplete. This is workable for a prototype but weakens relational integrity, query evolution, and migration guarantees. Establish a schema and tested migration plan for identity/session state before treating this as a mature SaaS data layer.

7. **Document ingestion is bounded but not a durable job pipeline.** The security baseline confirms parser work is bounded/off the event loop, but ingestion is still request/response; durable queue handoff, retry policy, dead-letter handling, and an object-storage vault adapter are not present. Add these before supporting large or business-critical ingestion workloads.

8. **Automated evals are smoke contracts, not model-quality acceptance.** `tests/evals/test_ragas_quality.py` checks the golden dataset's coverage and citation shape and rejects unknown citation IDs; it makes no model/judge call and measures no answer quality. Add a versioned, reproducible evaluation harness with source-grounding, relevance, refusal, and tenant-leakage thresholds before using model output for business-critical decisions.

9. **Load and distributed-service acceptance is not in CI.** `tests/load/k6_finesse_30vu.js` defines a 35-VU, two-minute health/readiness probe, but CI does not run it and it does not exercise authenticated business flows or model/tool work. Add staging tests with realistic database/vector/Redis services, representative workloads, and measurable latency/error/resource budgets.

10. **Frontend quality checks stop at build/typecheck.** `frontend/package.json` has build and typecheck scripts but no automated UI tests. Add tests for authentication/session lifecycle, tenant switching, approvals, accessibility, and failure states; include browser-level smoke coverage in release checks.

11. **Production recovery and release evidence are unproven.** No readiness manifest exists, so all 20 reviewer-evidence checks fail. Backup restoration, migration rollback/forward recovery, key rotation, incident response, and portable-device unplug recovery need owner-approved runbooks and recorded drills.

12. **Distribution governance is incomplete.** No repository license file is present, and `edge-tts` is unpinned in `requirements.txt`. Resolve licensing and pin/lock all runtime dependencies; retain the existing dependency audits and add provenance/signing for release artifacts.

## Development phases and checkpoints

Set calendar dates with the owners; the exit criteria below define when each checkpoint is actually reached.

| Phase | Checkpoint and work | Exit criteria | Target date |
| --- | --- | --- | --- |
| 0. Tenant and egress correctness (active master-roadmap Phase 1) | Review the active worktree fixes for findings 1-4 and the related tenant-claim/embedding gaps. | Focused automated tests pass, the user confirms the checkpoint, and the branch is committed; do not begin onboarding work before then. | TBD |
| 1. Production persistence | Finalize identity/session schema and migrations; validate PostgreSQL RLS using the real non-owner app role; test tenant alternation through the deployed pool; exercise Redis and Qdrant isolation. | Reproducible live-service tests pass against a staging topology matching production; migration and rollback evidence is reviewed. | TBD |
| 2. Durable work and state | Add durable ingestion/jobs, retry/DLQ, durable session/event state, and defined restart semantics. | Worker restart and multi-replica tests show no lost accepted jobs, cross-tenant state, or misleading completion status. | TBD |
| 3. Reliability and operations | Run backup/restore, key rotation, load, graceful-drain, and failure/chaos drills; establish SLOs, alerting, and release rollback. | Approved runbooks are executed successfully; measured load/error/latency stay within agreed budgets. | TBD |
| 4. Product and model quality | Add realistic model evaluations and UI/API end-to-end coverage; validate structured outputs, citations, refusals, accessibility, and user approval flows. | Versioned evaluation thresholds and browser/API acceptance suites pass on the release candidate. | TBD |
| 5. Launch governance | Complete privacy/retention/subprocessor review, authorized independent security testing, dependency provenance, license decision, and all production evidence entries. | Every G/U gate is reviewer-approved with current hashed evidence; signoff is recorded by the responsible owners. | TBD |

## Recommended immediate sequence

1. Complete the active Phase 1 checkpoint: user review/confirmation and commit. Do not start customer-file onboarding or Phase 2 beforehand.
2. Stand up an isolated staging stack and prove real PostgreSQL RLS, Redis, and Qdrant behavior using the production identity and network configuration.
3. Decide and document the persistence boundaries for identity, sessions, events, jobs, audit, and vault data; then implement durable queue/recovery behavior.
4. Measure realistic application workloads and model quality; define operational budgets from the results rather than assuming capacity.
5. Populate the production evidence manifest only after reviewers have approved recorded runs. A passing verifier is evidence bookkeeping, not certification.

## Limits of this review

This is a source/configuration review plus local contract checks, not a penetration test, compliance certification, performance benchmark, legal opinion, or production readiness signoff. It did not contact external providers or deploy/scan systems. Findings should be rechecked after implementation and against the actual staging topology.
