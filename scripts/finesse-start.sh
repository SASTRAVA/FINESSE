#!/usr/bin/env bash
set -euo pipefail

env_file="${1:-.env.portable}"
wait_seconds="${2:-180}"
[[ "$wait_seconds" =~ ^[0-9]+$ && "$wait_seconds" -gt 0 ]] || {
  echo "Wait time must be a positive number of seconds." >&2
  exit 2
}
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$root"
[[ "$env_file" = /* ]] || env_file="$root/$env_file"
compose_file="$root/deploy/compose.portable.yaml"
[[ -f "$env_file" && -f "$compose_file" ]] || {
  echo "Portable env and Compose files must exist; copy .env.portable.example first." >&2
  exit 2
}
command -v docker >/dev/null 2>&1 || {
  echo "Docker CLI was not found. Install Docker Engine with the Compose plugin, then retry." >&2
  exit 2
}
docker info >/dev/null 2>&1 || {
  echo "Docker Engine is not running or this account cannot access it." >&2
  exit 2
}
docker compose version >/dev/null 2>&1 || {
  echo "Docker Compose plugin is unavailable. Update Docker Engine, then retry." >&2
  exit 2
}
command -v curl >/dev/null 2>&1 || {
  echo "curl is required for the local readiness check." >&2
  exit 2
}
python scripts/portable_preflight.py --env-file "$env_file" --compose-file "$compose_file"
port="$(python -c 'from dotenv import dotenv_values; import sys; print(dotenv_values(sys.argv[1]).get("FINESSE_PORT") or "8600")' "$env_file")"
ssd_root="$(python -c 'from dotenv import dotenv_values; import sys; print(dotenv_values(sys.argv[1]).get("FINESSE_SSD_ROOT") or "")' "$env_file")"
free_kb="$(df -Pk "$ssd_root" | awk 'NR==2 {print $4}')"
[[ "$free_kb" =~ ^[0-9]+$ && "$free_kb" -gt 0 ]] || {
  echo "Could not verify free space on the encrypted SSD volume: $ssd_root" >&2
  exit 2
}
docker compose --env-file "$env_file" -f "$compose_file" config --quiet
if ! docker image inspect finesse-portable:local >/dev/null 2>&1; then
  docker compose --env-file "$env_file" -f "$compose_file" build api || {
    echo "FINESSE image build failed. Check network access and Docker build output." >&2
    exit 1
  }
fi
docker image inspect ollama/ollama:0.40.17 >/dev/null 2>&1 || {
  echo "Ollama image is unavailable. Load portable-runtime/images/finesse-images.tar first." >&2
  exit 1
}
docker compose --env-file "$env_file" -f "$compose_file" up -d || {
  echo "Portable services failed to start. Check Docker image availability and Compose output." >&2
  exit 1
}
for ((elapsed=0; elapsed<wait_seconds; elapsed+=2)); do
  if curl --fail --silent "http://127.0.0.1:${port}/ready" >/dev/null 2>&1; then
    echo "FINESSE is ready at http://127.0.0.1:${port}/workspace/"
    exit 0
  fi
  sleep 2
done
docker compose --env-file "$env_file" -f "$compose_file" ps
echo "FINESSE did not become ready within ${wait_seconds} seconds. Review readiness checks and Compose status." >&2
exit 1
