"""Read-only pilot checks plus a transaction-rolled-back PostgreSQL RLS smoke test."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

MIGRATIONS = (
    "013_tenant_business_profiles_automation_packs_rls.sql",
    "014_connector_oauth_state_rls.sql",
    "015_connector_sync_schedules_rls.sql",
    "016_automation_worker_rls.sql",
    "017_personal_intelligence_rls.sql",
)
RLS_TABLES = (
    "tenant_business_profiles",
    "tenant_automation_packs",
    "tenant_automation_pack_pins",
    "connector_oauth_states",
    "connector_sync_schedules",
    "automation_effects",
    "automation_reviewer_grants",
    "automation_worker_index",
    "tenant_business_kpis",
    "advisor_recommendations",
    "advisor_outcomes",
)
_GOOGLE_SCOPES = {
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
    "openid", "email", "profile", "offline_access",
}
_MICROSOFT_SCOPES = {
    "files.read", "files.read.all", "openid", "email", "profile", "offline_access",
}
_FILE_SCOPES = {
    ("gdrive", "read_only_all"): "https://www.googleapis.com/auth/drive.readonly",
    ("sharepoint", "user_files"): "Files.Read",
    ("sharepoint", "all_readonly"): "Files.Read.All",
}


class ReadinessCheckFailed(RuntimeError):
    """A pilot readiness invariant was not satisfied."""


class _RollbackSmoke(Exception):
    pass


def _psycopg():
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise ReadinessCheckFailed(
            "install project dependencies, including psycopg[binary], first") from exc
    return psycopg, dict_row


def _connect_staging(*, confirm_staging: bool):
    if not confirm_staging:
        raise ReadinessCheckFailed(
            "pass --confirm-staging to run against the explicitly named staging DSN")
    dsn = os.getenv("PILOT_STAGING_DATABASE_URL", "").strip()
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise ReadinessCheckFailed(
            "PILOT_STAGING_DATABASE_URL must be a PostgreSQL staging DSN")
    psycopg, dict_row = _psycopg()
    try:
        connection = psycopg.connect(
            dsn, connect_timeout=8, autocommit=True, row_factory=dict_row)
    except psycopg.Error as exc:
        raise ReadinessCheckFailed(
            f"could not connect to staging PostgreSQL ({type(exc).__name__})") from exc
    return psycopg, connection


def _verify_database_baseline(connection) -> None:
    from engine.db.migrations import verify_postgres_role, verify_tenant_rls

    version = int(connection.execute("SHOW server_version_num").fetchone()["server_version_num"])
    if version < 160000:
        raise ReadinessCheckFailed("staging PostgreSQL must be version 16 or newer")
    verify_postgres_role(connection)
    applied = {
        row["version"] for row in connection.execute(
            "SELECT version FROM finesse_schema_migrations WHERE version = ANY(%s)",
            (list(MIGRATIONS),),
        ).fetchall()
    }
    missing = sorted(set(MIGRATIONS) - applied)
    if missing:
        raise ReadinessCheckFailed(
            "migration ledger is missing: " + ", ".join(missing))
    verify_tenant_rls(connection, RLS_TABLES)


def _set_tenant(connection, tenant_id: str) -> None:
    connection.execute(
        "SELECT set_config('app.current_tenant_id', %s, true)", (tenant_id,))


def _verify_transactional_isolation(connection, psycopg) -> None:
    suffix = uuid.uuid4().hex
    tenant_a, tenant_b = f"pilot-a-{suffix}", f"pilot-b-{suffix}"
    record_a, record_b = f"pilot-check-a-{suffix}", f"pilot-check-b-{suffix}"
    now = time.time()
    insert = (
        'INSERT INTO "tenant_business_kpis" '
        "(tenant_id, record_id, data_json, created_at, updated_at) "
        "VALUES (%s, %s, %s::jsonb, %s, %s)"
    )
    try:
        with connection.transaction():
            for tenant_id, record_id in ((tenant_a, record_a), (tenant_b, record_b)):
                _set_tenant(connection, tenant_id)
                connection.execute(
                    insert,
                    (tenant_id, record_id, json.dumps({"pilot_probe": True}), now, now),
                )

            _set_tenant(connection, tenant_a)
            visible = {
                row["record_id"] for row in connection.execute(
                    'SELECT record_id FROM "tenant_business_kpis" '
                    "WHERE record_id = ANY(%s)", ([record_a, record_b],)
                ).fetchall()
            }
            if visible != {record_a}:
                raise ReadinessCheckFailed(
                    "Tenant A did not see exactly its own probe record")

            updated = connection.execute(
                'UPDATE "tenant_business_kpis" SET data_json=%s::jsonb '
                "WHERE record_id=%s",
                (json.dumps({"pilot_probe": "mutated"}), record_b),
            ).rowcount
            deleted = connection.execute(
                'DELETE FROM "tenant_business_kpis" WHERE record_id=%s',
                (record_b,),
            ).rowcount
            if updated != 0 or deleted != 0:
                raise ReadinessCheckFailed(
                    "Tenant A was able to mutate Tenant B's probe record")

            try:
                with connection.transaction():
                    connection.execute(
                        insert,
                        (tenant_b, f"pilot-check-forged-{suffix}",
                         json.dumps({"pilot_probe": "forged"}), now, now),
                    )
            except psycopg.errors.InsufficientPrivilege:
                pass
            else:
                raise ReadinessCheckFailed(
                    "Tenant A was able to insert a record for Tenant B")
            raise _RollbackSmoke
    except _RollbackSmoke:
        return


def check_postgres(confirm_staging: bool) -> None:
    psycopg, connection = _connect_staging(confirm_staging=confirm_staging)
    try:
        _verify_database_baseline(connection)
        _verify_transactional_isolation(connection, psycopg)
    except psycopg.Error as exc:
        raise ReadinessCheckFailed(
            f"PostgreSQL readiness check failed ({type(exc).__name__}); no probe rows committed"
        ) from exc
    finally:
        connection.close()
    print("PASS: migrations 013-017, forced RLS policies, and rollback-only isolation probes")


def _decode_json(value):
    if isinstance(value, str):
        return json.loads(value)
    return value


def check_connector(
    *,
    confirm_staging: bool,
    tenant_id: str,
    connector_id: str,
    provider: str,
    scope_profile: str | None,
    phase: str,
    expected_file_id: str | None,
    minimum_versions: int,
    check_citations: bool,
) -> None:
    psycopg, connection = _connect_staging(confirm_staging=confirm_staging)
    try:
        _verify_database_baseline(connection)
        with connection.transaction():
            connection.execute("SET TRANSACTION READ ONLY")
            _set_tenant(connection, tenant_id)
            row = connection.execute(
                'SELECT data_json FROM "connector_sync_states" '
                "WHERE tenant_id=%s AND record_id=%s",
                (tenant_id, connector_id),
            ).fetchone()
            if row is None:
                raise ReadinessCheckFailed("connector record was not found for this tenant")
            state = _decode_json(row["data_json"])
            if state.get("provider") != provider:
                raise ReadinessCheckFailed("connector provider does not match the requested provider")

            if phase == "active":
                if state.get("status") != "ACTIVE":
                    raise ReadinessCheckFailed("connector is not ACTIVE")
                if (provider, scope_profile) not in _FILE_SCOPES:
                    raise ReadinessCheckFailed(
                        "scope profile is not supported for the selected provider")
                allowed = _GOOGLE_SCOPES if provider == "gdrive" else _MICROSOFT_SCOPES
                scopes = {str(scope).casefold() for scope in state.get("scopes", [])}
                expected_file_scope = _FILE_SCOPES[(provider, scope_profile)].casefold()
                granted_file_scopes = scopes & {
                    value.casefold() for (scope_provider, _), value in _FILE_SCOPES.items()
                    if scope_provider == provider
                }
                if (not scopes or scopes - allowed
                        or granted_file_scopes != {expected_file_scope}):
                    raise ReadinessCheckFailed(
                        "granted scopes do not match one requested profile or "
                        "include a non-read-only scope")
                source_type = "GDRIVE" if provider == "gdrive" else "SHAREPOINT"
                documents = connection.execute(
                    'SELECT data_json FROM "knowledge_documents" '
                    "WHERE tenant_id=%s AND data_json->>'connector_id'=%s "
                    "AND data_json->>'source_type'=%s AND data_json->>'status'='ACTIVE'",
                    (tenant_id, connector_id, source_type),
                ).fetchall()
                if not documents:
                    raise ReadinessCheckFailed(
                        "no active synced documents found; run the read-only delta sync first")
                documents = [_decode_json(row["data_json"]) for row in documents]
                document_by_id = {
                    document["external_file_id"]: document for document in documents
                }
                for document in documents:
                    if not all(document.get(key) for key in (
                            "external_file_id", "title", "last_modified")):
                        raise ReadinessCheckFailed(
                            "a synced document is missing file ID, name, or last-modified citation metadata")
                    link = document.get("external_url")
                    if link is not None and not str(link).startswith("https://"):
                        raise ReadinessCheckFailed(
                            "a synced document has a non-HTTPS citation link")
                if expected_file_id:
                    expected_document = document_by_id.get(expected_file_id)
                    if expected_document is None:
                        raise ReadinessCheckFailed(
                            "the expected test file is not present in the active index")
                    versions = connection.execute(
                        'SELECT data_json FROM "knowledge_document_versions" '
                        "WHERE tenant_id=%s AND data_json->>'doc_id'=%s "
                        "AND data_json->>'connector_id'=%s",
                        (tenant_id, expected_document["doc_id"], connector_id),
                    ).fetchall()
                    if len(versions) < minimum_versions:
                        raise ReadinessCheckFailed(
                            f"expected at least {minimum_versions} indexed version(s), "
                            f"found {len(versions)}")
                if check_citations:
                    recommendations = connection.execute(
                        'SELECT data_json FROM "advisor_recommendations" '
                        "WHERE tenant_id=%s",
                        (tenant_id,),
                    ).fetchall()
                    citation_documents = (
                        [document_by_id[expected_file_id]]
                        if expected_file_id else documents
                    )
                    citations = [
                        evidence
                        for row in recommendations
                        for evidence in _decode_json(row["data_json"]).get(
                            "supporting_evidence", [])
                        if evidence.get("source_type") == "document"
                    ]
                    if not any(
                            evidence.get("connector_id") == connector_id
                            and any(
                                document.get("external_file_id") == evidence.get("source_id")
                                and document.get("title") == evidence.get("source_name")
                                for document in citation_documents)
                            for evidence in citations):
                        raise ReadinessCheckFailed(
                            "no tenant recommendation cites an exact file ID/name "
                            "from this connector")
                print(
                    f"PASS: {provider} connector is active with read-only scopes; "
                    f"{len(documents)} document(s) have citation metadata"
                    + (" and exact advisor citations" if check_citations else ""))
            else:
                if state.get("status") != "REVOKED" or "token_envelope" in state:
                    raise ReadinessCheckFailed(
                        "connector is not revoked or its local credential envelope remains")
                for table in ("knowledge_documents", "knowledge_document_versions"):
                    count = connection.execute(
                        f'SELECT count(*) AS count FROM "{table}" '
                        "WHERE tenant_id=%s AND data_json->>'connector_id'=%s",
                        (tenant_id, connector_id),
                    ).fetchone()["count"]
                    if count:
                        raise ReadinessCheckFailed(
                            f"connector purge left {count} record(s) in {table}")
                print("PASS: revoked connector credentials and tenant index records are purged")
    except psycopg.Error as exc:
        raise ReadinessCheckFailed(
            f"connector readiness check failed ({type(exc).__name__})") from exc
    finally:
        connection.close()


def check_portable(*, env_file: Path, manifest_file: Path,
                   license_file: Path | None) -> None:
    from dotenv import dotenv_values

    from engine.portable.preflight import validate_portable_preflight
    from engine.portable.license_gate import (
        parse_public_keyring,
        validate_portable_license,
    )
    from engine.provisioning.manifest import load_manifest, manifest_digest

    env_file = env_file.resolve()
    manifest_file = manifest_file.resolve()
    if not env_file.is_file():
        raise ReadinessCheckFailed(f"portable env file not found: {env_file}")
    values = dotenv_values(env_file)
    validate_portable_preflight(
        project_root=ROOT,
        env_file=env_file,
        compose_file=ROOT / "deploy" / "compose.portable.yaml",
    )
    tenant_id = str(values.get("PORTABLE_TENANT_ID", "") or "").strip()
    data_dir = Path(str(values.get("FINESSE_DATA_DIR", "portable-runtime/data")))
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    signed_license = license_file.resolve() if license_file else data_dir / "license.json"
    keyring = parse_public_keyring(str(values.get("PORTABLE_LICENSE_KEYRING", "") or ""))
    claims = validate_portable_license(
        required=True,
        license_file=signed_license,
        public_key=str(values.get("PORTABLE_LICENSE_PUBLIC_KEY", "") or ""),
        keyring=keyring,
        tenant_id=tenant_id,
    )
    manifest = load_manifest(manifest_file)
    digest = manifest_digest(manifest)
    if (claims["pack_id"] != manifest.pack_id
            or claims["pack_version"] != manifest.version
            or claims["tier"] != manifest.tier
            or claims["manifest_sha256"] != digest):
        raise ReadinessCheckFailed(
            "signed license does not match the exact starter manifest and digest")
    print(
        f"PASS: encrypted-volume preflight, signed tenant license, and "
        f"{manifest.pack_id}@{manifest.version} manifest digest")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    checks = parser.add_subparsers(dest="check", required=True)

    postgres = checks.add_parser(
        "postgres", help="verify migrations, forced RLS, and rollback-only tenant isolation")
    postgres.add_argument("--confirm-staging", action="store_true")

    connector = checks.add_parser(
        "connector", help="read-only check of live connector metadata or revocation purge")
    connector.add_argument("--confirm-staging", action="store_true")
    connector.add_argument("--tenant-id", required=True)
    connector.add_argument("--connector-id", required=True)
    connector.add_argument("--provider", choices=("gdrive", "sharepoint"), required=True)
    connector.add_argument(
        "--scope-profile",
        choices=("read_only_all", "user_files", "all_readonly"),
    )
    connector.add_argument("--phase", choices=("active", "purged"), required=True)
    connector.add_argument("--expected-file-id")
    connector.add_argument("--minimum-versions", type=int, default=1)
    connector.add_argument("--check-citations", action="store_true")

    portable = checks.add_parser(
        "portable", help="verify encrypted SSD preflight and signed pack entitlement")
    portable.add_argument(
        "--env-file", type=Path, default=ROOT / ".env.portable")
    portable.add_argument(
        "--manifest", type=Path, default=ROOT / "packs" / "starter_growth" / "manifest.json")
    portable.add_argument("--license-file", type=Path)

    args = parser.parse_args()
    try:
        if args.check == "postgres":
            check_postgres(args.confirm_staging)
        elif args.check == "connector":
            if args.minimum_versions < 1:
                raise ReadinessCheckFailed("--minimum-versions must be at least one")
            check_connector(
                confirm_staging=args.confirm_staging,
                tenant_id=args.tenant_id,
                connector_id=args.connector_id,
                provider=args.provider,
                scope_profile=args.scope_profile,
                phase=args.phase,
                expected_file_id=args.expected_file_id,
                minimum_versions=args.minimum_versions,
                check_citations=args.check_citations,
            )
        else:
            check_portable(
                env_file=args.env_file,
                manifest_file=args.manifest,
                license_file=args.license_file,
            )
        return 0
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"Pilot readiness check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
