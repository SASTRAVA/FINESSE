# FINESSE full-environment validation record

This records what was actually verified locally while creating the Kaggle notebook
and virtual-server profile. It is not a claim that Kaggle or a VPS was provisioned:
no Kaggle account/session, domain, provider credentials, or server access were
available.

## Hosted notebook pages

- Kaggle: <https://www.kaggle.com/code/sastrava/finesse>
- Google Colab: <https://colab.research.google.com/drive/140GacKX2nNmCW0H_2x1YOKyoJkLWBrhS>

These links were provided by the repository owner. Execution results inside those
hosted sessions were not independently verified here.

## Local environment used

- Windows, Python 3.14.6
- NVIDIA GeForce RTX 5050 Laptop GPU, 8151 MiB (detected by `nvidia-smi`)
- 15.61 GiB system RAM reported by `psutil` (this is the local workstation, not Kaggle)
- Synthetic CI-style secrets only; no real provider keys were used

## Checks run and results

| Check | Command | Result |
|---|---|---|
| Focused route inventory regression | `python -m unittest ...test_suite_01_runtime_route_inventory -v` | OK |
| Production contract suites | `python finesse_e2e_production_tests.py` | 15/15 OK |
| Unit/integration tests | `python -m pytest tests/ -q` | 188 passed, 9 subtests passed |
| Route-auth inventory | `python scripts/export_openapi.py --check` | verified |
| Python syntax | `python -m compileall -q engine api app.py run.py finesse_e2e_production_tests.py scripts tests training voice kaggle` | OK |
| Shell syntax | `bash -n deploy/virtual_server/setup.sh` | OK |
| Compose config | `docker compose --env-file .env -f deploy/compose.yaml -f deploy/compose.full.yaml -f deploy/compose.virtual_server.yaml config --quiet` | OK |
| Live API verification | `python scripts/verify_full_stack.py --skip-services` against `run.py` | 9/9 OK |
| Authenticated feature smoke | `python scripts/feature_smoke.py` against `run.py` | 21/21 OK |
| Feature smoke rerun | same data dir with saved `FINESSE_MFA_SECRET` | 20/20 OK (no re-enrollment check) |
| Notebook JSON | `python kaggle/build_notebook.py` then `json.load(...)` | 14 cells generated |

The live API verification confirmed `/health`, `/readyz`, `/api/health`,
`/api/v1/platform/runtime` (`setup_ready=True`), `/workspace/`, and GPU detection.

The authenticated smoke confirmed CEO login + TOTP MFA enrollment/verification,
`/api/me`, `/api/status`, RAG text injection and scoped `vault_search` retrieval,
consulting services/catalog, swarm and DLQ views, sandbox lead generation,
campaign create/approve, email and voice dry-run starts, conjunction orchestration,
consulting intake, and an origin-checked WebSocket ticket handshake.

The first smoke run exposed a real RAG retrieval bug: `engine/rag/store.py` called
the removed `AsyncQdrantClient.search` API. It now uses `query_points` (with a
legacy fallback), and the focused Qdrant/RAG tests plus the full smoke pass.

A first parallel pytest run produced three `OSError: [WinError 50]` subprocess
errors in `tests/test_vercel_deployment.py`. Re-running pytest alone produced a
clean 188/188 pass, indicating Windows console-handle contention during parallel
shell calls rather than a product regression. The final post-fix sequential pass
was green for pytest, production contracts, route inventory and compileall.

## Fixes applied to the working tree

- `finesse_e2e_production_tests.py`: route count now derives from the route-auth
  inventory JSON structure instead of a stale hard-coded `164`.
- `deploy/Dockerfile`: copies `migrations/` and `scripts/` into the runtime image
  and pins UID/GID `10001` to match Compose.
- `deploy/compose.full.yaml`: adds Qdrant `v1.15.4` and switches API/worker to server mode.
- `deploy/compose.virtual_server.yaml`: adds containerized Caddy on a fixed Compose
  address so the API trusts exactly one proxy.
- `deploy/virtual_server/setup.sh`: local-source copy path, generated secrets,
  full-stack Compose startup, in-network verification, HTTPS setup.
- `engine/rag/store.py`: use `query_points` for non-hybrid vector search so
  retrieval works with the pinned `qdrant-client==1.19.1`.
- `scripts/feature_smoke.py`: authenticated end-to-end feature checks, including
  TOTP MFA and repeat-run secret persistence.
- `kaggle/bootstrap_kaggle.py`, `kaggle/build_notebook.py`, notebook and READMEs:
  clone-before-bootstrap ordering, GPU/RAM preflight, service bootstrap, env
  generation, and the feature-smoke cell.

## Not verified here

- Actual Kaggle RAM/GPU quota or notebook execution (requires your Kaggle session).
- VPS provisioning, DNS, TLS certificate issuance, or public HTTPS access.
- PostgreSQL/Redis/Qdrant multi-service startup on a Linux host (requires Docker on a VM).
- Live local-LLM inference, hosted provider APIs, email/voice/sales effects.
- Security scanners (`pip-audit`, Trivy, `npm audit`) and external penetration tests:
  intentionally not run without explicit scope and authorization.
