# Pilot readiness & verification runbook

Use this runbook before exposing FINESSE to a pilot client's business data.
Run all live checks against a disposable staging tenant and test accounts;
never use production credentials or real customer files. The helper is
read-only except for the PostgreSQL RLS probe, whose unique synthetic rows are
created inside a transaction that is always rolled back.

## 0. Preconditions and stop rules

- Check out the exact release candidate on the staging host. Protect staging
  database credentials, OAuth client secrets, API tokens, license-signing keys,
  backup passphrases, and the SSD environment file; do not put them in Git or
  attach them to verification output.
- PostgreSQL migrations must be applied by a migration-capable role. Run the
  isolation check separately with the application role: `NOSUPERUSER` and
  `NOBYPASSRLS`.
- Use one dedicated OAuth test account and a synthetic file containing no
  personal or client information. Use a disposable GitHub repository for any
  approved external action.
- Set `PILOT_BASE_URL` to the staging origin and provide
  `PILOT_BEARER_TOKEN` through a short-lived, authorized test session; never
  hardcode the bearer token in this document or a saved script.
- Stop and record a blocker on any failed check, unexpected scope, missing
  citation field, incomplete purge, mismatched license/manifest, or restore
  warning. Do not waive a failed tenant-isolation, approval-gate, or backup
  integrity check for a pilot.

The verification helper does not apply migrations, start a sync, revoke a
connector, change a pack, approve a job, or restore a backup:

```powershell
python scripts/verify_pilot_readiness.py --help
```

## 1. Live PostgreSQL forced-RLS smoke test

### Apply migrations 013–017

Precondition: staging has the base schema and migrations 001–012 applied by
the normal deployment migration runner; `finesse_schema_migrations` exists.
Take and verify the staging database's normal backup first. Set
`PILOT_MIGRATION_DATABASE_URL` in the protected shell/secret store to a
staging-only role permitted to alter the platform tables. The command below
applies only the five reviewed forced-RLS policy migrations in one transaction
and records their exact filenames for the normal migration runner:

```powershell
psql "$env:PILOT_MIGRATION_DATABASE_URL" -v ON_ERROR_STOP=1 --single-transaction `
  -f migrations/013_tenant_business_profiles_automation_packs_rls.sql `
  -f migrations/014_connector_oauth_state_rls.sql `
  -f migrations/015_connector_sync_schedules_rls.sql `
  -f migrations/016_automation_worker_rls.sql `
  -f migrations/017_personal_intelligence_rls.sql `
  -c "INSERT INTO finesse_schema_migrations(version) VALUES
      ('013_tenant_business_profiles_automation_packs_rls.sql'),
      ('014_connector_oauth_state_rls.sql'),
      ('015_connector_sync_schedules_rls.sql'),
      ('016_automation_worker_rls.sql'),
      ('017_personal_intelligence_rls.sql')
      ON CONFLICT (version) DO NOTHING;"
if ($LASTEXITCODE -ne 0) { throw "Staging migration application failed." }
```

Do not run this against a database whose schema is not at migration 012. Keep
the migration URL separate from the application URL. Set
`PILOT_STAGING_DATABASE_URL` to the staging **application** role's URL, then
run:

```powershell
python scripts/verify_pilot_readiness.py postgres --confirm-staging
```

The helper checks PostgreSQL 16+, the connected role's `NOSUPERUSER` and
`NOBYPASSRLS` flags, the migration ledger, and both `ENABLE` and `FORCE ROW
LEVEL SECURITY` plus `tenant_isolation_policy` on every table changed by
migrations 013–017. It then inserts unique Tenant A and Tenant B KPI probes,
sets `app.current_tenant_id` transaction-locally, verifies A cannot read,
update, or delete B's row, and verifies a cross-tenant insert is rejected.
The outer transaction is deliberately rolled back, including on failure.
Success is required before proceeding to any customer-file work.

## 2. Live OAuth, incremental sync, citations, and revocation

Use the staging HTTPS origin configured as the OAuth callback in the provider
console: `{PUBLIC_BASE_URL}/api/connectors/oauth/callback`. Configure the
provider client ID/secret only in the staging secret store. For this
read-only-scope test, choose Google `read_only_all` (`drive.readonly`) or
SharePoint `user_files` (`Files.Read`); do not use a write scope. Google
`selected_files` (`drive.file`) is narrower by file selection but is not an
OAuth read-only permission, so it is not the profile to use for this test.

1. Create a dedicated test tenant/user and a test Drive/SharePoint location
   containing one synthetic text file. Record its provider file ID, displayed
   name, and last-modified time. Do not use a real client's site or documents.
2. Sign in as the test tenant's authorized connector owner. Start OAuth with a
   unique connector ID and the selected read-only profile:

   ```powershell
   $headers = @{ Authorization = "Bearer $env:PILOT_BEARER_TOKEN" }
   $body = @{
     provider = "gdrive"
     connector_id = "pilot-drive"
     scope_profile = "read_only_all"
   } | ConvertTo-Json
   $start = Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/connectors/oauth/start" `
     -Headers $headers -ContentType "application/json" -Body $body
   $start.authorization_url
   ```

   For SharePoint, use `provider = "sharepoint"` and `scope_profile =
   "user_files"` (add the test drive's `drive_id` only if needed). Open the
   returned URL in the test account's browser. Confirm it contains
   `code_challenge_method=S256`, review the provider consent screen, and
   approve only the selected read-only scope. Complete the callback normally.
   Never paste the callback code or OAuth state into logs or tickets.
3. Trigger and repeat an incremental sync. Both calls are read-only against
   the provider; the second call follows a controlled edit to the synthetic
   file:

   ```powershell
   Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/connectors/gdrive/pilot-drive/sync" `
     -Headers $headers
   # Edit the synthetic file in the provider, then run the same sync again.
   Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/connectors/gdrive/pilot-drive/sync" `
     -Headers $headers
   ```

   Change the path/provider for SharePoint. Confirm the first response reports
   the file synced, the second reports the changed file, and no write operation
   was made at the provider.
4. Confirm the active record's granted profile, metadata, at least two indexed
   versions for the edited file, and exact advisor citation. Set
   `PILOT_STAGING_DATABASE_URL` as in section 1. Use the provider's recorded
   file ID:

   ```powershell
   python scripts/verify_pilot_readiness.py connector `
     --confirm-staging --tenant-id <TEST_TENANT_ID> `
     --connector-id pilot-drive --provider gdrive `
     --scope-profile read_only_all --phase active `
     --expected-file-id <TEST_PROVIDER_FILE_ID> --minimum-versions 2 `
     --check-citations
   ```

   For SharePoint use `--provider sharepoint --scope-profile user_files`.
   Before `--check-citations`, create a test business profile and at least one
   test KPI, then request `POST /api/v1/intelligence/recommendations` as an
   authorized reviewer. Confirm the recommendation's `supporting_evidence`
   cites the exact provider file ID and name. The helper checks tenant-scoped
   indexed source metadata (`external_file_id`, title, `last_modified`, and an
   HTTPS provider link when present) and the stored recommendation citation.
5. Revoke the connector as its owner or a tenant administrator:

   ```powershell
   Invoke-RestMethod -Method Delete `
     -Uri "$env:PILOT_BASE_URL/api/connectors/gdrive/pilot-drive" `
     -Headers $headers
   ```

   Confirm `status` is `REVOKED`, local credentials are removed, and the
   response reports the document/version/vector purge counts. If
   `provider_revocation` is `MANUAL_ACTION_REQUIRED` or `UNAVAILABLE`, remove
   the grant in the provider account (Microsoft Entra for SharePoint; Google
   Account security for Drive) and record completion. Finally run the helper
   again with `--phase purged` (no `--scope-profile` needed) and confirm it
   finds no connector documents or versions and no credential envelope:

   ```powershell
   python scripts/verify_pilot_readiness.py connector `
     --confirm-staging --tenant-id <TEST_TENANT_ID> `
     --connector-id pilot-drive --provider gdrive --phase purged
   ```
   Preserve only redacted result counts and timestamps as pilot evidence.

## 3. Physical encrypted-SSD dry run

Use a spare SSD and a clean, supported host with Docker Engine and Compose.
Keep the SSD encrypted and mounted throughout. Use a disposable pilot tenant,
test credentials, and a customer-approved test profile; never restore over a
live tenant. Confirm an off-device copy of the signed image/model bundles and
backup passphrase are available before starting.

1. Copy the release candidate to the encrypted SSD. Create `.env.portable`
   from `.env.portable.example`; generate unique `JWT_SECRET` and
   `KMS_MASTER_KEY`, set the tenant ID, host-encryption mount root and public
   license/update keyrings. Do not copy any private signing key. Stage the
   Docker image and local model on the SSD before the offline boot.
2. Prepare a consultation profile with `approved_connectors` including
   `github`, and use local LLM preference for the offline dry run. Copy the
   starter manifest to an untracked client-specific file such as
   `consultation\pilot-starter-growth.json`; do not edit the repository's
   shared starter manifest. Have a reviewer replace its sample repo/title/body
   with a disposable GitHub test repository, review the three automation
   definitions, then freeze the exact file. The signed entitlement must bind to
   that manifest's exact digest. Set `FINESSE_ENV=development` in
   `.env.portable` and the provisioning shell: the host-attached profile uses
   SQLite/embedded services even though it is a packaged pilot.
3. Validate SSD preflight and produce the exact claims for the offline SASTRAVA
   license signer:

   ```powershell
   $env:FINESSE_ENV = "development"
   python scripts/portable_preflight.py `
     --env-file .env.portable --compose-file deploy\compose.portable.yaml
   python scripts/provision_portable.py `
     --profile consultation\pilot-profile.json `
     --manifest consultation\pilot-starter-growth.json `
     --reviewed-by <REVIEWER_ID> --print-license-claims
   ```

   The signer issues the license outside the SSD. Place the signed license at
   `portable-runtime/data/license.json`. Verify its signature, tenant,
   entitlement, manifest digest, and SSD preflight, then pin and activate the
   reviewed profile/manifest:

   ```powershell
   python scripts/verify_pilot_readiness.py portable `
     --env-file .env.portable --manifest consultation\pilot-starter-growth.json
   python scripts/provision_portable.py `
     --profile consultation\pilot-profile.json `
     --manifest consultation\pilot-starter-growth.json `
     --reviewed-by <REVIEWER_ID>
   python scripts/verify_pilot_readiness.py portable `
     --env-file .env.portable --manifest consultation\pilot-starter-growth.json
   ```

4. Shut down the provisioning host cleanly. Connect the SSD to the clean host,
   load the staged images, run `scripts/finesse-start.ps1`, and confirm
   `/readyz` reports ready. Sign in with the pilot tenant's authorized
   administrator; verify the active pack/version is the one licensed.
5. Exercise the approval gate without creating a real external issue. Start
   the manual automation and confirm it is queued as `PENDING_APPROVAL`:

   ```powershell
   $env:PILOT_BASE_URL = "http://127.0.0.1:8600"
   $headers = @{ Authorization = "Bearer $env:PILOT_BEARER_TOKEN" }
   $runHeaders = @{
     Authorization = "Bearer $env:PILOT_BEARER_TOKEN"
     "Idempotency-Key" = [guid]::NewGuid().ToString()
   }
   $run = Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/v1/automations/starter_growth/propose_growth_issue/run" `
     -Headers $runHeaders
   $pending = Invoke-RestMethod `
     -Uri "$env:PILOT_BASE_URL/api/v1/automations/runs/pending-approval" `
     -Headers $headers
   ```

   Confirm `$run.status` is `PENDING_APPROVAL`, its job ID appears in
   `$pending.runs`, and no GitHub issue was created. Reject it through
   the tenant-authorized endpoint; do not approve an external side effect on
   the offline dry-run host:

   ```powershell
   Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/v1/jobs/$($run.job_id)/reject" `
     -Headers $headers
   ```

   Confirm the rejected state and audit entry.
6. Add a synthetic KPI and request an advisor recommendation:

   ```powershell
   $kpi = @{
     metric_name = "Monthly recurring revenue"
     current_value = 12000
     target_value = 15000
     unit = "USD"
     timeframe = "next 90 days"
     status = "AT_RISK"
   } | ConvertTo-Json
   Invoke-RestMethod -Method Put `
     -Uri "$env:PILOT_BASE_URL/api/v1/intelligence/kpis/pilot_revenue" `
     -Headers $headers -ContentType "application/json" -Body $kpi
   $advisor = Invoke-RestMethod -Method Post `
     -Uri "$env:PILOT_BASE_URL/api/v1/intelligence/recommendations" `
     -Headers $headers
   $advisor | ConvertTo-Json -Depth 10
   ```

   Confirm one evidence-grounded result cites the exact `pilot_revenue` KPI ID
   and metric name in `supporting_evidence`, includes risks and a measurable
   `success_metric`, and is generated by the configured local model. A generic,
   uncited, cloud-routed, or insufficient-evidence result is a stop condition.
7. Stop the stack before creating a backup. Choose a destination on a separate
   encrypted volume, then create the backup and retain its passphrase
   separately:

   ```powershell
   $backupPath = "F:\encrypted-backups\pilot.fbackup"
   python scripts/portable_backup.py create $backupPath
   ```

   Verify the SHA-256 printed by the CLI. For restore, use a second empty
   encrypted SSD and a separate checkout on that SSD; set its `.env.portable`
   to the second volume's mount root and data directory, with the same tenant
   ID and original `KMS_MASTER_KEY`. Transfer that key and the signed license
   only through the approved secure process. Load the signed images on the
   restore host if they are not already present, then run from the second
   checkout:

   ```powershell
   python scripts/portable_backup.py restore $backupPath
   ```

   Confirm the restored KPI, manifest pin, and tenant audit hash chain. Start
   only the isolated restore copy and verify readiness; never restore into the
   source SSD or a non-empty tenant.
8. Record host/OS, drive encryption type, image and model versions, licensed
   manifest digest, backup digest, test results, and any warnings. Do not
   record credentials, tokens, private keys, file contents, or backup
   passphrases. Keep the pilot blocked until all three sections pass and the
   responsible SASTRAVA reviewer signs the evidence record.

The portable container network is intentionally isolated. This physical
offline dry run uses KPI evidence for the recommendation; perform the provider
OAuth/sync test in section 2 on staging before the physical run. The encrypted
tenant backup excludes Qdrant vectors, vault source files, `.env.portable`,
and local model files; back those up separately to an encrypted destination.
