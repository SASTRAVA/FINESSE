"""Tenant-scoped document version records and searchable-point lifecycle."""
from __future__ import annotations

import asyncio
import hashlib
import time

from ..db.storage import PlatformStorage, storage
from .store import VectorStore, store


class DocumentLifecycle:
    def __init__(self, repository: PlatformStorage = storage,
                 vector_store: VectorStore = store):
        self.repository, self.vector_store = repository, vector_store
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _lock(self, tenant_id: str, doc_id: str) -> asyncio.Lock:
        key = (tenant_id, doc_id)
        return self._locks.setdefault(key, asyncio.Lock())

    @staticmethod
    def document_id(tenant_id: str, source_type: str, external_id: str,
                    connector_id: str | None = None) -> str:
        identity = f"{tenant_id}\0{source_type}\0"
        if connector_id:
            identity += f"{connector_id}\0"
        value = f"{identity}{external_id}".encode("utf-8")
        return hashlib.sha256(value).hexdigest()[:32]

    async def index(self, text: str, chunks: list[str], *, tenant_id: str,
                    source_type: str, external_id: str, title: str, lane: str,
                    sensitivity: str, actor: str, source_label: str | None = None,
                    acl_principal_ids: list[str] | None = None,
                    connector_id: str | None = None,
                    source_metadata: dict | None = None) -> dict:
        if not chunks:
            raise ValueError("documents must contain at least one chunk")
        provider_document = source_type in {"GDRIVE", "SHAREPOINT"}
        if provider_document and not connector_id:
            raise ValueError("connector_id is required for provider documents")
        metadata = (self._source_metadata(source_metadata or {}, external_id)
                    if provider_document else {})
        doc_id = self.document_id(tenant_id, source_type, external_id,
                                  connector_id if provider_document else None)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        principals = sorted(set(acl_principal_ids or []))
        acl_restricted = provider_document or bool(principals)
        async with self._lock(tenant_id, doc_id):
            existing = self.repository.get("knowledge_documents", tenant_id, doc_id)
            if (existing and existing.get("status") == "ACTIVE"
                    and existing.get("content_sha256") == digest):
                current_version = int(existing.get("current_version", 0))
                version_key = f"{doc_id}:v{current_version}"
                version_record = self.repository.get(
                    "knowledge_document_versions", tenant_id, version_key) or {}
                point_ids = version_record.get("qdrant_point_ids", [])
                payload_updates = {}
                if existing.get("acl_principal_ids", []) != principals or (
                        existing.get("acl_restricted") != acl_restricted):
                    payload_updates.update({
                        "acl_principal_ids": principals,
                        "acl_restricted": acl_restricted,
                    })
                    existing["acl_principal_ids"] = principals
                    existing["acl_restricted"] = acl_restricted
                new_metadata = {"title": title}
                if provider_document:
                    new_metadata.update({"connector_id": connector_id, **metadata})
                if any(existing.get(key) != value for key, value in new_metadata.items()):
                    payload_updates.update(new_metadata)
                    existing.update(new_metadata)
                    version_record.update(new_metadata)
                if payload_updates:
                    await self.vector_store.update_point_metadata(point_ids, payload_updates)
                    existing["updated_at"] = time.time()
                    self.repository.put("knowledge_documents", tenant_id, doc_id, existing)
                    if version_record:
                        self.repository.put(
                            "knowledge_document_versions", tenant_id, version_key, version_record)
                return {**existing, "unchanged": True}
            version = int(existing.get("current_version", 0) if existing else 0) + 1
            previous_version = int(existing.get("current_version", 0) if existing else 0)
            payloads = [{
                "doc_id": doc_id, "document_id": doc_id, "version": version,
                "title": title, "source": source_label or source_type.lower(),
                "source_type": source_type,
                "tenant_id": tenant_id, "lane": lane, "sensitivity": sensitivity,
                "is_active": True, "acl_principal_ids": principals,
                "acl_restricted": acl_restricted, "owner": actor,
                **({"connector_id": connector_id, **metadata} if provider_document else {}),
                "chunk": position, "n_chunks": len(chunks),
            } for position in range(len(chunks))]
            point_ids = await self.vector_store.upsert(chunks, payloads)
            version_record = {"doc_id": doc_id, "version": version,
                              "tenant_id": tenant_id, "content_sha256": digest,
                              "chunk_count": len(chunks), "qdrant_point_ids": point_ids,
                              "indexed_at": time.time(), "status": "ACTIVE",
                              **({"connector_id": connector_id, **metadata}
                                 if provider_document else {})}
            self.repository.put("knowledge_document_versions", tenant_id,
                                f"{doc_id}:v{version}", version_record)
            record = {
                "doc_id": doc_id, "tenant_id": tenant_id, "source_type": source_type,
                "external_id": external_id, "title": title, "lane": lane,
                "sensitivity": sensitivity, "current_version": version,
                "content_sha256": digest, "acl_principal_ids": principals,
                "acl_restricted": acl_restricted,
                **({"connector_id": connector_id, **metadata} if provider_document else {}),
                "status": "ACTIVE", "updated_at": time.time(),
                "deleted_at": None, "indexed_by": actor,
            }
            self.repository.put("knowledge_documents", tenant_id, doc_id, record)
            if previous_version:
                previous = self.repository.get(
                    "knowledge_document_versions", tenant_id,
                    f"{doc_id}:v{previous_version}")
                if previous:
                    await self.vector_store.deactivate_points(previous.get(
                        "qdrant_point_ids", []))
                    previous["status"] = "SUPERSEDED"
                    previous["superseded_at"] = time.time()
                    self.repository.put("knowledge_document_versions", tenant_id,
                                        f"{doc_id}:v{previous_version}", previous)
            return {**record, "point_ids": point_ids, "unchanged": False}

    @staticmethod
    def _source_metadata(metadata: dict, external_id: str) -> dict:
        allowed = {"external_file_id", "external_url", "last_modified"}
        if set(metadata) - allowed:
            raise ValueError("unsupported provider source metadata")
        file_id = metadata.get("external_file_id", external_id)
        if not isinstance(file_id, str) or not file_id or len(file_id) > 512:
            raise ValueError("provider file ID must be 1-512 characters")
        result = {"external_file_id": file_id}
        for key in ("external_url", "last_modified"):
            value = metadata.get(key)
            if value is not None and (not isinstance(value, str) or len(value) > 2048):
                raise ValueError(f"{key} must be a bounded string")
            result[key] = value
        return result

    async def purge_connector(self, tenant_id: str, provider: str,
                              connector_id: str) -> dict:
        if not tenant_id or not connector_id:
            raise ValueError("tenant_id and connector_id are required")
        source_type = {"gdrive": "GDRIVE", "sharepoint": "SHAREPOINT"}.get(
            provider.casefold())
        if source_type is None:
            raise ValueError("unsupported connector provider")
        documents_deleted = versions_deleted = vectors_deleted = 0
        after_doc = ""
        while True:
            docs = self.repository.list_items_page(
                "knowledge_documents", tenant_id, after_record_id=after_doc)
            if not docs:
                break
            for doc_id, document in docs:
                after_doc = doc_id
                if (document.get("source_type") != source_type
                        or (document.get("connector_id") != connector_id
                            and document.get("indexed_by") != f"connector:{connector_id}")):
                    continue
                document["status"] = "PURGING"
                document["updated_at"] = time.time()
                self.repository.put("knowledge_documents", tenant_id, doc_id, document)
                after_version = ""
                while True:
                    versions = self.repository.list_items_page(
                        "knowledge_document_versions", tenant_id,
                        after_record_id=after_version,
                        record_prefix=f"{doc_id}:v")
                    if not versions:
                        break
                    for version_id, version_record in versions:
                        after_version = version_id
                        if version_record.get("doc_id") != doc_id:
                            continue
                        point_ids = version_record.get("qdrant_point_ids", [])
                        await self.vector_store.deactivate_points(point_ids)
                        vectors_deleted += await self.vector_store.delete_points(point_ids)
                        self.repository.delete(
                            "knowledge_document_versions", tenant_id, version_id)
                        versions_deleted += 1
                self.repository.delete("knowledge_documents", tenant_id, doc_id)
                documents_deleted += 1
            if len(docs) < 500:
                break
        return {
            "documents_deleted": documents_deleted,
            "versions_deleted": versions_deleted,
            "vectors_deleted": vectors_deleted,
        }

    def get(self, tenant_id: str, doc_id: str) -> dict | None:
        return self.repository.get("knowledge_documents", tenant_id, doc_id)

    async def tombstone(self, tenant_id: str, doc_id: str, actor: str) -> dict:
        async with self._lock(tenant_id, doc_id):
            record = self.get(tenant_id, doc_id)
            if not record:
                raise KeyError("document not found")
            if record.get("status") == "TOMBSTONED":
                return {"doc_id": doc_id, "status": "TOMBSTONED", "deleted_points": 0}
            record.update({"status": "TOMBSTONED", "deleted_at": time.time(),
                           "deleted_by": actor, "updated_at": time.time()})
            # Durable tombstone is written first; the searchable active flag is
            # cleared before physical deletion so stale chunks cannot be returned.
            self.repository.put("knowledge_documents", tenant_id, doc_id, record)
            version = int(record.get("current_version", 0))
            version_record = self.repository.get(
                "knowledge_document_versions", tenant_id, f"{doc_id}:v{version}")
            point_ids = (version_record or {}).get("qdrant_point_ids", [])
            await self.vector_store.deactivate_points(point_ids)
            deleted = await self.vector_store.delete_points(point_ids)
            if version_record:
                version_record["status"] = "TOMBSTONED"
                self.repository.put("knowledge_document_versions", tenant_id,
                                    f"{doc_id}:v{version}", version_record)
            return {"doc_id": doc_id, "status": "TOMBSTONED", "deleted_points": deleted}


document_lifecycle = DocumentLifecycle()
