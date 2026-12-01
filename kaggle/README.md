# Kaggle full-stack environment

`notebooks/kaggle_finesse_full_environment.ipynb` turns a Kaggle session into a
calibrated FINESSE development environment. It builds the React workspace, installs
the Python stack, starts the API, optionally starts PostgreSQL/Redis/Qdrant, runs
the test suites and verifies the result.

## Hosted pages

- **Kaggle:** [FINESSE full-stack environment](https://www.kaggle.com/code/sastrava/finesse)
- **Google Colab:** [FINESSE full-stack environment](https://colab.research.google.com/drive/1OpzVdThQHwaRZSJyGg0Xzf0HpKZ58nI-)
- **Repository source:** [`notebooks/kaggle_finesse_full_environment.ipynb`](../notebooks/kaggle_finesse_full_environment.ipynb)

The tracked notebook is generated from `kaggle/build_notebook.py`. The hosted
Colab copy is published separately and must be refreshed after source changes.

## Before you run

Kaggle settings live in the UI and **cannot be toggled from notebook Python**:

| Setting | Required value | Why |
|---|---|---|
| Internet | ON | pip, npm, git, Qdrant/Node downloads |
| Accelerator | GPU T4 x2 or P100 | local LLM/embeddings; quota applies |
| RAM | free ~30 GB (automatic) | reported by preflight; cannot be increased |
| Secrets | optional | API keys and generated-secret overrides |

The preflight cell prints the actual GPU, memory and disk. Set `REQUIRE_GPU = True`
to stop immediately if Kaggle did not attach a GPU.

## Profiles

- `FULL_STACK = True`: attempts `apt install postgresql redis-server`
  and downloads the Qdrant server binary. The API uses `DATABASE_URL`, `REDIS_URL`
  and `QDRANT_URL`. If a required service is unavailable, environment generation
  falls back to local storage and verification skips the unavailable services.
- `FULL_STACK = False` (default): SQLite + embedded Qdrant. Good for fast code
  iteration; it is **not** the multi-service production topology.

Recommended Kaggle Secrets (Add-ons → Secrets): `NVIDIA_API_KEY`, `GROQ_API_KEY`,
`JWT_SECRET`, `CEO_PASSWORD`, `KMS_MASTER_KEY`, `WEBHOOK_SIGNING_SECRET`,
`CLOUDFLARE_TUNNEL_TOKEN`, `FINESSE_REPO_URL`, `FINESSE_BRANCH`. Anything not
supplied is generated randomly and written to `/kaggle/working/FINESSE/.env` with
mode `0600`.

The notebook clones `FINESSE_REPO_URL` / `FINESSE_BRANCH` from the configuration
cell. To use the full-stack fixes in this workspace, push them to a fork and set
those secrets; otherwise upstream `main` is cloned and Dockerfile/migration fixes
may be missing.

The bootstrap CLI handles root-safe PostgreSQL commands, avoids logging
credential-bearing command arguments, and detaches the API, Qdrant, and optional
tunnel processes from notebook cells.

The feature-smoke cell enrolls a fresh TOTP factor on the first run and stores the
seed as `FINESSE_MFA_SECRET` in the mode-0600 `.env` file, so reruns against the
same data directory can authenticate without printing the secret. Start with a
fresh `FINESSE_DATA_DIR` if you want a clean enrollment.
LLM/provider-dependent checks are informational unless `REQUIRE_PROVIDER_FEATURES`
is set to `True` in the configuration cell.

## Public access

Kaggle does not allow inbound TCP. The notebook stays at `http://127.0.0.1:8600`
unless `CLOUDFLARE_TUNNEL_TOKEN` is present and `START_TUNNEL = True`. For a durable
public deployment, use `deploy/virtual_server/` instead — that is the virtual server
that replaces a local Docker setup.

## Files

| Path | Purpose |
|---|---|
| `notebooks/kaggle_finesse_full_environment.ipynb` | Runnable notebook (13 cells) |
| `kaggle/build_notebook.py` | Source-of-truth generator for the notebook |
| `kaggle/bootstrap_kaggle.py` | CLI used by the notebook cells |
| `scripts/verify_full_stack.py` | Endpoint/service/GPU verification report |
| `scripts/feature_smoke.py` | Authenticated login/MFA, RAG, orchestration, sales dry-run, catalog and WebSocket checks |

## What the notebook does not do

- No security scans (`pip-audit`, Trivy, etc.) and no external provider actions.
- No claim that Kaggle is a production host or that GPU time is guaranteed.
- No live email/voice/enrichment/calendar effects — those flags remain off.
