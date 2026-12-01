# Virtual server profile — durable full-stack FINESSE

This profile is for a real VPS/VM with Docker Engine and a public domain. It is the
answer to the Kaggle/local limitation: Kaggle is excellent for GPU experiments and
ephemeral verification, but it cannot host durable inbound services. This profile
runs the **same** FastAPI app, React workspace, PostgreSQL, Redis and Qdrant behind
a TLS reverse proxy.

> No Docker-in-Docker or local desktop container is required on your machine. The
> virtual server is the host. Your laptop only needs SSH and a browser.

## Architecture

```text
Internet --443--> Caddy container --api:8600--> FastAPI container
                                          |-- PostgreSQL 16 (RLS)
                                          |-- Redis 7 (shared throttles)
                                          |-- Qdrant 1.15.5 (vectors)
                                          `-- security worker (review-only)
```

Caddy runs on a fixed Compose address (`172.28.0.2`) and the API trusts only that
address for `X-Forwarded-For` / `X-Forwarded-Proto`. The API is never published
publicly; Caddy is the only container with 80/443 published.

## Quick start (Ubuntu 22.04/24.04 VPS)

Point the DNS A record for your domain at the VM **before** running setup, then:

```sh
export DOMAIN=finesse.example.com
export CEO_EMAIL=ceo@example.com
sudo bash deploy/virtual_server/setup.sh
```

**Use this exact working tree:** the script prefers the checkout it is run from
(`SOURCE_DIR`, default: two levels above `setup.sh`) and copies it to `/opt/finesse`,
excluding `.git`, `.env`, `data`, `vault` and `node_modules`. Copy this repository
to the VM first if you need the local Dockerfile/migration fixes. If no local
checkout is found, it falls back to `REPO_URL`/`BRANCH` (point these at a fork if
you have pushed the fixes).

The script:

1. Installs Docker Engine, the Compose plugin, Git and OpenSSL.
2. Clones FINESSE into `/opt/finesse`.
3. Generates a protected `.env` with high-entropy secrets (never committed).
4. Starts `compose.yaml` + `compose.full.yaml` + `compose.virtual_server.yaml`.
5. Starts the Caddy container with automatic HTTPS for `$DOMAIN`.
6. Verifies API/workspace, PostgreSQL, Redis, Qdrant and GPU from inside the
   Compose network.

Sign in at `https://$DOMAIN/workspace/` with `$CEO_EMAIL`. The generated
`CEO_PASSWORD` is in `/opt/finesse/.env` — read it over SSH and rotate it after
first login.

## AWS Terraform option

`terraform/` provisions an Ubuntu 24.04 EC2 instance with ports 80/443 open and
SSH restricted to `admin_cidr`, then runs the same setup script via cloud-init.

```sh
cd deploy/virtual_server/terraform
terraform init
terraform apply -var='domain=finesse.example.com' \
                -var='admin_cidr=203.0.113.10/32' \
                -var='key_name=my-ec2-key' \
                -var='instance_type=g4dn.xlarge'
```

If the stack fixes are not on upstream `main`, also set `repo_url`, `branch`, and
`setup_script_url` to a fork/branch that contains them, or copy the working tree
to the VM and run `setup.sh` directly instead of using Terraform.

Use `g4dn.xlarge` if you want a GPU on the server for local inference. Point the
DNS A record for `domain` at the `public_ip` output before Caddy requests its
certificate, or certificate issuance will be delayed/retried.

## Safety defaults

- `SALES_DRY_RUN=true`, live email/voice/enrichment/calendar flags off.
- `TRUSTED_PROXY_IPS=172.28.0.2` — exactly one proxy, never a whole subnet.
- `ALLOW_UNENCRYPTED_PUBLIC_BIND=false`; the API never binds publicly without TLS.
- PostgreSQL role is non-superuser; startup verifies forced RLS on tenant tables.
- Provider secrets use a separately generated `KMS_MASTER_KEY`; back it up outside the VM.
- Qdrant is reachable only inside the Compose network.

## Operations

```sh
cd /opt/finesse
sudo docker compose --env-file .env \
  -f deploy/compose.yaml \
  -f deploy/compose.full.yaml \
  -f deploy/compose.virtual_server.yaml logs -f api
```

Stop with `down`; restart with `up -d`. Keep `/opt/finesse/.env` and the Caddy
volumes in backups. Database backups do not replace a protected `KMS_MASTER_KEY`
backup.

## What is intentionally not included

- Live provider credentials and consent records — add them through the authenticated API.
- Security scanners and external penetration tests — out of scope without written authorization.
- Hardware encryption or physical guarantees — this is an ordinary VM.
- A claim of compliance certification. See `docs/SECURITY_AUDIT_BASELINE.md`.
