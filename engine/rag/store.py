"""
Vector store — Qdrant (embedded now, server later), with a pure-python fallback
so the engine boots even before qdrant-client is installed.

The vector collection is shared infrastructure, but each point carries explicit
lane and sensitivity metadata. The retriever enforces authorization before any
stored text is returned to a caller.
"""
from __future__ import annotations

import math
import re
import uuid
from typing import List, Optional

from ..config import cfg
from .embeddings import embedder


class _MemoryBackend:
    """Cosine-sim brute force. Fine for dev / small vaults; swap to Qdrant for scale."""
    def __init__(self):
        self._pts: list[tuple[str, list[float], dict]] = []

    def upsert(self, ids, vecs, payloads):
        for i, v, p in zip(ids, vecs, payloads):
            self._pts = [x for x in self._pts if x[0] != i]
            self._pts.append((i, v, p))

    def search(self, vec, limit, flt=None):
        def cos(a, b):
            dot = sum(x * y for x, y in zip(a, b))
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(y * y for y in b)) or 1.0
            return dot / (na * nb)
        cand = self._pts
        if flt:
            exact = {key: value for key, value in flt.items()
                     if key not in {"sensitivity_allowed", "acl_principal_ids",
                                    "is_active"}}
            cand = [x for x in cand if all(x[2].get(k) == v for k, v in exact.items())]
            if flt.get("sensitivity_allowed"):
                allowed = set(flt["sensitivity_allowed"])
                cand = [x for x in cand if x[2].get("sensitivity") in allowed]
            if flt.get("is_active") is True:
                cand = [x for x in cand if x[2].get("is_active", True) is True]
            if "acl_principal_ids" in flt:
                principals = set(flt["acl_principal_ids"])
                cand = [x for x in cand if not x[2].get("acl_restricted", False)
                        or bool(principals.intersection(x[2].get("acl_principal_ids", [])))]
        scored = sorted(((cos(vec, v), p) for _, v, p in cand), key=lambda t: -t[0])
        return [(s, p) for s, p in scored[:limit]]

    def count(self, tenant_id: str):
        return sum(1 for _, _, payload in self._pts
                   if payload.get("tenant_id") == tenant_id)

    def legacy_ids(self):
        valid_lanes = {"coding", "prompt", "marketing", "bizdev", "exec",
                       "general", "security", "shared", "global"}
        valid_sensitivity = {"public", "internal", "confidential", "restricted"}
        return [point_id for point_id, _, payload in self._pts
                if payload.get("lane") not in valid_lanes
                or payload.get("sensitivity") not in valid_sensitivity]

    def delete(self, ids):
        id_set = set(ids)
        before = len(self._pts)
        self._pts = [point for point in self._pts if point[0] not in id_set]
        return before - len(self._pts)

    def delete_tenant(self, tenant_id: str):
        return self.delete([point_id for point_id, _, payload in self._pts
                            if payload.get("tenant_id", "default") == tenant_id])


class VectorStore:
    def __init__(self):
        self.name = cfg.QDRANT_COLLECTION
        self._client = None
        self._mem: Optional[_MemoryBackend] = None
        self._ready = False
        self._hybrid = False

    async def init(self):
        if self._ready:
            return
        try:
            from qdrant_client import AsyncQdrantClient
            from qdrant_client.models import Distance, PayloadSchemaType, VectorParams
            if cfg.QDRANT_URL:
                self._client = AsyncQdrantClient(
                    url=cfg.QDRANT_URL, api_key=cfg.QDRANT_API_KEY or None)
            else:
                self._client = AsyncQdrantClient(path=cfg.QDRANT_PATH)
            existing = [c.name for c in (await self._client.get_collections()).collections]
            if cfg.QDRANT_HYBRID_ENABLED:
                if not cfg.QDRANT_URL:
                    raise RuntimeError("native hybrid search requires a remote Qdrant service")
                if cfg.QDRANT_FUSION not in {"RRF", "DBSF"}:
                    raise RuntimeError("QDRANT_FUSION must be RRF or DBSF")
                info = await self._client.info()
                version = getattr(info, "version", "")
                parts = tuple(int(part) for part in re.findall(r"\d+", version)[:3])
                if parts < (1, 15, 3):
                    raise RuntimeError("native hybrid search requires Qdrant 1.15.3 or newer")
                if self.name not in existing:
                    from qdrant_client.models import Modifier, SparseVectorParams
                    await self._client.create_collection(
                        self.name,
                        vectors_config={"dense": VectorParams(
                            size=embedder.dim, distance=Distance.COSINE)},
                        sparse_vectors_config={"bm25": SparseVectorParams(
                            modifier=Modifier.IDF)},
                    )
                else:
                    collection = await self._client.get_collection(self.name)
                    configured = collection.config.params.vectors
                    if not isinstance(configured, dict) or "dense" not in configured:
                        raise RuntimeError(
                            "existing collection uses unnamed vectors; set a new "
                            "QDRANT_COLLECTION and reindex before enabling hybrid mode")
                    sparse = collection.config.params.sparse_vectors or {}
                    if "bm25" not in sparse:
                        raise RuntimeError(
                            "existing collection has no bm25 sparse vector; migrate/reindex first")
                self._hybrid = True
            elif self.name not in existing:
                await self._client.create_collection(
                    self.name,
                    vectors_config=VectorParams(size=embedder.dim, distance=Distance.COSINE),
                )
            for field_name in ("tenant_id", "lane", "sensitivity"):
                try:
                    await self._client.create_payload_index(
                        collection_name=self.name,
                        field_name=field_name,
                        field_schema=PayloadSchemaType.KEYWORD,
                        wait=True,
                    )
                except Exception as exc:  # noqa: BLE001
                    # Qdrant returns 409 when an identical index already exists.
                    if getattr(exc, "status_code", None) != 409:
                        raise
            for field_name, field_schema in (
                    ("is_active", PayloadSchemaType.BOOL),
                    ("acl_restricted", PayloadSchemaType.BOOL),
                    ("acl_principal_ids", PayloadSchemaType.KEYWORD),
                    ("doc_id", PayloadSchemaType.KEYWORD)):
                try:
                    await self._client.create_payload_index(
                        collection_name=self.name, field_name=field_name,
                        field_schema=field_schema, wait=True)
                except Exception as exc:  # noqa: BLE001
                    if getattr(exc, "status_code", None) != 409:
                        raise
            await self._backfill_security_payloads()
        except Exception as e:  # noqa: BLE001
            if (cfg.ENV == "production" and cfg.QDRANT_URL) or cfg.QDRANT_HYBRID_ENABLED:
                raise RuntimeError("configured production Qdrant is unavailable") from e
            print(f"[store] Qdrant unavailable ({e}); using in-memory backend")
            self._client = None
            self._mem = _MemoryBackend()
        self._ready = True

    async def upsert(self, texts: List[str], payloads: List[dict],
                     ids: Optional[List[str]] = None):
        if len(texts) != len(payloads):
            raise ValueError("every vector text must have exactly one payload")
        if ids is not None and len(ids) != len(texts):
            raise ValueError("vector ids must match the number of texts")
        allowed_lanes = {"coding", "prompt", "marketing", "bizdev", "exec",
                         "general", "security", "shared", "global"}
        allowed_sensitivity = {"public", "internal", "confidential", "restricted"}
        for payload in payloads:
            if payload.get("lane") not in allowed_lanes:
                raise ValueError("vector payload requires a recognized lane")
            if payload.get("sensitivity") not in allowed_sensitivity:
                raise ValueError("vector payload requires a recognized sensitivity")
            tenant_id = payload.get("tenant_id")
            if not isinstance(tenant_id, str) or not tenant_id.strip():
                raise ValueError("vector payload requires an explicit tenant_id")
            if payload.get("owner") and not payload.get("owner_sub"):
                payload["owner_sub"] = payload["owner"]
            payload.setdefault("is_active", True)
            payload.setdefault("acl_principal_ids", [])
            if not isinstance(payload["acl_principal_ids"], list):
                raise ValueError("acl_principal_ids must be a list")
            owner_scoped = payload.get("source") in {
                "memory", "vault_injected", "prompt", "hub_idea", "pdf", "docx",
                "txt", "md", "csv", "xlsx", "xlsm", "file"}
            if owner_scoped and payload.get("owner"):
                payload.setdefault("acl_restricted", True)
                payload["acl_principal_ids"] = list(set(
                    payload["acl_principal_ids"] + [payload["owner"]]))
            else:
                payload.setdefault("acl_restricted", False)
        await self.init()
        vecs: list[list[float] | None] = [None] * len(texts)
        positions_by_scope: dict[tuple[str, str], list[int]] = {}
        for index, payload in enumerate(payloads):
            positions_by_scope.setdefault(
                (payload["tenant_id"], payload["sensitivity"]), []).append(index)
        for (tenant_id, sensitivity), positions in positions_by_scope.items():
            embedded = await embedder.embed(
                [texts[index] for index in positions], tenant_id=tenant_id,
                sensitivity=sensitivity)
            for index, vector in zip(positions, embedded):
                vecs[index] = vector
        complete_vecs = [vector for vector in vecs if vector is not None]
        if len(complete_vecs) != len(texts):
            raise RuntimeError("embedding backend returned an incomplete vector batch")
        ids = ids or [str(uuid.uuid4()) for _ in texts]
        for p, t in zip(payloads, texts):
            p.setdefault("text", t)
        if self._client is not None:
            from qdrant_client.models import PointStruct
            if self._hybrid:
                from qdrant_client.models import Document
                pts = [PointStruct(
                    id=point_id,
                    vector={"dense": vector,
                            "bm25": Document(text=text, model="Qdrant/bm25")},
                    payload=payload,
                ) for point_id, vector, text, payload
                    in zip(ids, complete_vecs, texts, payloads)]
            else:
                pts = [PointStruct(id=i, vector=v, payload=p)
                       for i, v, p in zip(ids, complete_vecs, payloads)]
            await self._client.upsert(self.name, points=pts)
        else:
            self._mem.upsert(ids, complete_vecs, payloads)
        return ids

    async def search(self, query: str, limit: int = 6, flt: Optional[dict] = None,
                     sensitivity: str = "confidential", tenant_id: str | None = None):
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required for vector search")
        await self.init()
        qv = await embedder.embed_one(
            query, tenant_id=tenant_id, sensitivity=sensitivity)
        scoped_filter = dict(flt or {})
        scoped_filter["tenant_id"] = tenant_id
        if self._client is not None:
            from qdrant_client.models import (
                FieldCondition,
                Filter,
                MatchAny,
                MatchValue,
                MinShould,
            )
            exact = {key: value for key, value in scoped_filter.items()
                     if key not in {"sensitivity_allowed", "acl_principal_ids", "is_active"}}
            must = [FieldCondition(key=k, match=MatchValue(value=v))
                    for k, v in exact.items()]
            if scoped_filter.get("sensitivity_allowed"):
                must.append(FieldCondition(
                    key="sensitivity", match=MatchAny(any=scoped_filter["sensitivity_allowed"])))
            if scoped_filter.get("is_active") is True:
                must.append(FieldCondition(key="is_active", match=MatchValue(value=True)))
            conditions = [FieldCondition(key="acl_restricted", match=MatchValue(value=False))]
            principals = scoped_filter.get("acl_principal_ids", [])
            if principals:
                conditions.append(FieldCondition(
                    key="acl_principal_ids", match=MatchAny(any=principals)))
            qfilter = Filter(must=must, min_should=MinShould(min_count=1, conditions=conditions))
            if self._hybrid:
                from qdrant_client.models import Document, Fusion, FusionQuery, Prefetch
                fusion = (Fusion.RRF if cfg.QDRANT_FUSION == "RRF" else Fusion.DBSF)
                candidate_limit = max(50, limit)
                res = await self._client.query_points(
                    collection_name=self.name,
                    prefetch=[
                        Prefetch(query=qv, using="dense", limit=candidate_limit,
                                 filter=qfilter),
                        Prefetch(query=Document(text=query, model="Qdrant/bm25"),
                                 using="bm25", limit=candidate_limit, filter=qfilter),
                    ],
                    query=FusionQuery(fusion=fusion), query_filter=qfilter,
                    limit=limit, with_payload=True,
                )
                return [(point.score, point.payload or {}) for point in res.points]
            if hasattr(self._client, "query_points"):
                res = await self._client.query_points(
                    collection_name=self.name, query=qv, query_filter=qfilter,
                    limit=limit, with_payload=True,
                )
                return [(point.score, point.payload or {}) for point in res.points]
            # qdrant-client < 1.10 compatibility fallback.
            res = await self._client.search(self.name, query_vector=qv, limit=limit,
                                            query_filter=qfilter)
            return [(r.score, r.payload) for r in res]
        return self._mem.search(qv, limit, scoped_filter)

    async def _backfill_security_payloads(self) -> None:
        """Give legacy points safe active and owner ACL defaults before querying them."""
        if self._client is None:
            return
        from qdrant_client.models import PointIdsList
        owner_scoped = {"memory", "vault_injected", "prompt", "hub_idea", "pdf", "docx",
                        "txt", "md", "csv", "xlsx", "xlsm", "file"}
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.name, limit=256, offset=offset,
                with_payload=True, with_vectors=False)
            for point in points:
                payload = point.payload or {}
                updates = {}
                if "is_active" not in payload:
                    updates["is_active"] = True
                if payload.get("source") in {"gdrive", "sharepoint"}:
                    updates["acl_restricted"] = True
                    updates.setdefault("acl_principal_ids", payload.get("acl_principal_ids", []))
                if ("acl_restricted" not in payload
                        and payload.get("source") not in {"gdrive", "sharepoint"}):
                    owner = payload.get("owner") or payload.get("injected_by")
                    restricted = payload.get("source") in owner_scoped and bool(owner)
                    updates["acl_restricted"] = restricted
                    updates["acl_principal_ids"] = [owner] if restricted else []
                if updates:
                    await self._client.set_payload(
                        collection_name=self.name, payload=updates,
                        points=PointIdsList(points=[point.id]), wait=True)
            if offset is None:
                break

    async def deactivate_points(self, point_ids: list[str | int]) -> None:
        """Immediately remove old document versions from searchable results."""
        if not point_ids:
            return
        await self.init()
        if self._client is None:
            selected = set(point_ids)
            for index, (point_id, vector, payload) in enumerate(self._mem._pts):
                if point_id in selected:
                    self._mem._pts[index] = (point_id, vector, {**payload, "is_active": False})
            return
        from qdrant_client.models import PointIdsList
        for offset in range(0, len(point_ids), 256):
            await self._client.set_payload(
                collection_name=self.name, payload={"is_active": False},
                points=PointIdsList(points=point_ids[offset:offset + 256]), wait=True)

    async def delete_points(self, point_ids: list[str | int]) -> int:
        if not point_ids:
            return 0
        await self.init()
        if self._client is None:
            return self._mem.delete(point_ids)
        from qdrant_client.models import PointIdsList
        for offset in range(0, len(point_ids), 256):
            await self._client.delete(
                collection_name=self.name,
                points_selector=PointIdsList(points=point_ids[offset:offset + 256]),
                wait=True)
        return len(point_ids)

    async def update_point_metadata(self, point_ids: list[str | int],
                                    payload: dict) -> None:
        if not point_ids or not payload:
            return
        await self.init()
        if self._client is None:
            selected = set(point_ids)
            for index, (point_id, vector, current) in enumerate(self._mem._pts):
                if point_id in selected:
                    self._mem._pts[index] = (point_id, vector, {**current, **payload})
            return
        from qdrant_client.models import PointIdsList
        for offset in range(0, len(point_ids), 256):
            await self._client.set_payload(
                collection_name=self.name, payload=payload,
                points=PointIdsList(points=point_ids[offset:offset + 256]), wait=True)

    async def update_point_acl(self, point_ids: list[str | int],
                               acl_principal_ids: list[str], *,
                               acl_restricted: bool | None = None) -> None:
        await self.update_point_metadata(point_ids, {
            "acl_principal_ids": acl_principal_ids,
            "acl_restricted": (bool(acl_principal_ids) if acl_restricted is None
                               else acl_restricted),
        })

    async def count(self, tenant_id: str) -> int:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id is required for vector count")
        await self.init()
        if self._client is not None:
            from qdrant_client.models import FieldCondition, Filter, MatchValue
            tenant_filter = Filter(must=[FieldCondition(
                key="tenant_id", match=MatchValue(value=tenant_id))])
            return (await self._client.count(
                collection_name=self.name, count_filter=tenant_filter)).count
        return self._mem.count(tenant_id)

    async def audit_legacy_points(self) -> list[str | int]:
        """Return IDs of points missing recognized lane or sensitivity metadata."""
        await self.init()
        if self._client is None:
            return self._mem.legacy_ids()
        valid_lanes = {"coding", "prompt", "marketing", "bizdev", "exec",
                       "general", "security", "shared", "global"}
        valid_sensitivity = {"public", "internal", "confidential", "restricted"}
        legacy_ids = []
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.name, limit=256, offset=offset,
                with_payload=True, with_vectors=False)
            for point in points:
                payload = point.payload or {}
                if (payload.get("lane") not in valid_lanes
                        or payload.get("sensitivity") not in valid_sensitivity):
                    legacy_ids.append(point.id)
            if offset is None:
                return legacy_ids

    async def purge_legacy_points(self) -> int:
        """Delete only points flagged by audit_legacy_points and return the count."""
        await self.init()
        legacy_ids = await self.audit_legacy_points()
        if not legacy_ids:
            return 0
        if self._client is None:
            return self._mem.delete(legacy_ids)
        from qdrant_client.models import PointIdsList
        for start in range(0, len(legacy_ids), 256):
            await self._client.delete(
                collection_name=self.name,
                points_selector=PointIdsList(points=legacy_ids[start:start + 256]))
        return len(legacy_ids)

    async def delete_tenant(self, tenant_id: str) -> int:
        if not tenant_id:
            raise ValueError("tenant_id is required")
        await self.init()
        if self._client is None:
            return self._mem.delete_tenant(tenant_id)
        from qdrant_client.models import (
            FieldCondition,
            Filter,
            MatchValue,
            PointIdsList,
        )
        scoped = Filter(must=[FieldCondition(key="tenant_id", match=MatchValue(value=tenant_id))])
        point_ids = []
        offset = None
        while True:
            points, offset = await self._client.scroll(
                collection_name=self.name, scroll_filter=scoped, limit=256, offset=offset,
                with_payload=False, with_vectors=False)
            point_ids.extend(point.id for point in points)
            if offset is None:
                break
        for start in range(0, len(point_ids), 256):
            await self._client.delete(
                collection_name=self.name,
                points_selector=PointIdsList(points=point_ids[start:start + 256]))
        return len(point_ids)

    def backend_name(self) -> str:
        return "qdrant" if self._client is not None else "memory"


store = VectorStore()
