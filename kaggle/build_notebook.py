"""Generate the Kaggle notebook from source cells (kept in Git for review)."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "notebooks" / "kaggle_finesse_full_environment.ipynb"


def md(text: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": text.strip().splitlines(keepends=True)}


def code(text: str) -> dict:
    return {"cell_type": "code", "execution_count": None, "metadata": {},
            "outputs": [], "source": text.strip().splitlines(keepends=True)}


cells = [
    md("""
# FINESSE — Full-Stack Kaggle Environment

This notebook clones `SASTRAVA/FINESSE`, installs the Python and React toolchains,
starts PostgreSQL, Redis and Qdrant when possible, builds the operator workspace,
starts the FastAPI backend, runs the test suites, and verifies the environment.

## Hosted pages

- **Kaggle:** [FINESSE full-stack environment](https://www.kaggle.com/code/sastrava/finesse)
- **Google Colab:** [FINESSE full-stack environment](https://colab.research.google.com/drive/1OpzVdThQHwaRZSJyGg0Xzf0HpKZ58nI-)

## Required Kaggle settings (UI, before running)

1. **Internet: ON** — Settings → Internet. Required for pip/npm/git downloads.
2. **Accelerator: GPU T4 x2 or P100** — Settings → Accelerator. Kaggle GPU access is
   quota-based and not guaranteed; the preflight cell reports the actual device.
3. **RAM** — Kaggle free sessions provide roughly 30 GB system RAM. The notebook
   reports the real cgroup/`MemTotal` value. It cannot increase this quota.
4. Optional: add Kaggle Secrets for `NVIDIA_API_KEY`, `GROQ_API_KEY`, `JWT_SECRET`,
   `CEO_PASSWORD`, `KMS_MASTER_KEY`, `CLOUDFLARE_TUNNEL_TOKEN`, etc.

## Limits to understand

- Kaggle does **not** expose arbitrary inbound ports. The stack is loopback-only
  unless you add a Cloudflare Tunnel token (cell near the end).
- Sessions are ephemeral. For a durable, internet-facing deployment use the
  virtual-server profile in `deploy/virtual_server/`.
- No security scanners or external provider actions are run by this notebook.

Set `FULL_STACK = True` in the configuration cell to attempt PostgreSQL + Redis +
Qdrant. The default is `False`, which uses SQLite + embedded Qdrant without
installing system services.

The clone cell uses `REPO_URL` and `BRANCH` from the configuration cell. If you
need the Dockerfile/migration/proxy fixes present in this workspace, push them to
a fork and set `FINESSE_REPO_URL`/`FINESSE_BRANCH` as Kaggle Secrets (or edit the
cell). Otherwise it clones upstream `main`.
"""),
    code("""
# Configuration — edit this cell only.
import os

FULL_STACK = False         # True: attempt Postgres + Redis + Qdrant server
REQUIRE_GPU = True         # fail preflight if no CUDA device is attached
START_TUNNEL = False       # requires CLOUDFLARE_TUNNEL_TOKEN Kaggle secret
REQUIRE_PROVIDER_FEATURES = False  # make LLM/provider smoke checks fatal

# Point at a fork/branch if you pushed the full-stack fixes from this workspace.
REPO_URL = os.getenv('FINESSE_REPO_URL', 'https://github.com/SASTRAVA/FINESSE.git')
BRANCH = os.getenv('FINESSE_BRANCH', 'main')
"""),
    code("""
# Clone first: the bootstrap CLI lives inside the repository.
import subprocess
from pathlib import Path

if not (Path('FINESSE') / 'engine' / 'main.py').exists():
    subprocess.run(['git', 'clone', '--depth', '1', '--branch', BRANCH,
                    REPO_URL, 'FINESSE'], check=True)
else:
    print('Existing FINESSE checkout found; leaving it untouched.')

!python FINESSE/kaggle/bootstrap_kaggle.py preflight{' --require-gpu' if REQUIRE_GPU else ''}
"""),
    md("""
**No GPU?** Stop here and enable the GPU accelerator in Kaggle Settings, then
restart the session. CPU mode still runs the application, but the local LLM and
embeddings will be much slower, and hosted inference needs an API key.
"""),
    code("""
!python FINESSE/kaggle/bootstrap_kaggle.py install
!python FINESSE/kaggle/bootstrap_kaggle.py frontend
"""),
    code("""
# Start shared services. If FULL_STACK is False this is skipped and the app uses
# SQLite + embedded Qdrant. Service status is printed as JSON.
if FULL_STACK:
    !python FINESSE/kaggle/bootstrap_kaggle.py services --full-stack
else:
    print('Local fallback mode: SQLite + embedded Qdrant')
"""),
    code("""
# Generate .env from Kaggle secrets / random values. The file is chmod 600.
!python FINESSE/kaggle/bootstrap_kaggle.py env{' --full-stack' if FULL_STACK else ''}

# Show the non-secret login identity. The password is in FINESSE/.env; do not paste it into outputs.
from pathlib import Path
for line in Path('FINESSE/.env').read_text(encoding='utf-8').splitlines():
    if line.startswith('CEO_EMAIL='):
        print(line)
print('CEO_PASSWORD was generated and stored in FINESSE/.env (keep it private).')
"""),
    code("""
# Start FastAPI at http://127.0.0.1:8600
!python FINESSE/kaggle/bootstrap_kaggle.py api-start
"""),
    code("""
# Run the same suites CI uses. This may take a minute.
!python FINESSE/kaggle/bootstrap_kaggle.py tests
"""),
    code("""
# Verify HTTP routes (and services when FULL_STACK is True).
!python FINESSE/kaggle/bootstrap_kaggle.py verify{' --skip-services' if not FULL_STACK else ''}
"""),
    code("""
# Authenticated feature smoke: login/MFA, RAG ingest+search, orchestration,
# sales dry-run, catalog, consulting intake and WebSocket ticket flow.
!python FINESSE/kaggle/bootstrap_kaggle.py smoke{' --require-provider-features' if REQUIRE_PROVIDER_FEATURES else ''}
"""),
    code("""
# Optional public URL through Cloudflare Tunnel. Requires a pre-created tunnel token.
if START_TUNNEL:
    !python FINESSE/kaggle/bootstrap_kaggle.py tunnel
else:
    print('Kaggle stays loopback-only. Use deploy/virtual_server/ for a durable public deployment.')
"""),
    md("""
## What to open

- React operator workspace: `http://127.0.0.1:8600/workspace/`
- API docs: `http://127.0.0.1:8600/docs`
- Health: `http://127.0.0.1:8600/readyz`
- Classic dashboards: `/`, `/dashboard`, `/command`, `/jarvis`, `/voice`

Sign in with `CEO_EMAIL` from above and the password stored in `FINESSE/.env`.
All live sales/email/voice effects remain dry-run/off by default.

When finished, stop the API with the cell below. Kaggle kills processes at session end.
"""),
    code("""
!python FINESSE/kaggle/bootstrap_kaggle.py api-stop
"""),
]

notebook = {
    "cells": cells,
    "metadata": {
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python", "version": "3.11"},
        "kaggle": {"accelerator": "nvidiaTeslaT4x2", "internet": True},
    },
    "nbformat": 4,
    "nbformat_minor": 5,
}

TARGET.parent.mkdir(parents=True, exist_ok=True)
TARGET.write_text(json.dumps(notebook, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
print(f"wrote {TARGET} ({len(cells)} cells)")
