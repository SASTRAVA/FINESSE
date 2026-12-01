# Portable SSD field operations and WAL recovery

1. Unlock and mount the encrypted drive using its vendor procedure. Set
   `FINESSE_SSD_ROOT` to the mounted volume root. The launcher checks
   host-managed BitLocker, LUKS, or APFS encryption; it cannot attest a drive's
   proprietary hardware encryption or identify the physical SSD for you.
2. Copy `.env.portable.example` to `.env.portable`, set unique random JWT/KMS
   values, configure the tenant ID and trusted license/update public keys, and
   place the signed `license.json` under `portable-runtime/data`. Production
   portable startup always requires a valid license.
3. Use `scripts/provision_portable.py` to validate the consulted tenant profile
   and reviewed pack, then pin the exact version and signed digest before
   startup. The license authority must sign the claims printed by
   `--print-license-claims`.
4. Run `scripts/finesse-start.ps1` on Windows or `scripts/finesse-start.sh` on
   POSIX. Confirm `/readyz` returns ready and open the workspace at loopback.
   Offline model images must have been provisioned before the engagement.
5. Before disconnecting, wait for active jobs to finish, then run the matching
   `scripts/finesse-stop.*` wrapper. It refuses active jobs, stops containers,
   checkpoints SQLite, verifies a backup, and bundles SQLite/Qdrant/vault data.
   Wait for the script to finish and all containers to stop before ejecting.
6. For customer transfer or disaster recovery, use `scripts/portable_backup.py`
   to create an encrypted tenant export and restore it only into an empty
   tenant database. Store the passphrase separately from the backup.
7. If startup reports SQLite integrity errors, do not run `VACUUM` or overwrite
   the database. Preserve the original drive, clone it if possible, and restore
   the newest verified backup to a separate copy for inspection.

The scripts do not trigger a hardware lock, zero host traces, auto-unmount the
drive, or validate recovery after physical power loss. Offline license expiry
uses the host UTC clock and is not tamper-proof against a local administrator.
