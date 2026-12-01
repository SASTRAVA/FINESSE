#!/usr/bin/env bash
# Provision a durable, internet-facing FINESSE virtual server.
# Usage: DOMAIN=finesse.example.com CEO_EMAIL=ceo@example.com sudo bash setup.sh
set -euo pipefail

DOMAIN="${DOMAIN:-}"
CEO_EMAIL="${CEO_EMAIL:-}"
REPO_URL="${REPO_URL:-https://github.com/SASTRAVA/FINESSE.git}"
BRANCH="${BRANCH:-main}"
INSTALL_DIR="${INSTALL_DIR:-/opt/finesse}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="${SOURCE_DIR:-$(cd "$SCRIPT_DIR/../.." && pwd)}"
PROXY_IP="${PROXY_IP:-172.28.0.2}"
API_IP="${API_IP:-172.28.0.10}"
NETWORK_SUBNET="${NETWORK_SUBNET:-172.28.0.0/16}"

if [[ -z "$DOMAIN" || -z "$CEO_EMAIL" ]]; then
  echo "ERROR: set DOMAIN and CEO_EMAIL before running this script." >&2
  echo "Example: DOMAIN=finesse.example.com CEO_EMAIL=ceo@example.com sudo bash $0" >&2
  exit 2
fi

SUDO=""
if [[ "$(id -u)" -ne 0 ]]; then
  SUDO="sudo"
fi

log() { echo "[finesse-vps] $*"; }

log "installing base packages"
$SUDO apt-get update -qq
$SUDO DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  ca-certificates curl git openssl python3 tar docker.io docker-compose-plugin
if command -v systemctl >/dev/null 2>&1; then
  $SUDO systemctl enable --now docker >/dev/null 2>&1 || true
fi

if [[ -f "$SOURCE_DIR/engine/main.py" && -f "$SOURCE_DIR/deploy/Dockerfile" \
      && "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
  log "copying local FINESSE source from $SOURCE_DIR into $INSTALL_DIR"
  $SUDO mkdir -p "$INSTALL_DIR"
  tar --exclude='./.git' --exclude='./.env' --exclude='./data' \
      --exclude='./vault' --exclude='./node_modules' -cf - -C "$SOURCE_DIR" . \
    | $SUDO tar -xf - -C "$INSTALL_DIR"
elif [[ -f "$INSTALL_DIR/engine/main.py" ]]; then
  log "using existing checkout at $INSTALL_DIR"
else
  log "cloning FINESSE into $INSTALL_DIR from $REPO_URL ($BRANCH)"
  $SUDO git clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR"
fi
$SUDO chown -R root:root "$INSTALL_DIR"

ENV_FILE="$INSTALL_DIR/.env"
if [[ ! -f "$ENV_FILE" ]]; then
  log "generating protected production .env"
  JWT_SECRET="$(openssl rand -hex 32)"
  CEO_PASSWORD="$(openssl rand -hex 24)"
  KMS_MASTER_KEY="$(openssl rand -hex 32)"
  POSTGRES_PASSWORD="$(openssl rand -hex 24)"
  WEBHOOK_SIGNING_SECRET="$(openssl rand -hex 32)"
  $SUDO tee "$ENV_FILE" >/dev/null <<EOF
FINESSE_ENV=production
HOST=0.0.0.0
PORT=8600
CORS_ORIGINS=https://${DOMAIN}
# Caddy's fixed Compose address: the only peer allowed to supply forwarded headers.
TRUSTED_PROXY_IPS=${PROXY_IP}
ALLOW_UNENCRYPTED_PUBLIC_BIND=false
PUBLIC_BASE_URL=https://${DOMAIN}
DATABASE_URL=postgresql://finesse:${POSTGRES_PASSWORD}@postgres:5432/finesse
REDIS_URL=redis://redis:6379/0
QDRANT_MODE=server
QDRANT_URL=http://qdrant:6333
QDRANT_COLLECTION=sastrava_brain
QDRANT_HYBRID_ENABLED=false
QDRANT_FUSION=RRF
POSTGRES_PASSWORD=${POSTGRES_PASSWORD}
JWT_SECRET=${JWT_SECRET}
JWT_ALGORITHM=HS256
CEO_EMAIL=${CEO_EMAIL}
CEO_PASSWORD=${CEO_PASSWORD}
KMS_MASTER_KEY=${KMS_MASTER_KEY}
WEBHOOK_SIGNING_SECRET=${WEBHOOK_SIGNING_SECRET}
SALES_DRY_RUN=true
SALES_LIVE_OUTREACH_ENABLED=false
EMAIL_LIVE_ENABLED=false
VOICE_LIVE_ENABLED=false
SALES_ENRICHMENT_ENABLED=false
CALENDAR_SYNC_ENABLED=false
EMBEDDINGS_BACKEND=hash
ALLOW_CONFIDENTIAL_EXTERNAL_EGRESS=false
REDACT_PII_ON_EXTERNAL_LLM=true
FINESSE_DATA_DIR=/app/data
VAULT_PATH=/app/vault
DEPLOYMENT_MODE=server
PROXY_IP=${PROXY_IP}
API_IP=${API_IP}
FINESSE_NETWORK_SUBNET=${NETWORK_SUBNET}
EOF
  $SUDO chmod 600 "$ENV_FILE"
  log "credentials generated; CEO_PASSWORD is stored only in $ENV_FILE"
else
  log "using existing $ENV_FILE"
fi

# Keep the fixed proxy contract correct for this profile on repeated runs.
set_env_key() {
  local key="$1" value="$2"
  if $SUDO grep -q "^${key}=" "$ENV_FILE"; then
    $SUDO sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
  else
    echo "${key}=${value}" | $SUDO tee -a "$ENV_FILE" >/dev/null
  fi
}
set_env_key TRUSTED_PROXY_IPS "$PROXY_IP"
set_env_key PROXY_IP "$PROXY_IP"
set_env_key API_IP "$API_IP"
set_env_key FINESSE_NETWORK_SUBNET "$NETWORK_SUBNET"

log "configuring Caddy for https://${DOMAIN}"
log "confirm the DNS A record for ${DOMAIN} points at this host before certificate issuance"
$SUDO mkdir -p /etc/finesse-caddy
$SUDO sed "s|__DOMAIN__|${DOMAIN}|g" \
  "$INSTALL_DIR/deploy/virtual_server/Caddyfile.template" \
  | $SUDO tee /etc/finesse-caddy/Caddyfile >/dev/null
$SUDO chmod 644 /etc/finesse-caddy/Caddyfile

COMPOSE_ARGS=(
  -f "$INSTALL_DIR/deploy/compose.yaml"
  -f "$INSTALL_DIR/deploy/compose.full.yaml"
  -f "$INSTALL_DIR/deploy/compose.virtual_server.yaml"
)
compose() {
  $SUDO docker compose --env-file "$ENV_FILE" "${COMPOSE_ARGS[@]}" "$@"
}

log "starting FINESSE full stack"
compose up -d --build

log "waiting for API readiness"
for attempt in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8600/readyz >/dev/null 2>&1; then
    log "API is ready"
    break
  fi
  if [[ "$attempt" -eq 60 ]]; then
    echo "ERROR: API did not become ready; inspect: docker compose logs api" >&2
    exit 1
  fi
  sleep 2
done

if [[ "${SKIP_VERIFY:-0}" != "1" ]]; then
  log "verifying services from inside the Compose network"
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
  # --allow-remote is needed only because Compose DNS names are not loopback
  # addresses. The targets are internal services, not third-party systems.
  compose exec -T api python /app/scripts/verify_full_stack.py \
    --allow-remote \
    --base-url http://127.0.0.1:8600 \
    --qdrant-url http://qdrant:6333 \
    --redis-url redis://redis:6379/0 \
    --postgres-dsn "postgresql://finesse:${POSTGRES_PASSWORD}@postgres:5432/finesse"
fi

log "deployment complete: https://${DOMAIN}/workspace/"
log "sign in with ${CEO_EMAIL}; read the generated password from ${ENV_FILE} over SSH"
