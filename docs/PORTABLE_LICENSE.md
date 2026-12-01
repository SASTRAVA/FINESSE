# Portable FINESSE licensing and signed updates

The portable profile requires an offline Ed25519 license at
`portable-runtime/data/license.json`. The API and worker validate it at startup;
the update command validates it again before changing the local image. Missing,
expired, malformed, tampered, wrong-tenant, or wrong-pack licenses stop startup
or update. `PORTABLE_LICENSE_REQUIRED=false` is rejected; portable licensing
cannot be disabled by changing the runtime environment.

The signed `claims` object includes:

- `product: FINESSE`, `license_id`, and `key_id`
- `tenant_id`, `pack_id`, `pack_version`, `tier`, and the exact
  `manifest_sha256` for the reviewed Phase 2 manifest
- `features`, `issued_at`, `not_before`, and `expires_at` as Unix timestamps

Provisioning emits the exact claims to sign after validating the customer
profile and manifest:

```powershell
python scripts/provision_portable.py `
  --profile consultation\tenant-profile.json `
  --manifest packs\starter_growth\manifest.json `
  --reviewed-by reviewer@example.com `
  --print-license-claims
```

The SASTRAVA license authority fills in the license ID and validity timestamps,
then signs canonical JSON for the claims with its offline private key. The
customer copy contains only the signed license and public trust keys. Never
place the private signing key on the SSD or in this repository. A trusted key
can be supplied as `PORTABLE_LICENSE_PUBLIC_KEY` (key ID `primary`) or as a
JSON `PORTABLE_LICENSE_KEYRING` mapping key IDs to PEM/base64 public keys.
Update signing uses the separate `PORTABLE_UPDATE_PUBLIC_KEY` or
`PORTABLE_UPDATE_KEYRING`. Protect the environment file and distribute trust
key changes through a separately authenticated SASTRAVA provisioning process.

The license verifier compares its tenant, pack, version, tier, and manifest
digest against the active tenant pin in `AutomationPackRegistry`. Provision the
profile, manifest, and license before starting the API:

```powershell
python scripts/provision_portable.py `
  --profile consultation\tenant-profile.json `
  --manifest packs\starter_growth\manifest.json `
  --reviewed-by reviewer@example.com
```

The offline expiry check uses the host's UTC clock. It does not provide a
tamper-proof clock against a local administrator who can change the host clock
or replace the software. Backup and restore remain available to the configured
tenant after license expiry so that license status cannot block data recovery.
The portable deployment is a governed local product, not a DRM boundary.

## Signed offline update

An update signer creates a Docker image archive and a detached signed JSON
manifest. Its claims include `product`, `bundle_id`, `key_id`, semantic `version`,
`image_ref: finesse-portable:local`, the archive's SHA-256, and exact byte size.
The signature covers canonical JSON of the claims. `scripts/verify_portable_bundle.py`
performs a verification-only check. To apply an update:

```powershell
docker save -o update.tar finesse-portable:local
python scripts/apply_portable_update.py update.tar update-manifest.json
```

`apply_portable_update.py` verifies the archive before passing it to Docker,
preserves the prior image, starts the new API image, checks `/readyz`, and
restores the prior image if the update fails its health check. The previous
image tag remains available for operator recovery; remove old rollback images
only after a verified backup and update window.

License issuance, private-key custody, and the authenticated delivery of public
key rotations remain SASTRAVA operational responsibilities. The repository
contains verification and update application, not an online license issuer or
an update-signing private key.
