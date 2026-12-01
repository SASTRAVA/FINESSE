# Read-only business connector onboarding

This prototype supports tenant-scoped Google Drive and Microsoft SharePoint
connections. It imports provider files into FINESSE's tenant-bound document
index; it does not write, rename, or delete files at either provider. OAuth
tokens are encrypted with the tenant envelope store. Configure production
tenant key management before handling customer data.

## Provider setup and scopes

Set `PUBLIC_BASE_URL` and register
`{PUBLIC_BASE_URL}/api/connectors/oauth/callback` as the provider redirect URI.
Configure the provider client ID and secret in the server environment; never
send client secrets to a browser. Production OAuth requires an HTTPS base URL.

Google offers `selected_files` (`drive.file`) as the narrow profile and
`read_only_all` (`drive.readonly`) as the broader alternative. `drive.file` is
not itself an OAuth read-only scope: FINESSE's connector uses it only with
provider read requests, and exposes no Drive mutation operation. This API does
not currently include the Google Picker UI; `drive.file` only exposes files the
user has authorized for this app. Use `read_only_all` when the user explicitly
approves broader read access to existing Drive files.

Microsoft offers `user_files` (`Files.Read`) and `all_readonly`
(`Files.Read.All`). The latter may require administrator consent. No write
scopes are accepted. Refresh tokens and provider-granted scopes are checked
before sync; missing, changed, or unsupported grants move the connector to
`REAUTH_REQUIRED`.

## API lifecycle

All endpoints below except the OAuth callback require a FINESSE bearer token.
The authenticated user's `tenant_id` is used for every connector, state,
document, and audit-log operation; request bodies cannot select a tenant.

1. `POST /api/connectors/oauth/start` with `provider`, `connector_id`, and
   `scope_profile` returns the provider authorization URL. For SharePoint, an
   optional `drive_id` selects a drive; otherwise the user's `me` drive is used.
2. The provider redirects to the configured callback. FINESSE validates and
   consumes its tenant-bound, one-use OAuth state, exchanges the code using
   PKCE, encrypts the renewable credentials, and schedules the initial sync.
3. `GET /api/connectors` lists the caller's tenant-owned connections without
   exposing credentials. `POST /api/connectors/{provider}/{connector_id}/sync`
   starts an authorized manual delta sync.
4. `DELETE /api/connectors/{provider}/{connector_id}` disables sync, removes
   local credentials, attempts provider revocation where supported, and purges
   all indexed document versions, vectors, and connector mirror files.

Only the connector owner or a tenant administrator may manually sync or revoke
it. Provider ACLs are checked again at retrieval time. Direct user grants and
Google domain grants are recognized; SharePoint group membership and link-only
grants are not resolved yet, so those documents are denied rather than exposed.
Citation records include the provider file ID, safe provider link when
available, and last-modified timestamp. Supported indexed content includes
plain text, CSV, PDF, DOCX, XLSX, and XLSM; Google Docs, Sheets, and
Presentations are exported to text/CSV. Unsupported, oversized, or
non-extractable individual files are reported in the sync result and skipped
without blocking later delta changes.

Google token revocation is attempted. Microsoft delegated token revocation is
not implemented: FINESSE removes its local credentials and returns
`provider_revocation: MANUAL_ACTION_REQUIRED`; the user or tenant administrator
must remove the FINESSE grant in Microsoft Entra. If Google cannot confirm
revocation, local credentials are still deleted and the same manual-action
status is returned; the provider grant must then be removed in the user's
Google account security settings.

## Scheduled worker and current limits

The API process starts the scheduler outside Vercel and processes tenant-targeted
sync schedule records under the dedicated `__connector_scheduler__` RLS tenant.
The queue contains only tenant ID, connector ID, provider, lease, and timing
metadata; credentials and business content remain in their owning tenant.
`CONNECTOR_SYNC_INTERVAL_MIN` defaults to 60 minutes (minimum 5). A durable
worker can also be run separately with:

```powershell
python -m engine.connectors.worker
```

For Vercel or another serverless runtime, run this command in a separate,
durable worker environment with the same protected database, KMS, and Qdrant
configuration; serverless function startup does not run the scheduler. Local
portable-SSD mode intentionally disables these cloud connectors. The current
SharePoint group-membership limitation, lack of Google Picker UI, and lack of
Microsoft grant revocation are known capability gaps, not successful fallbacks.

These features have automated local tests, but SQLite tests do not establish
PostgreSQL RLS behavior, OAuth-provider behavior, production scheduling
reliability, or readiness for regulated customer data.
