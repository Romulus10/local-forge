"""Offline local RAG: document chunking, local embeddings with offline fallback, and Qdrant/in-memory vector store."""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

logger = logging.getLogger(__name__)

_INDEXABLE_SUFFIXES = {
    ".md", ".txt", ".py", ".ts", ".tsx", ".js", ".jsx", ".json", ".yaml", ".yml",
    ".toml", ".csv", ".html", ".xml", ".ini", ".cfg", ".go", ".rs", ".java", ".cs",
    ".sql", ".sh",
}
_MAX_FILE_BYTES = 256_000


def chunk_text(text: str, chunk_size: int = 800, overlap: int = 120) -> list[str]:
    """Split text into overlapping character chunks."""
    if not text or not text.strip():
        return []
    if chunk_size <= overlap:
        raise ValueError("chunk_size must be greater than overlap")
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(start + chunk_size, n)
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= n:
            break
        start = end - overlap
    return chunks


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class LocalHashEmbedder:
    """100% offline deterministic hashed bag-of-tokens/trigrams embedder (zero external deps/network)."""

    def __init__(self, dims: int = 256) -> None:
        self.dims = max(16, dims)

    def _embed_one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        tokens = re.findall(r"[a-z0-9_]{2,}", (text or "").lower())
        for tok in tokens:
            h = int(hashlib.blake2b(tok.encode("utf-8"), digest_size=4).hexdigest(), 16)
            vec[h % self.dims] += 1.0
            if len(tok) >= 4:
                for i in range(len(tok) - 2):
                    tri = tok[i : i + 3]
                    ht = int(hashlib.blake2b(tri.encode("utf-8"), digest_size=4).hexdigest(), 16)
                    vec[ht % self.dims] += 0.35
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]


class LocalEmbeddingClient:
    """Calls local llama.cpp /v1/embeddings endpoint (100% offline) with LocalHashEmbedder fallback."""

    def __init__(
        self,
        base_url: str = "http://llama-cpp:8080/v1",
        model: str = "local-embed",
        fallback_to_hash: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fallback_to_hash = fallback_to_hash
        self._hash_fallback = LocalHashEmbedder()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    f"{self.base_url}/embeddings",
                    json={"model": self.model, "input": texts},
                )
                resp.raise_for_status()
                data = resp.json()
                return [item["embedding"] for item in data["data"]]
        except Exception as exc:
            if not self.fallback_to_hash:
                raise
            logger.debug("Local /v1/embeddings unavailable (%s); falling back to LocalHashEmbedder.", exc)
            return await self._hash_fallback.embed(texts)


@dataclass
class VectorHit:
    id: str
    score: float
    text: str
    metadata: dict[str, Any]


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class InMemoryVectorStore:
    """In-process cosine-similarity vector store (used as fallback & for unit tests)."""

    def __init__(self) -> None:
        self._items: list[tuple[str, list[float], str, dict[str, Any]]] = []

    async def upsert(self, doc_id: str, vector: list[float], text: str, metadata: dict[str, Any]) -> None:
        self._items = [it for it in self._items if it[0] != doc_id]
        self._items.append((doc_id, vector, text, metadata))

    async def delete_by_source(self, project_id: int, source_path: str) -> None:
        self._items = [
            it
            for it in self._items
            if not (it[3].get("project_id") == project_id and it[3].get("source_path") == source_path)
        ]

    async def search(
        self, query_vector: list[float], limit: int = 5, project_id: int | None = None
    ) -> list[VectorHit]:
        hits: list[VectorHit] = []
        for doc_id, vec, text, meta in self._items:
            if project_id is not None and meta.get("project_id") != project_id:
                continue
            score = _cosine_similarity(query_vector, vec)
            hits.append(VectorHit(id=doc_id, score=score, text=text, metadata=meta))
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]


class QdrantVectorStore:
    """HTTP client for a local Qdrant container (http://qdrant:6333)."""

    def __init__(self, base_url: str = "http://qdrant:6333", collection: str = "local_forge_docs") -> None:
        self.base_url = base_url.rstrip("/")
        self.collection = collection

    async def ensure_collection(self, vector_size: int) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(f"{self.base_url}/collections/{self.collection}")
            if r.status_code == 200:
                return
            create_resp = await client.put(
                f"{self.base_url}/collections/{self.collection}",
                json={"vectors": {"size": vector_size, "distance": "Cosine"}},
            )
            create_resp.raise_for_status()

    async def upsert(self, doc_id: str, vector: list[float], text: str, metadata: dict[str, Any]) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.put(
                f"{self.base_url}/collections/{self.collection}/points",
                json={
                    "points": [
                        {
                            "id": doc_id,
                            "vector": vector,
                            "payload": {"text": text, **metadata},
                        }
                    ]
                },
            )
            resp.raise_for_status()

    async def delete_by_source(self, project_id: int, source_path: str) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.base_url}/collections/{self.collection}/points/delete",
                json={
                    "filter": {
                        "must": [
                            {"key": "project_id", "match": {"value": project_id}},
                            {"key": "source_path", "match": {"value": source_path}},
                        ]
                    }
                },
            )
            if resp.status_code == 404:
                return
            resp.raise_for_status()

    async def search(
        self, query_vector: list[float], limit: int = 5, project_id: int | None = None
    ) -> list[VectorHit]:
        body: dict[str, Any] = {"vector": query_vector, "limit": limit, "with_payload": True}
        if project_id is not None:
            body["filter"] = {"must": [{"key": "project_id", "match": {"value": project_id}}]}
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.base_url}/collections/{self.collection}/points/search",
                json=body,
            )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            results = resp.json().get("result", [])
            return [
                VectorHit(
                    id=str(r["id"]),
                    score=float(r.get("score", 0.0)),
                    text=r.get("payload", {}).get("text", ""),
                    metadata=r.get("payload", {}),
                )
                for r in results
            ]


_in_memory_store: InMemoryVectorStore | None = None


def get_vector_store() -> InMemoryVectorStore | QdrantVectorStore:
    from .config import settings

    global _in_memory_store
    if settings.qdrant_url:
        return QdrantVectorStore(base_url=settings.qdrant_url, collection=settings.rag_collection)
    if _in_memory_store is None:
        _in_memory_store = InMemoryVectorStore()
    return _in_memory_store


def get_default_embedder() -> Embedder:
    from .config import settings

    if not settings.embedding_base_url:
        return LocalHashEmbedder()
    return LocalEmbeddingClient(
        base_url=settings.embedding_base_url,
        model=settings.embedding_model,
        fallback_to_hash=True,
    )


def reset_rag_store() -> None:
    """Reset the in-memory vector store (primarily for test isolation)."""
    global _in_memory_store
    _in_memory_store = InMemoryVectorStore()


async def index_document(
    text: str,
    source_path: str,
    project_id: int,
    embedder: Embedder,
    store: InMemoryVectorStore | QdrantVectorStore,
) -> int:
    """Chunk, embed, ensure collection exists, and upsert a document into the vector store."""
    chunks = chunk_text(text)
    if not chunks:
        return 0
    vectors = await embedder.embed(chunks)
    if not vectors:
        return 0
    if hasattr(store, "ensure_collection"):
        await store.ensure_collection(len(vectors[0]))
    for idx, (chunk, vec) in enumerate(zip(chunks, vectors)):
        doc_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{project_id}:{source_path}:{idx}"))
        await store.upsert(
            doc_id=doc_id,
            vector=vec,
            text=chunk,
            metadata={"project_id": project_id, "source_path": source_path, "chunk_index": idx},
        )
    return len(chunks)


def _iter_indexable_files(root: Path, max_files: int = 200) -> list[Path]:
    from .repomap import IGNORE_DIRS

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in sorted(dirnames)
            if d not in IGNORE_DIRS and not d.startswith(".")
        ]
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            p = Path(dirpath) / fname
            if p.suffix.lower() not in _INDEXABLE_SUFFIXES:
                continue
            try:
                if p.stat().st_size > _MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            files.append(p)
            if len(files) >= max_files:
                return files
    return files


async def index_project_workspace(
    project_id: int,
    embedder: Embedder | None = None,
    store: InMemoryVectorStore | QdrantVectorStore | None = None,
) -> dict[str, int]:
    """Walk supported text/doc files in a project, skip unchanged SHA-1 hashes, and index into vector store."""
    from .db import get_conn, utc_now

    with get_conn() as conn:
        proj = conn.execute("SELECT path FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not proj:
            raise ValueError(f"Project {project_id} not found")
        root = Path(proj["path"]).resolve()
        existing_rows = conn.execute(
            "SELECT source_path, content_hash, chunk_count FROM rag_documents WHERE project_id = ?",
            (project_id,),
        ).fetchall()
    existing_map = {r["source_path"]: (r["content_hash"], int(r["chunk_count"])) for r in existing_rows}

    if not root.exists():
        return {"indexed_files": 0, "skipped_files": 0, "total_chunks": 0}

    active_embedder = embedder or get_default_embedder()
    active_store = store or get_vector_store()

    indexed_files = 0
    skipped_files = 0
    total_chunks = 0
    now = utc_now()

    for file_path in _iter_indexable_files(root):
        rel = str(file_path.relative_to(root)).replace("\\", "/")
        try:
            content = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        digest = hashlib.sha1(content.encode("utf-8", errors="replace")).hexdigest()
        if rel in existing_map and existing_map[rel][0] == digest:
            skipped_files += 1
            total_chunks += existing_map[rel][1]
            continue
        await active_store.delete_by_source(project_id, rel)
        chunk_count = await index_document(content, rel, project_id, active_embedder, active_store)
        with get_conn() as conn:
            conn.execute(
                """
                INSERT INTO rag_documents (project_id, source_path, content_hash, chunk_count, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(project_id, source_path) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    chunk_count = excluded.chunk_count,
                    updated_at = excluded.updated_at
                """,
                (project_id, rel, digest, chunk_count, now),
            )
        indexed_files += 1
        total_chunks += chunk_count

    return {"indexed_files": indexed_files, "skipped_files": skipped_files, "total_chunks": total_chunks}


async def search_documents(
    project_id: int,
    query: str,
    limit: int = 5,
    embedder: Embedder | None = None,
    store: InMemoryVectorStore | QdrantVectorStore | None = None,
) -> list[dict[str, Any]]:
    if not (query or "").strip():
        return []
    active_embedder = embedder or get_default_embedder()
    active_store = store or get_vector_store()
    q_vecs = await active_embedder.embed([query])
    if not q_vecs:
        return []
    hits = await active_store.search(q_vecs[0], limit=limit, project_id=project_id)
    return [
        {
            "id": h.id,
            "score": round(float(h.score), 4),
            "text": h.text,
            "source_path": h.metadata.get("source_path", ""),
            "chunk_index": h.metadata.get("chunk_index", 0),
            "source_type": "document",
        }
        for h in hits
    ]


async def hybrid_search(
    project_id: int,
    query: str,
    limit: int = 5,
    embedder: Embedder | None = None,
    store: InMemoryVectorStore | QdrantVectorStore | None = None,
) -> list[dict[str, Any]]:
    """Combine vector document RAG hits with SQLite FTS5 project memories."""
    doc_hits: list[dict[str, Any]] = []
    try:
        doc_hits = await search_documents(project_id, query, limit=limit, embedder=embedder, store=store)
    except Exception as exc:
        logger.debug("Vector RAG search failed (%s); falling back to FTS5 memories only.", exc)

    mem_hits: list[dict[str, Any]] = []
    try:
        from .memory import retrieve_context

        ctx = retrieve_context(project_id, query, limit_memories=limit, limit_skills=0)
        for m in ctx.get("memories", []):
            mem_hits.append({
                "id": f"mem-{m['id']}",
                "score": round(float(m.get("score", 0.5)), 4),
                "text": m["content"],
                "source_path": m.get("file_paths") or "memory",
                "chunk_index": 0,
                "source_type": "memory",
            })
    except Exception as exc:
        logger.debug("FTS5 memory search failed: %s", exc)

    combined = doc_hits + mem_hits
    combined.sort(key=lambda x: x["score"], reverse=True)
    return combined[:limit]
