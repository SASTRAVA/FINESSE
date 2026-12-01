# FINESSE by SASTRAVA

**A local-first AI workspace and business-automation platform, designed toward an "AI HQ in a Box."**

FINESSE brings together role-aware AI agents, tenant- and lane-scoped retrieval-augmented generation (RAG), a FastAPI service, and a React operator workspace. It supports hosted inference as well as local model deployments, and includes a host-assisted portable SSD profile for offline-capable use.

> **Status:** prototype / development software. It is not yet hardened or
> load-tested for internet-facing or regulated production use. See
> [docs/PROJECT_ANALYSIS.md](docs/PROJECT_ANALYSIS.md) for the current
> architecture, production-readiness findings, and development checkpoints.
> See [DEPLOY_TO_VERCEL.md](DEPLOY_TO_VERCEL.md) for the deployment setup and
> [docs/FINESSE_REQUIREMENTS.md](docs/FINESSE_REQUIREMENTS.md) for the PRD-to-code map.
> See [ATLAS.md](ATLAS.md) for the prompt-by-prompt construction status and
> [docs/SECURITY_AUDIT_BASELINE.md](docs/SECURITY_AUDIT_BASELINE.md) for the
> security review boundary and unresolved production checks.
> The implementation-aligned API contract is in [PRD.md](PRD.md). See
> [DEPLOY_TO_VERCEL.md](DEPLOY_TO_VERCEL.md) for Vercel settings and release checks.
> [docs/FRONTEND_PAGES_REPORT.md](docs/FRONTEND_PAGES_REPORT.md) for the full
> frontend screen inventory, route behavior, architecture, and deployment finding.

## Product direction

- **Local-first business context:** Index an authorized Obsidian Markdown vault and retrieve permitted context through Qdrant. Local embeddings are available; hosted model requests may still transmit prompts and retrieved context to the configured provider.
- **Read-only business connectors:** Tenant-scoped Google Drive and SharePoint OAuth, incremental sync, provider ACL checks, source-linked citations, and connector-specific purge are documented in [docs/CONNECTOR_ONBOARDING.md](docs/CONNECTOR_ONBOARDING.md). Connector onboarding remains an opt-in prototype feature.
- **Manifest-driven automation workers:** Active, tenant-pinned automation packs can run manually, on a daily/weekly UTC cadence, or after successful connector syncs. Durable retries, dead-letter visibility, write approval gates, per-step idempotency, and SASTRAVA reviewer-grant limitations are documented in [docs/AUTOMATION_WORKERS.md](docs/AUTOMATION_WORKERS.md).
- **Evidence-grounded personal intelligence:** Tenant KPIs and profile goals combine with live-ACL-checked synced Drive/SharePoint evidence to produce structured, prioritized recommendations. Exact KPI/file citations are validated before storage; recommendation outcomes are tenant-audited. See [docs/PERSONAL_INTELLIGENCE.md](docs/PERSONAL_INTELLIGENCE.md).
- **Production operations:** `/health` and `/ready` separate liveness from database, worker, license, and aggregate connector readiness. Optional tenant-admin HTTPS worker-failure alerts use encrypted tenant configuration and bounded retries; see [docs/OBSERVABILITY_ALERTING.md](docs/OBSERVABILITY_ALERTING.md).
- **Governed automation:** Keep external write actions behind explicit Gatekeeper approval. Sales workflows use synthetic data by default, and live integrations require separate configuration and authorization.
- **Consulting workflows:** Organize SASTRAVA's six service lines around Listen, Shape, and Deliver, with outputs presented as reviewable plans rather than guaranteed outcomes.
- **Portable deployment:** Run a local, loopback-only server from a portable SSD with Docker Compose. This is a host-assisted container deployment, not a bootable operating system; see [deploy/PORTABLE_SSD.md](deploy/PORTABLE_SSD.md).

## Live notebook environments

- **Kaggle:** [FINESSE full-stack environment](https://www.kaggle.com/code/sastrava/finesse)
- **Google Colab:** [FINESSE full-stack environment](https://colab.research.google.com/drive/1OpzVdThQHwaRZSJyGg0Xzf0HpKZ58nI-)
- **Source notebook:** [`notebooks/kaggle_finesse_full_environment.ipynb`](notebooks/kaggle_finesse_full_environment.ipynb)

The tracked notebook is generated from `kaggle/build_notebook.py`; the hosted
Colab copy must be refreshed separately when notebook source changes. In Kaggle,
enable Internet and a GPU accelerator in Settings. In Colab, select a GPU runtime
in **Runtime → Change runtime type**. GPU availability and RAM quotas are
controlled by the host, not by the notebook. See [`kaggle/README.md`](kaggle/README.md)
for settings and secrets, and [`deploy/virtual_server/README.md`](deploy/virtual_server/README.md)
for the durable public-service deployment.

## What it does

- Accepts human directives and selects one or more permitted agents.
- Retrieves relevant, lane-scoped notes from an Obsidian Markdown vault and
  shared memory.
- Calls hosted NVIDIA NIM (or an optional local OpenAI-compatible server) to
  plan, reason, use read tools, and produce a deliverable.
- Stores vectors in local Qdrant and writes deliverables and selected memory
  back to the configured vault.
- Provides a FastAPI API, a JARVIS-style browser interface, a typed React
  operator workspace, and a live event stream.
- Keeps external write tools behind an explicit approval step.
- Provides SASTRAVA service catalogs, six lane-scoped consulting specialists,
  public website/GitHub knowledge sync, and Listen → Shape → Deliver workflows.

The normal runtime does **not** train model weights. Its "learning" is RAG:
it stores selected text in the vector database for later retrieval. Separate
QLoRA scripts and a notebook provide an optional, manually operated training
workflow; they are not automatically run or deployed by the app.

## Safe-platform foundations

The enterprise additions are deliberately foundations, not a claim of a
production SaaS deployment. Signed JWTs carry a `tenant_id`; new users default
to the `default` tenant unless an authorized administrator assigns another
tenant. Tenant identity is propagated through RAG, orchestration, memory,
sessions, Hub queues, CRM views, and platform records. Tenant-specific
deliverables are written under a tenant-scoped vault directory. Global vault,
audit, and event-stream routes remain restricted to the default tenant rather
than returning cross-tenant data.

The conjunction engine selects review-only workflow plans and explicitly
reports that it performed no external side effects. `engine/db/storage.py`
provides tenant-keyed SQLite JSON persistence in local and test environments.
With PostgreSQL 16+, startup applies pending migrations, checks that the app
role cannot bypass RLS, and verifies all tenant tables have forced RLS
policies. Append-only audit events and heads have separate tenant RLS policies.
`ENVIRONMENT=production` refuses SQLite and `/tmp` fallback.
`REDIS_URL` enables shared login throttling, atomic Gatekeeper nonces, and
event-stream fan-out. Remote Qdrant uses `QDRANT_URL` and optional
`QDRANT_API_KEY`; production does not silently fall back to in-memory vectors
when the configured cluster is unavailable. Some session, account, and runtime
state remains file-backed or process-local.

Native Qdrant dense + BM25 RRF/DBSF can be enabled with
`QDRANT_HYBRID_ENABLED=true` against a remote Qdrant 1.15.3+ deployment. It
requires a fresh named-vector collection; the app refuses to reinterpret an
existing unnamed-vector collection. `QDRANT_FUSION` selects `RRF` (default) or
`DBSF`. A live Qdrant endpoint was not available for this repository audit.

Operator WebSocket connections use short-lived, single-use tickets and an
Origin allowlist instead of putting bearer tokens in WebSocket URLs. Uploads
are checked for expected file signatures and bounded archive expansion before
they are persisted. Tenant-scoped retrieval combines dense and lexical ranks
and returns citation references. L3/L4 password sign-ins require TOTP MFA;
tenants can require MFA for every role, with Argon2id recovery codes. These
controls have automated regression coverage; they do not replace a production
security assessment. SCIM directory provisioning is implemented behind scoped
tenant tokens; OIDC/SAML federation remains unimplemented.

Sales lead generation uses deterministic synthetic records while
`SALES_DRY_RUN=true` (the default). Email and voice adapters, enrichment, and
calendar synchronization are opt-in; live effects require separate enable
flags, tenant consent/suppression checks, and explicit user authorization.
Provider credentials can be encrypted at rest with `KMS_MASTER_KEY`. Calendar
invites can be produced locally as RFC 5545 ICS without syncing externally.
Security tooling creates authorized review plans and does not run scanners;
the security worker only advances plans to human review. Repository catalog
seeds are marked discovered/source-inventory-only, not certified.

Authenticated human-confirmed pattern learning is available at
`POST /api/v1/memory/patterns`. The route requires an explicit
`human_confirmed=true`, stores the authenticated tenant/owner/lane scope, and
does not accept a taint override.

## SASTRAVA consulting workflows

The consulting layer organizes work around six public service lines:
strategy and incubation, AI and automation, software delivery, cybersecurity,
digital growth, and digital learning. Workflow responses separate discovery
(`Listen`), a bounded approach (`Shape`), and a reviewable plan (`Deliver`);
they distinguish evidence from assumptions and do not promise outcomes.

After authentication, the UI offers consulting entry points from the main
dashboard and executive command page. The API also exposes:

- `GET /api/sastrava/catalog` — public services, pillars, playbooks, and
  sanitized source catalogs.
- `POST /api/sastrava/intake` — lane-checked service-line intake and planning.
- `POST /api/sastrava/security-scope` — security scoping; requires a security
  permission and an explicit authorization attestation. It does not execute
  tests or scans.
- `POST /api/sastrava/learning-plan` — audience-led learning plan generation.

The CRM tags leads with validated service-line identifiers. Outreach remains
human-approved.

Sync public knowledge into the sanitized, tracked catalog and local RAG store:

```powershell
python scripts/sync_sastrava_site.py
python scripts/sync_sastrava_github.py
```

The website sync is constrained to `sastrava.com` and its sitemap (with a
small fallback URL list). The GitHub sync reads only repositories explicitly
marked public under the SASTRAVA account, excludes `FINESSE`, and stores only
sanitized repository summaries rather than cloning source code. Both syncs
redact credentials, contact details, and local paths before writing tracked
catalog files. Add `--no-index` to refresh the files without changing vectors.
The bundled playbooks are indexed with `lane=general` and `sensitivity=public`;
indexing does not copy these resources into the private vault.

## How a request flows

1. A user signs in and submits a typed or spoken request.
2. JARVIS can classify the request, or the API can send it directly to the
   orchestrator.
3. The planner chooses from the requester's permitted agent lanes. Agents
   retrieve lane-specific and explicitly shared context.
4. Agents call the configured language model and, where enabled, lane-allowed
   tools. Results are combined into a deliverable.
5. The app writes the deliverable to the local Obsidian vault and may store a
   short shared-memory entry for later retrieval.

Hosted-model requests can include the user's prompt and retrieved context.
Review provider retention and data-processing terms before using confidential
information. Local embeddings do not make hosted LLM calls private; configure
a local LLM endpoint if data must stay on your machine.

## Requirements

- Windows, macOS, or Linux
- Python 3.11 or 3.12
- A language-model API key for real hosted inference (optional for offline
  stub mode)
- Internet access the first time the local embedding model is downloaded

`requirements.txt` is the lean serverless dependency set. The local quick start
uses `requirements-local.txt`, which adds FastEmbed for local CPU embeddings and
the optional Uvicorn standard extras. Vercel uses the lightweight hash
embedding backend to keep its function bundle within the platform size limit.

## Portable SSD server

The repository includes a Docker Compose profile for running FINESSE as a
loopback-only local server with SQLite, embedded Qdrant, and local Ollama
models stored under `portable-runtime/`. It also includes a guarded stop and
SQLite backup helper at `scripts/portable_safe_stop.py`, required offline
Ed25519 license validation bound to a tenant's exact reviewed automation-pack
pin, signed image updates with health-check rollback, encrypted tenant backup
and restore, and host-encryption preflight checks. This setup is a
host-assisted portable server: it is not a bootable OS, does not relocate
Docker's image layers or host logs onto the SSD, and cannot attest vendor
hardware encryption, physical unlock, or safe-eject guarantees by itself. See
[deploy/PORTABLE_SSD.md](deploy/PORTABLE_SSD.md) and
[docs/PORTABLE_LICENSE.md](docs/PORTABLE_LICENSE.md) for setup and operational
limits.

## Quick start (Windows PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-local.txt
Copy-Item .env.example .env
```

Edit `.env` locally:

1. Set a randomly generated `JWT_SECRET` (at least 32 characters).
2. Set a strong `CEO_PASSWORD` (at least 12 characters).
3. Set `CEO_EMAIL` to the account you will use.
4. Optionally set `NVIDIA_API_KEY` for hosted NIM inference. Without it, the
   application runs in offline stub mode.
5. Keep `HOST=127.0.0.1` unless you have deliberately configured a secure
   reverse proxy and firewall. The default `CORS_ORIGINS` allowlist is limited
   to local development origins.
   For production behind TLS termination, set `TRUSTED_PROXY_IPS` to the
   proxy's exact IP addresses. Forwarded client/protocol headers are ignored
   unless the immediate peer is allowlisted. `ALLOW_UNENCRYPTED_PUBLIC_BIND`
   defaults to `false`; only set it to `true` as a conscious deployment
   override.
6. Leave `ALLOW_CONFIDENTIAL_EXTERNAL_EGRESS=false`. Confidential or restricted
   prompts require `LOCAL_LLM_BASE_URL`; FINESSE blocks the request before any
   hosted LLM call if a local endpoint is unavailable. Hosted embeddings use a
   deterministic offline hash backend for confidential/restricted text. TTS
   requests default to confidential sensitivity and hosted speech is blocked at
   confidential/restricted levels unless explicitly allowed.
7. Keep `REDACT_PII_ON_EXTERNAL_LLM=true` to mask emails and phone numbers in
   provider-bound messages, embeddings, and cloud TTS. Recognized API keys and
   bearer tokens are always redacted before external-provider requests.

   `SALES_DRY_RUN=true` keeps legacy and enterprise lead generation on synthetic
   records. Leave `SALES_LIVE_OUTREACH_ENABLED=false`; enabling it does not
   configure a delivery provider, but it is reserved for explicitly reviewed
   future adapters. Configure `REDIS_URL` for shared login-throttle, Gatekeeper,
   and event-stream state across workers; without Redis, local/test mode is
   process-local.

Requests and ingestion endpoints that accept data can include a `sensitivity`
value (`public`, `internal`, `confidential`, or `restricted`); omitted values
default to `internal`. Treat this label as a security boundary and classify
uploaded material conservatively.

For production, set `FINESSE_ENV=production` and provide a non-placeholder
`JWT_SECRET` (at least 32 characters) and `CEO_PASSWORD` (at least 12
characters). Startup fails if either value is missing, too short, or matches a
known placeholder. Set `HOST`, `PORT`, and `CORS_ORIGINS` explicitly for the
deployment; do not bind publicly without TLS, a trusted reverse proxy, and
firewall controls.
Persistent runtime state defaults to `./data`; `FINESSE_DATA_DIR` can relocate
it when the deployment needs a separate protected storage volume.

Generate a JWT secret:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

Index your own Markdown vault (optional; do not index material you are not
authorized to process):

```powershell
python run.py --index
```

Audit old Qdrant points that lack valid lane/sensitivity metadata without
modifying them:

```powershell
python run.py --index --audit-only
```

Purge only those legacy points before indexing the vault again:

```powershell
python run.py --index --purge-legacy
```

The indexer flags are mutually exclusive. `--audit-only` reports a count and
exits; `--purge-legacy` removes the flagged points, then proceeds with indexing.
Indexing also adds the bundled SASTRAVA playbooks and any generated public
catalogs to RAG; those sources are tagged `general` and `public`.

Start FINESSE:

```powershell
python run.py
```

Open `http://127.0.0.1:8600`; use `/workspace/` for the React workspace, `/`
and `/command` for the standalone dashboards. Node is only needed when changing
the frontend source:

```powershell
cd frontend
npm ci
npm run build
```

The built workspace is served by FastAPI and the standalone HTML dashboards
link to it. Its typed React/Vite source lives in `frontend/`.

## Deploy to Vercel (Live Website Quickstart)

Vercel serves the React workspace and FastAPI backend from the same project and
website origin. The root [vercel.json](vercel.json) builds the React assets,
keeps legacy redirects, and applies security headers; Vercel's FastAPI framework
loads `app.py`, which exports the application implemented in `engine/main.py`.

1. Import `SASTRAVA/FINESSE` into Vercel, keep Root Directory at `.`, and set
   Framework Preset to **FastAPI**. Keep the build command in `vercel.json`; do
   not set a static output directory. Vercel CLI 48.1.8 or newer is required
   for local `vercel dev`.
2. Leave `VITE_API_BASE_URL` and `VITE_WS_BASE_URL` blank for this same-origin
   deployment. The browser sends API and WebSocket requests to the FastAPI app
   served by the same Vercel project. Configure these public values only when
   the backend is intentionally hosted on a different origin.
3. Configure `CEO_EMAIL`, `CEO_PASSWORD`, `JWT_SECRET`, `KMS_MASTER_KEY`,
   `DATABASE_URL`, `REDIS_URL`, `QDRANT_URL`, model providers, and `CORS_ORIGINS`
   in Vercel's **Production** environment. Keep secrets out of Git; `VITE_*`
   values are public browser configuration. PostgreSQL, Redis, and Qdrant must
   be separately provisioned and reachable by the Vercel function.

Validate with `npm run build` in `frontend/`, then verify `/api/health`,
`/api/v1/platform/runtime`, and the authenticated API paths through the website
origin. Legacy `/dashboard`, `/command`, `/jarvis`, and `/voice` URLs redirect
to workspace routes.

The Vercel client is a single React workspace: its five sections are in-app
tabs, not separate pages selected by the URL. The standalone FastAPI dashboard
pages remain part of local/server deployments and are not included in Vercel's
static React output. See the [frontend pages report](docs/FRONTEND_PAGES_REPORT.md)
for the complete screen and route inventory.

Vercel function storage is ephemeral. The application reports setup-required
until its production database, Redis, Qdrant, encryption key, and authentication
settings are configured; do not treat a successful build as a ready backend.

Local vault content, uploads, user records,
vector data, audit logs, and credentials are intentionally excluded from this
public source repository. Point `VAULT_PATH` at a vault you control; do not
publish that vault.

### Opt-in providers

Every provider defaults to sandbox/local behavior. Live email requires
`SALES_DRY_RUN=false`, `SALES_LIVE_OUTREACH_ENABLED=true`, and
`EMAIL_LIVE_ENABLED=true`, an approved draft/campaign, current
`email_campaign` or `email_marketing` consent, and a non-suppressed contact.
Select `EMAIL_PROVIDER=smtp` with STARTTLS settings or `webhook` with an
HTTPS public endpoint. Calls additionally require `VOICE_LIVE_ENABLED=true`,
an explicit parsed call command, written `voice_call` consent, a verified
eligible contact, a fixed approved disclosure script, a single-use
Gatekeeper approval, and allowed calling hours. Twilio is the only live voice
adapter. Do not use synthetic sandbox leads for live outreach.
For Twilio, set `VOICE_WEBHOOK_URL` to the public HTTPS
`/api/v1/webhooks/providers/voice` endpoint. Status callbacks validate
`X-Twilio-Signature` against that exact URL and the tenant's Twilio auth token.
Calls include a signed tenant/contact-scoped Gather callback at
`/api/v1/webhooks/providers/voice/opt-out`; saying "stop" (or pressing 9)
records a tenant-scoped suppression entry. The callback handlers store status
and opt-out metadata only, not speech transcripts.

Enrichment is disabled unless `SALES_ENRICHMENT_ENABLED=true`; it sends only a
consented company's domain to the configured HTTPS endpoint. Calendar is local
by default (`CALENDAR_PROVIDER=local`); ICS creation does not contact a
provider. External calendar webhooks additionally require
`CALENDAR_SYNC_ENABLED=true`, explicit sync confirmation, recorded calendar
consent, HTTPS, and an idempotency key. Generic JSON callbacks must include a
valid `X-Finesse-Signature: sha256=<hex>` HMAC-SHA256 signature; Twilio form
callbacks use `X-Twilio-Signature` validation instead. Email and voice opt-outs
create a tenant-scoped suppression record; raw webhook transcripts/content
are not stored. Non-default tenants must configure their own encrypted
provider signing keys and Twilio auth token; `WEBHOOK_SIGNING_SECRET` is only
a fallback for generic callbacks from the `default` tenant.

For per-tenant credentials, use the CEO/COO-only provider-secret API; a
random, independently managed `KMS_MASTER_KEY` (at least 32 bytes) is required
for AES-GCM envelope encryption. Keep the master key outside the database and
back it up separately. Global environment credentials remain an optional
operator-managed fallback.

### PostgreSQL, Redis, and rootless deployment

SQLite remains the local default. To use PostgreSQL, set `DATABASE_URL` to a
`postgres://` or `postgresql://` connection and apply
`migrations/001_multi_tenant_rls.sql` after the tenant tables exist. Every
storage operation binds its trusted tenant ID in the transaction using
parameterized `set_config('app.current_tenant_id', ..., true)`; deploy with a
database role that is not a superuser and does not have `BYPASSRLS`. Use Redis
via `REDIS_URL` for shared login throttling across API workers.

The rootless Compose deployment and operations runbook are in
[`deploy/README.md`](deploy/README.md). It uses read-only root filesystems,
dropped Linux capabilities, and `no-new-privileges`. Set a random
`POSTGRES_PASSWORD`, production auth secrets, and the exact TLS proxy IP in
`TRUSTED_PROXY_IPS`; production startup rejects a non-loopback bind without a
trusted proxy or explicit override. Provider live flags remain off in Compose.
The security worker only marks authorized plans for operator review.

For a single-host, SSD-backed local server profile with local Ollama and an
offline runtime network, see [`deploy/PORTABLE_SSD.md`](deploy/PORTABLE_SSD.md).

## Useful commands

```powershell
python run.py --index       # index Markdown files in the configured vault
python run.py --seed        # create demo users with one-time random passwords
python run.py --reweave     # rebuild Obsidian links
python run.py --manifest    # regenerate the vault manifest
python -m pytest tests/ -v
```

The seed command prints each new demo password once; it is intended only for
local testing, not production accounts.

## Run FINESSE from a portable SSD

The portable Docker profile keeps FINESSE data, the vault, and local Ollama
models in `portable-runtime/` on the drive. It publishes the API only on
`127.0.0.1` and blocks container network egress during normal operation. The
host must have Docker Engine and the Compose plugin installed and running; this
is a local container server, not a bootable OS.

Copy `.env.portable.example` to `.env.portable`, then fill in its required
values. Generate separate `JWT_SECRET` and `KMS_MASTER_KEY` values with:

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

While connected to the internet, build the app, fetch the Ollama image, and
download the model to the SSD. These provisioning commands start Ollama only;
the FINESSE API stays stopped:

```powershell
docker compose --env-file .env.portable -f deploy/compose.portable.yaml build api
docker compose --env-file .env.portable -f deploy/compose.portable.yaml pull ollama
docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml up -d ollama
docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml exec ollama ollama pull llama3.2:3b
docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml down
```

Then start the server from the repository root:

```powershell
docker compose --env-file .env.portable -f deploy/compose.portable.yaml config --quiet
docker compose --env-file .env.portable -f deploy/compose.portable.yaml up --no-build -d
Invoke-RestMethod http://127.0.0.1:8600/health
```

Stop the containers and wait for them to exit before unplugging the drive:

```powershell
docker compose --env-file .env.portable -f deploy/compose.portable.yaml down
```

For model/image transfer, backup, port changes, and the full PRD-to-repository
implementation report, see [`deploy/PORTABLE_SSD.md`](deploy/PORTABLE_SSD.md).
Docker Engine still stores image layers and host logs on the host computer.

## Main components

Explore the repository with these generated views:

- [Interactive architecture diagram](https://gitdiagram.com/sastrava/finesse)
- [AI-readable repository digest](https://gitingest.com/sastrava/finesse)

| Path | Purpose |
| --- | --- |
| `engine/main.py` | FastAPI endpoints, authentication, uploads, WebSocket |
| `engine/auth/` | JWTs, password hashing, role and permission definitions |
| `engine/agents/` | Agent prompts, registry, execution |
| `engine/orchestra/` | Planning, concurrent agent runs, synthesis, event bus, memory |
| `engine/db/storage.py` | Tenant-keyed SQLite/PostgreSQL JSON records and transaction helpers |
| `engine/db/migrations.py` | Startup migration ledger and PostgreSQL role/RLS verification |
| `engine/telemetry.py` | Optional OTLP tracing for HTTP, conjunction, and job spans |
| `engine/db/tenant_secrets.py` | Per-tenant AES-GCM encrypted provider credentials |
| `engine/sales/providers.py` | Opt-in email, voice, enrichment, calendar, and webhook adapters |
| `engine/orchestra/langgraph_conjunction.py` | Deterministic review-only workflow planning |
| `engine/sales/` | Synthetic sandbox sales flows, drafts, scoring, and tenant APIs |
| `engine/rag/` | Embeddings, vector storage, retrieval, ingestion |
| `engine/llm/` | Hosted/local model routing, retries, cache and concurrency bounds |
| `engine/mcp/` | Lane-aware tools and approval gate for write tools |
| `engine/prompt_guard.py` | Untrusted-content wrapping and injection-pattern detection |
| `engine/knowledge/` | Sanitized public catalogs, SASTRAVA service lines, and playbooks |
| `engine/sastrava/` | Consulting workflow construction and service-line routing |
| `engine/web/` | Standalone dashboards and built React operator workspace |
| `frontend/` | Typed React 19 / TypeScript / Vite workspace source |
| `deploy/` | Rootless Compose, container image, and operational runbook |
| `scripts/` | Vault indexing, public-source sync, and local demo-user utilities |
| `training/` | Optional dataset export and QLoRA workflows |
| `voice/` | Optional standalone voice client |

## Security and privacy

- Never commit `.env`, local vaults, user data, CRM exports, training examples,
  or runtime databases.
- `.gitignore` excludes local data and the workspace's private vault folders.
- The server defaults to loopback binding. Do not expose it directly to the
  internet.
- Uploaded files are limited to 10 MiB and stored under random temporary names.
- RAG chunks are indexed with `lane` and `sensitivity` metadata. Retrieval
  applies the authenticated role's lane/clearance, defaults to least privilege
  when context is missing, and rejects legacy chunks lacking required metadata.
  Re-index existing vault data with `python run.py --index` after upgrading.
- Conversation memory and swarm sessions are scoped to the authenticated
  identity and role/lane. Executive-only memory remains inaccessible to
  non-executives; private memory is not written into the shared vault note.
- Retrieved material is delimited as `<untrusted_content>` data. Prompt
  override/fake-tool patterns are flagged, external tool results taint the
  execution context, and tainted MCP writes require a short-lived,
  action-bound signed Gatekeeper approval.
- Hosted LLM, embedding, and TTS egress share credential/PII scrubbing.
  Confidential/restricted chat and embedding requests stay local by default;
  cloud TTS is blocked unless confidential egress is explicitly enabled.
- Login endpoints track failed attempts by both client IP and normalized
  account. `X-Forwarded-For` and `X-Forwarded-Proto` are trusted only from
  `TRUSTED_PROXY_IPS`. Authenticated password rotation is available at
  `POST /api/auth/change-password`; it requires the current password and a
  new password of at least 12 characters. Rate-limit state is process-local
  only when `REDIS_URL` is unset; configure Redis for multi-worker deployments.
- Production startup rejects non-loopback binds unless a trusted TLS proxy IP
  is configured or `ALLOW_UNENCRYPTED_PUBLIC_BIND=true` is explicitly set.
  HSTS is added only for direct HTTPS requests or verified proxy HTTPS.
- Executive-only endpoints and the global event stream require executive
  authorization.
- Review the remaining open deployment, retention, TLS, multi-worker, and
  evaluation concerns in [PROJECT_REPORT.md](PROJECT_REPORT.md) before
  production use. Configure sensitivity correctly when ingesting content; do
  not downgrade confidential data to make hosted inference available.

## Production readiness and verification

The implementation-aligned product/API contract is in [PRD.md](PRD.md).
Deployment variables, GitHub-to-Vercel setup, migration requirements and smoke
checks are documented in [DEPLOY_TO_VERCEL.md](DEPLOY_TO_VERCEL.md). Production
requires provisioned PostgreSQL 16, Redis 7 and a reachable Qdrant service;
local success does not provision or verify those external services.

Run the automated checks with:

```bash
python -m pytest tests/ -v
python finesse_e2e_production_tests.py
cd frontend && npm ci && npm run build
```

CI also runs Ruff, focused mypy checks, `pip-audit`, and Trivy. OpenTelemetry is
optional; install `requirements-observability.txt` and set `OTEL_ENABLED=true`
plus `OTEL_EXPORTER_OTLP_ENDPOINT` to export spans.

## License

No license has been added. Until the owner chooses one, the repository is
publicly viewable but reuse and redistribution are not granted by an open-source
license.
