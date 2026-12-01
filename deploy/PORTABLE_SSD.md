# FINESSE portable SSD server

This profile runs FINESSE as a local container server with state kept in the
`portable-runtime/` directory beside the repository. It uses SQLite with WAL,
embedded Qdrant, hash embeddings, and a local Ollama service. The default
runtime Docker network is internal-only; the API is published on the host's
loopback address and Ollama is not published to the host network.

This is a Docker-based local server, not a bootable OS. The computer still
needs Docker Engine with Compose. Docker stores its
container layers and host logs in the Docker host's own storage. FINESSE data,
vault files, and Ollama models are bind-mounted to `portable-runtime/` on the
drive. The launcher requires a mounted volume whose host-managed encryption it
can verify (BitLocker, LUKS, or APFS). It cannot attest a vendor's hardware
encryption status; verify that separately with the drive vendor.

## First-time setup while connected

1. Unlock and mount the encrypted SSD. Copy the repository to it, connect it
   to a host with Docker Engine and the Compose plugin, and open a terminal at
   the repository root.
2. Copy `.env.portable.example` to `.env.portable` and fill its required blank
   values. Generate `JWT_SECRET` and `KMS_MASTER_KEY` independently with
   `python -c "import secrets; print(secrets.token_hex(32))"`. Set a unique
   `CEO_PASSWORD` of 12–72 bytes. Configure `PORTABLE_TENANT_ID`, the offline
   license and update public key(s), and set `FINESSE_SSD_ROOT` to the mounted
   volume root (for example `E:\` or `/mnt/finesse`). Keep `.env.portable`
   private; it is ignored by Git. License issuance and private-key custody are
   handled by SASTRAVA, not by the SSD.
3. Before first start, provision the consulted profile and exact reviewed pack
   version using `scripts/provision_portable.py`. First print the exact claims
   for the license authority, receive and place the signed document at
   `portable-runtime/data/license.json`, then provision:

   ```powershell
   python scripts/provision_portable.py --profile consultation\tenant-profile.json --manifest packs\starter_growth\manifest.json --reviewed-by reviewer@example.com --print-license-claims
   python scripts/provision_portable.py --profile consultation\tenant-profile.json --manifest packs\starter_growth\manifest.json --reviewed-by reviewer@example.com
   ```

   The command validates the profile and Phase 2 manifest, then pins the
   licensed pack/version and digest to the tenant. Do not edit an active
   manifest in place; issue a new reviewed version and matching license.
4. Build and cache the application and Ollama images while online:

   ```powershell
   docker compose --env-file .env.portable -f deploy/compose.portable.yaml build api
   docker compose --env-file .env.portable -f deploy/compose.portable.yaml pull ollama
   ```

5. Provision the local model. This temporary overlay gives the Ollama
   container outbound access, starts only Ollama, and leaves the FINESSE API
   stopped. Model files are written to `portable-runtime/ollama` on the SSD.

   ```powershell
   docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml up -d ollama
   docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml exec ollama ollama pull llama3.2:3b
   docker compose --env-file .env.portable -f deploy/compose.portable.yaml -f deploy/compose.portable.provision.yaml down
   ```

   If `.env.portable` selects another `LOCAL_LLM_MODEL`, use that same model
   name in the `ollama pull` command.
6. For a different computer, save the images on the SSD and load them into that
   computer's Docker Engine before going offline:

   ```powershell
   New-Item -ItemType Directory -Force portable-runtime\images | Out-Null
   docker save -o portable-runtime\images\finesse-images.tar finesse-portable:local ollama/ollama:0.40.17
   # On the destination computer:
   docker load -i portable-runtime\images\finesse-images.tar
   ```

## Start and verify

Run from the repository root after connecting the SSD using the launcher, which
checks Docker Engine/Compose availability, mounted-volume encryption, available
SSD space, and the signed tenant license before starting:

```powershell
scripts/finesse-start.ps1
docker compose --env-file .env.portable -f deploy/compose.portable.yaml ps
Invoke-RestMethod http://127.0.0.1:8600/health
Invoke-RestMethod http://127.0.0.1:8600/api/health
```

The start scripts first verify the mounted, host-encrypted volume, portable
configuration, and signed license. They use an already-loaded FINESSE image or
build it when missing, require the staged Ollama image, validate Compose, start
the stack, and wait for `/ready` before opening the workspace. Stop with
`scripts/finesse-stop.ps1`; it waits for active jobs and checkpoints/backups
SQLite before reporting that the stack stopped.

On Linux/macOS, use `bash scripts/finesse-start.sh` and
`bash scripts/finesse-stop.sh`. Safe stop waits for active work, stops the
Compose services, checkpoints SQLite, verifies a SQLite backup, and writes a
hashed bundle containing the database snapshot, local Qdrant files, and vault
archive. Keep the source SSD connected until the scripts complete.

To apply a signed offline image update, obtain the bundle and detached
manifest from SASTRAVA and run:

```powershell
python scripts/apply_portable_update.py update.tar update-manifest.json
```

The update signer and the license authority are separate trust keys. The
installer validates the current signed license and exact active pack pin before
loading the signed image, then rolls back the image if `/readyz` fails.

Change `FINESSE_PORT` in `.env.portable` when port 8600 is already in use, then
use that port for both health checks. Confirm both services report healthy,
sign in through the local workspace, and make one non-sensitive local-model
request. The API route should be reachable at `127.0.0.1` only. The Ollama
service has no published host port.

To stop the server, wait for active work to finish and run:

```powershell
docker compose --env-file .env.portable -f deploy/compose.portable.yaml down
```

Wait until the API container exits before unplugging the drive. Safe stop makes
a local integrity-checked SQLite snapshot and a hash-checked Qdrant/vault
bundle inside the already encrypted volume. For a portable tenant export,
create a separate authenticated encrypted backup:

```powershell
python scripts/portable_backup.py create E:\finesse-backups\tenant.fbackup
```

The CLI encrypts only the configured tenant's database records, manifests,
pins, and hash-chained audit events. It prompts for a customer-held passphrase;
keep that passphrase outside the backup. Restore only into an empty tenant
database, after stopping the stack:

```powershell
python scripts/portable_backup.py restore E:\finesse-backups\tenant.fbackup
```

The encrypted tenant backup does not contain `.env.portable`, local Ollama
models, Qdrant vectors, or vault source files. Back those up separately to an
encrypted destination and protect the environment file and its keys.

## Source-to-repository implementation map

| Supplied source requirement | Repository implementation | State / boundary |
| --- | --- | --- |
| Portable paths bound to the drive | `deploy/compose.portable.yaml` bind-mounts `portable-runtime/data` and `portable-runtime/vault`; `FINESSE_DATA_DIR` and `VAULT_PATH` point inside the container to those mounts. | Implemented for application data and vault. Docker Engine image layers and logs remain host-managed. |
| Local inference with no required cloud API | The portable profile routes `LOCAL_LLM_BASE_URL` to the Ollama container and persists its model directory on the SSD. | Implemented after the model is staged; provisioning requires internet once. |
| Embedded database and local vectors | SQLite WAL from `engine/db/storage.py`; embedded Qdrant at `/app/data/qdrant`. | Implemented for one local server instance. |
| Offline operation and blocked egress | Compose `isolated` network is `internal: true`; cloud keys, telemetry, crawlers, harvesters, and live provider effects are disabled. | Container egress is isolated at runtime. Docker image/model staging and host software updates require a connected setup phase. |
| Reduce flash writes and recover from interrupted writes | SQLite WAL with `synchronous=FULL`; container `/tmp` is a RAM-backed tmpfs. | Implemented in software; abrupt physical removal can still interrupt writes and is not a substitute for drive testing or backups. |
| Bound local model memory pressure | Portable Compose caps FINESSE local inference concurrency at 2 and Ollama parallel requests at 2 with one loaded model by default. | Software defaults only; tune and measure on the selected GPU/CPU and model. |
| Encrypted SSD, physical PIN/FIDO unlock, rugged enclosure | No hardware control code in this repository. | Requires purchase/configuration of a compatible encrypted drive and validation by its vendor. |
| Bootable hardened live OS and zero host traces | The portable server runs under the host's Docker Engine. | Not implemented. Requires a separate bootable Linux image and hardware/firmware validation; Docker also uses host-managed storage and logs. |
| Tenant-scoped encrypted backup and restore | `scripts/portable_backup.py` encrypts tenant database rows, pinned manifests, and audit records with authenticated encryption; restore refuses cross-tenant or non-empty targets. | Implemented for the local SQLite portable profile; customer passphrase escrow, off-device retention, Qdrant/vault export, and physical restore drills remain operational work. |
| Automatic paired-drive incremental backup | Backups are explicit operator actions; no automatic pairing or incremental sync is configured. | Future work; preserve separate encrypted off-device copies and test restoration. |
| USB throughput and AI tokens/second targets | No benchmark harness or attached target hardware. | Not verified; must be measured on the selected SSD and host CPU/GPU. |

The supplied PRD and architecture plan describe a proposed hardware product.
This profile implements the repository-level portable server foundation and
does not certify the hardware edition or satisfy regulatory requirements.
