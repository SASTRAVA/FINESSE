# FINESSE — Full-Scale Static Analysis

Repository: `SASTRAVA/FINESSE` · Local HEAD: `66643a2` (2026-11-24) · Analysis date: 2026-11-29
Scope: read-only static review of the full repository, plus local, non-network verification commands.
No files in the repository were modified except the creation of this report. No security scanners,
external providers, or live deployments were contacted.

> **Superseded:** This analysis covers HEAD `66643a2`, not the current checkout. Use
> [docs/PROJECT_ANALYSIS.md](docs/PROJECT_ANALYSIS.md) for current findings and checkpoints.

---

## 1. Executive verdict

FINESSE is a large, security-conscious **prototype / development platform**, not a production-ready
multi-tenant SaaS. Its design is materially safer than a typical FastAPI application: PostgreSQL RLS is
built into storage, production refuses SQLite, MFA/recovery flows are replay-resistant, RAG is
tenant/sensitivity filtered, provider effects are dry-run by default, and a generated route-auth
inventory is enforced in CI. The gaps are now mostly about **consistency, operational correctness, and
depth of verification**, not a total absence of controls.

**Ship/blockers found in this review:**

1. `finesse_e2e_production_tests.py:44` hardcodes `164` route bindings, but HEAD registers `165`; the
   production-contract suite fails 1/15 locally under exact CI env values. CI is red at HEAD unless an
   unobserved environment difference removes a route.
2. Two high-severity security inconsistencies: JARVIS conversation memory lacks `tenant_id`
   (`engine/main.py:758-766`), and the tenant cloud-egress kill switch is bypassed on JARVIS/reflection
   paths (`engine/llm/provider.py:452-497`).
3. The production Docker image omits `migrations/`, so PostgreSQL startup RLS verification cannot work
   (`deploy/Dockerfile:13-15`, `engine/db/migrations.py:8`, `engine/db/storage.py:106-109`).
4. Compose overrides the image user to UID 10001 although the image chowns `/app` to a different user
   (`deploy/Dockerfile:16-18`, `deploy/compose.yaml:29,59`, `deploy/compose.portable.yaml:53`).

**Positive evidence:** 188 pytest cases passed locally (plus 9 subtests), Python compilation is clean,
and the route-auth inventory drift check passes.

---

## 2. Repository shape and history

| Metric | Value |
|---|---:|
| Files (excluding `.git`) | 305 |
| Total size | ~2.9 MB |
| Python files / lines | 179 files, ~17,700 lines |
| TypeScript/TSX/JS | 2 TSX + 3 TS source files (~545 lines); ~4,800 lines built JS assets |
| Markdown / SQL / YAML | ~45 MD, 12 SQL, ~19 YAML |
| HTTP operations in route inventory | 165 (24 explicitly public) |
| WebSockets | 2 (`/ws`, `/hubapi/gatekeeper/stream`) |
| Commits | 24, all on `main`, 2026-10-17 → 2026-11-24 |
| Authors | 2 (25 commits under one personal email, 4 under SASTRAVA) |
| Additions / deletions | ~36,700 / ~1,350 lines — overwhelmingly greenfield accumulation |

History is burst-driven: the initial public-release commit added ~13.4k lines, then large batches of
"productionization" landed on 2026-11-23/24 (6.7k and 3.0k lines). Very little code has been deleted or
refactored, which explains stale docs, hardcoded counts, duplicated helpers, and several unfinished
paths. The project currently has no license.

---

## 3. Architecture

### 3.1 Composition and deployment

- `app.py` and `api/index.py` both export `engine.main:app`; `run.py:44-59` starts
  `uvicorn.run("engine.main:app", workers=1)` after config validation.
- The same ASGI app serves local and Vercel. On Vercel, `vercel.json` builds the React app and FastAPI
  serves `/` plus `/api/*` from the same origin; locally `/` is the legacy JARVIS page.
- `engine/main.py` (1,637 lines) is the composition root and also holds middleware, auth dependencies,
  request models, many routes, WebSocket handling, static mounts, and telemetry setup.
- `engine/sales/router_v1.py` (1,224 lines) is the second hotspot.

### 3.2 Request flow

1. Middleware applies login throttling, security headers, metrics, and Vercel path normalization
   (`engine/main.py:95-127`).
2. Dependencies decode JWTs, enforce MFA policy, and resolve role/tier/permissions
   (`engine/main.py:168-213`, `engine/auth/security.py:248-264`, `engine/auth/rbac.py:43-146`).
3. `/api/directive` calls `orchestrator.run_directive` (`engine/orchestra/orchestrator.py:50-167`):
   conjunction plan → session → planner → bounded swarm → synthesis → tenant-scoped persistence →
   memory → event bus.
4. Each agent retrieves lane/sensitivity/ACL-filtered context, wraps it as untrusted, calls the LLM with
   egress/budget/concurrency controls, optionally invokes lane-allowed tools, verifies citations, and
   returns a typed result (`engine/agents/base.py:56-172`).
5. Writes are human-gated; tainted writes require a short-lived, action-bound, single-use Gatekeeper
   approval (`engine/mcp/base.py:82-134`, `engine/auth/security.py:267-337`).
6. Deliverables and selected memory are written to tenant-scoped storage/vault paths.

### 3.3 Data model pattern

The recurring pattern is `tenant_id + sub + role + lane + sensitivity + ACL` carried in `User`, JWT claims,
`AgentSpec`, `Tool`, `Event`, `Session`, `CitationRecord`, `CacheScope`, and vector payloads. This is a
good isolation foundation but makes correctness dependent on every service propagating all dimensions
consistently — which is exactly where the two High findings occur.

---

## 4. Verification actually performed

| Command | Result |
|---|---|
| `python -m compileall -q engine api app.py run.py ...` | OK |
| `python -m pytest tests/ -q` (CI-style env, isolated data dir) | **188 passed**, 9 subtests, 7 warnings in 24.8 s |
| `python finesse_e2e_production_tests.py` (exact CI env values) | **14/15 passed**; failure: `AssertionError: 165 != 164` at `finesse_e2e_production_tests.py:44` |
| `python scripts/export_openapi.py --check` | `route-auth inventory verified` (165 HTTP + 2 WS) |
| `ruff`, `mypy`, `pip-audit`, `npm run build` | Not run: tools unavailable locally; AGENTS.md also prohibits executing security scans |

Notable warnings: deprecated `@app.on_event` startup/shutdown (`engine/main.py:366,441`), local Qdrant
payload-index no-op, pytest/anyio deprecation notices on Python 3.14. Local verification used Python
3.14.6; CI pins 3.12, but the route-count failure is structural and not version-dependent.

---

## 5. Strengths (verified in code)

- **Storage/RLS:** production refuses SQLite (`engine/db/storage.py:55-62`), requires PostgreSQL 16+ and
  rejects `SUPERUSER`/`BYPASSRLS` (`engine/db/migrations.py:11-23`); every transaction binds
  `app.current_tenant_id` (`engine/db/storage.py:142-161`); startup verifies RLS/FORCE RLS/policies for
  52 platform+audit tables (`:51-81`). SQLite local mode uses WAL, `synchronous=FULL`, foreign keys.
- **Auth/MFA:** pinned HS256/EdDSA decode plus session revocation (`engine/auth/security.py:248-264`);
  EdDSA/JWKS enforces issuer/audience/required claims (`engine/security/jwks_manager.py:127-151`);
  TOTP has one-step window and replay protection (`engine/security/mfa.py:20-49,138-198`); recovery codes
  are Argon2-hashed and single-use; MFA challenges are tenant-bound and five-minute.
- **RAG isolation:** vector upsert requires tenant/lane/sensitivity/ACL normalization
  (`engine/rag/store.py:164-195`); search filters tenant/sensitivity/active/ACL and retriever
  post-filters tenant/clearance/owner (`engine/rag/retriever.py:51-117`); snippets are wrapped as
  untrusted and unknown citation markers removed (`:127-154`).
- **Egress governance:** local backend preferred for heavy roles, confidential/restricted blocked from
  hosted providers unless explicitly allowed, outbound secret/PII scrubbing
  (`engine/llm/provider.py:52-84,151-175`), six-dimensional cache isolation with no restricted caching
  (`engine/llm/semantic_cache.py:9-56`).
- **Human gates:** emergency stop, lane gating, tainted-write blocking, proposal-only writes, audited
  dispatch (`engine/mcp/base.py:82-134`); macros are deterministic and tenant/owner-bound (`:140-183`).
- **Uploads/WebSockets/webhooks:** bounded size/archive/PDF/text validation with UUID filenames
  (`engine/rag/upload_validator.py:8-86`, `engine/main.py:678-705`); 60-second tenant-bound single-use
  WS tickets with exact Origin allowlist (`engine/security/ws_tickets.py:10-43`, `engine/main.py:1260-1276`);
  canonical HMAC/Twilio signature verification and tenant-scoped opt-outs
  (`engine/sales/providers.py:29-67`, `engine/sales/router_v1.py:904-1044`).
- **Route inventory:** generated from live OpenAPI with written reasons for every public operation;
  `--check` is blocking in CI (`scripts/export_openapi.py:15-90`, `.github/workflows/ci.yml:55-56`).
- **Frontend/deploy baseline:** strict TypeScript React 19 SPA with no heavy runtime libs; token in
  tab-scoped `sessionStorage`; same-origin Vercel API; non-root, read-only, capability-dropped Compose
  profiles; loopback/internal-only portable profile.
- **Tests:** 203 total cases (188 in `tests/`, 15 production contracts) with strong negative-path
  coverage for tenant scoping, approval binding, egress blocking, auth/MFA, uploads, and deployment
  configuration.

---

## 6. Prioritized findings

### P0 — blocking / high severity

| # | Finding | Evidence |
|---|---|---|
| P0-1 | Production contract suite fails at HEAD: hardcoded 164 bindings vs 165 actual. | `finesse_e2e_production_tests.py:28-44`; reproduced under exact CI env |
| P0-2 | JARVIS conversation memory key omits `tenant_id`; same subject in two tenants shares rolling history. | `engine/main.py:758-766,781-787`; `engine/jarvis_brain.py:90-103` |
| P0-3 | Tenant cloud-LLM egress kill switch bypassed: `jarvis_say` has no tenant and directly selects Groq/NIM for public/internal; `reflect` omits tenant. | `engine/llm/provider.py:151-175` vs `:452-497`; `engine/agents/base.py:134-140` |
| P0-4 | Docker production image omits `migrations/`, so PostgreSQL startup cannot apply policies/verify RLS. | `deploy/Dockerfile:13-15`; `engine/db/migrations.py:8`; `engine/db/storage.py:106-109` |
| P0-5 | Compose `user: "10001:10001"` conflicts with image user/chown; mounted data/vault may be unwritable. | `deploy/Dockerfile:16-18`; `deploy/compose.yaml:29,59`; `deploy/compose.portable.yaml:53` |

### P1 — material correctness/security gaps

| # | Finding | Evidence |
|---|---|---|
| P1-1 | Gatekeeper auto-mint uses default tenant while dispatch uses caller tenant; direct writes can be self-approved with `approve=true` instead of an independent approver. | `engine/main.py:1086-1099`; `engine/auth/security.py:267-337`; `engine/mcp/base.py:96-106` |
| P1-2 | `/api/command/overview` leaks default-tenant CRM stats and global vector count to any tier-3 user. | `engine/main.py:1397-1409`; `engine/crm/leads.py:111-114`; `engine/rag/store.py:358-362` |
| P1-3 | Vercel startup can skip security validation/storage init while `/health` says "online"; only `/readyz` is accurate. | `engine/main.py:378-385,1424-1438,1451-1476` |
| P1-4 | `UserStore` falls back to local `users.json` whenever `DATABASE_URL` is not PostgreSQL, even in production-like configs. | `engine/auth/users.py:54-80,224` |
| P1-5 | Login/MFA throttling is process-local unless Redis is set; non-Vercel production does not require Redis. | `engine/auth/security.py:19-145`; `engine/config.py:339-350,407-410` |
| P1-6 | MCP audit writes to a shared local JSONL without tenant or hash chaining, swallows errors, and is readable by default-tenant auditors. | `engine/mcp/base.py:17,125-134`; `engine/main.py:1384-1394` |
| P1-7 | Privacy/compliance endpoints (consent, suppression, compliance check) are authenticated but lack role checks; evidence is a free-form string. | `engine/sales/router_v1.py:1089-1101,1201-1211`; `engine/sales/models.py:64-68` |
| P1-8 | Provider idempotency is reserved before credential lookup/send; failed sends leave `delivery_reserved`. | `engine/sales/providers.py:131-170`; `engine/sales/router_v1.py:621-637` |
| P1-9 | Sync I/O in async paths (bcrypt, storage, Redis budgets, file audit, uploads) can block the event loop; global DB `RLock` is a throughput bottleneck. | `engine/main.py:451-475,678-705,1384-1394`; `engine/llm/provider.py:198-233,274-323`; `engine/mcp/base.py:125-134` |
| P1-10 | Process-local state (throttles, budgets, breakers, cache, emergency stop, sessions, event ring) diverges across workers; local launcher forces `workers=1` but Vercel does not. | `run.py:59`; `engine/safety_state.py:1-12`; `engine/orchestra/events.py:36-110`; `engine/llm/*` |
| P1-11 | `/docs`, `/redoc`, `/openapi.json` are public and absent from the route-auth inventory; Vercel/FastAPI emit conflicting HSTS max-ages; CSP breaks `/innovation` CDN assets. | `engine/main.py:73,157-164`; `vercel.json:18,22`; `engine/web/innovation.html:3-4,68` |
| P1-12 | Workspace has no token refresh/revocation on logout, no loading/error semantics, no URL/tab state, and no browser tests; WS helper is unused. | `frontend/src/workspace.tsx:33,86-110,198-205`; `frontend/src/api/client.ts:9-17` |
| P1-13 | Documentation drift: PRD says 134 routes / 101 tests / React 18; ATLAS/ADR/handoffs still describe static-only Vercel; security baseline lists implemented JWKS/revocation/KMS as missing; broken `../SECURITY.md` link. | `PRD.md:12,41,207-208`; `ATLAS.md:32`; `docs/SECURITY_AUDIT_BASELINE.md:22`; `docs/FINESSE_REQUIREMENTS.md:34` |

### P2 — cleanup / hardening

- `engine/main.py` and `engine/sales/router_v1.py` should be decomposed into domain routers plus a service layer; `hub_api.py:124-141` imports `login_throttle` from `main`, creating circular coupling.
- Migrate `@app.on_event` to lifespan; close storage/Redis clients and cancel background tasks cleanly (`engine/main.py:366,441`).
- Wire or remove dormant helpers: `engine/llm/budget_guard.py:90` module global, `resilient_router.eligible_pool()` (`:59-66`), `manifest_guard` (`engine/mcp/manifest_guard.py:15-43`).
- Event bus drops events on full queues and churns Redis clients per publish (`engine/orchestra/events.py:44-104`); use durable streams and long-lived clients.
- Swarm converts all non-egress agent errors into `[agent error: ...]` text (`engine/orchestra/swarm.py:24-36`); add structured `ok/error_type` to `AgentResult`.
- HS256 tokens lack issuer/audience/purpose separation and reuse `JWT_SECRET` with Gatekeeper and unsubscribe tokens (`engine/auth/security.py:248-264,290-295`, `engine/sales/router_v1.py:815-819`).
- Prompt-guard log says "content omitted" although content is returned wrapped (`engine/prompt_guard.py:28-36`).
- Public-source sanitization is regex best-effort; a street address remains in `engine/knowledge/site_pages.json:63,68`; GitHub sync follows redirects without the site sync's DNS/IP checks (`scripts/sync_sastrava_github.py:43-56`).
- FRIDAY defaults `auto_start_backend = True` in code while example config says false (`voice/friday.py:78`, `voice/config.example.json:27`), logs transcripts (`voice/friday.py:332`), and uses online Edge TTS without server-side scrubbing (`:271-278`).
- Training export has no PII/secret redaction and per-lane data is thin (`training/export_dataset.py:9-14,165-166`, `training/README.md:19-34`).
- Reconcile two service taxonomies (`engine/sales/services_catalog.py:4-64` vs `engine/knowledge/sastrava.py:27-46`); note that `SALES_DRY_RUN=false` makes legacy CRM use web search + LLM extraction without `SALES_LIVE_OUTREACH_ENABLED` (`engine/crm/leadgen.py:59-112`).
- Pin `edge-tts` in `requirements.txt:45`; add Vercel/Node/Python version pins; verify committed React bundle in CI; vendor or rebuild the provenance-free `/hub` bundle (`engine/web/hub/assets/index-CxYDz1Hc.js`).
- Add a coverage gate, Playwright/Vitest, live staging smoke tests for PostgreSQL/RLS, Redis, and Qdrant, and an actual model-quality eval (current `tests/evals/` checks shape only).

---

## 7. Subsystem map

| Subsystem | Status / role |
|---|---|
| `engine/main.py`, `auth/`, `orchestra/`, `agents/` | Working modular-monolith core; strong controls, high coupling, process-local state |
| `engine/rag/` | Tenant/sensitivity/ACL-filtered retrieval; local Qdrant fallback in dev; hybrid search needs Qdrant ≥1.15.3 and was not live-tested |
| `engine/llm/` | Provider routing, budgets, cache, circuit breakers; tenant threading incomplete on JARVIS/reflection |
| `engine/mcp/` | Lane-gated tools with human approval; audit path not tenant-scoped |
| `engine/sales/` | Sandbox-first CRM/outreach with layered opt-in gates; no built-in path to live-verified leads |
| `engine/sastrava/`, `engine/knowledge/` | Six consulting service lines, sanitized public catalogs, review-only workflows; redaction is best-effort |
| `engine/security/`, `engine/audit/`, `migrations/` | JWKS/MFA/SCIM/KMS/hash-chained audit/RLS are implemented; not live-validated |
| `frontend/` | Strict React 19 SPA, five in-app tabs, sign-in/MFA; no tests, no URL state, no live WS |
| `deploy/`, `vercel.json`, `api/` | Same-origin Vercel ASGI plus rootless/portable Compose; two P0 container defects found |
| `training/`, `voice/`, `scripts/` | Optional manual workflows; data governance and credential storage need care |

---

## 8. Production readiness assessment

| Dimension | Assessment |
|---|---|
| Code-level security foundations | Strong for a prototype |
| Multi-tenant isolation | **Not complete** until P0-2/P0-3/P1-1/P1-2/P1-6 fixed |
| Hosted-egress governance | **Not complete** until tenant threading fixed |
| Container deployment | **Broken** until migrations and UID issues fixed |
| CI health | **Red at HEAD** due to stale route count |
| Live-service correctness | Unverified (no real PostgreSQL/Redis/Qdrant tests) |
| Model quality | Unverified (no judge/factuality eval) |
| Load / scalability | Unverified; process-local state and global DB lock are concerns |
| Browser UX | Unverified; no frontend tests |
| Compliance / certification | Not claimed; runbooks and gate reports explicitly await owner evidence |

**Recommendation:** treat this as a promising but unfinished platform. Fix the five P0 items first, then
add live staging smoke tests before any multi-tenant or internet-facing deployment. Do not describe the
portable SSD profile, production-gate verifier, or audit baseline as certifications.

---

## 9. Suggested roadmap

**Immediate (days):** update route count assertion (or derive it); add `tenant_id` to `_CONVO`; thread
tenant through `jarvis_say`/`reflect`; copy `migrations/` into Docker image and align Compose UID; add
role checks to consent/suppression/compliance routes; route MCP audit through tenant hash-chained audit.

**Near term (weeks):** require shared Redis/PostgreSQL fail-closed in all production modes; fix
Gatekeeper tenant/approver separation; tenant-scope `/api/command/overview`; make health endpoints
reflect degraded config; migrate to lifespan and offload sync I/O; disable/protect API docs and fix
inventory coverage; add frontend tests and logout revocation.

**Later:** decompose large routers; durable event stream; structured agent failure results; generated
typed API SDK; live Postgres/Redis/Qdrant staging suites; RAGAS/factuality evaluation; load and chaos
tests; documentation regeneration; license selection.
