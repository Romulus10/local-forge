from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import get_conn, utc_now
from app.main import app
from app.memory import add_memory
from app.rag import (
    InMemoryVectorStore,
    LocalEmbeddingClient,
    LocalHashEmbedder,
    QdrantVectorStore,
    chunk_text,
    hybrid_search,
    index_document,
    index_project_workspace,
)


class MockEmbedder:
    """Deterministic local embedder for unit tests."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for t in texts:
            low = t.lower()
            vectors.append([
                1.0 if "python" in low else 0.0,
                1.0 if "qdrant" in low else 0.0,
                1.0 if "budget" in low else 0.0,
            ])
        return vectors


def test_chunk_text_overlap_and_edges() -> None:
    assert chunk_text("") == []
    assert chunk_text("   ") == []
    with pytest.raises(ValueError):
        chunk_text("abc", chunk_size=100, overlap=100)

    text = "A" * 1000
    chunks = chunk_text(text, chunk_size=400, overlap=100)
    assert len(chunks) >= 3
    assert all(len(c) <= 400 for c in chunks)


@pytest.mark.asyncio
async def test_index_and_search_project_scoped() -> None:
    store = InMemoryVectorStore()
    embedder = MockEmbedder()

    n1 = await index_document("Python asyncio and FastAPI guide", "docs/py.md", project_id=1, embedder=embedder, store=store)
    n2 = await index_document("Qdrant vector database setup", "docs/vec.md", project_id=1, embedder=embedder, store=store)
    n3 = await index_document("Qdrant in another project", "docs/other.md", project_id=2, embedder=embedder, store=store)
    assert n1 == 1 and n2 == 1 and n3 == 1

    q_vec = (await embedder.embed(["qdrant"]))[0]
    hits = await store.search(q_vec, limit=5, project_id=1)
    assert len(hits) == 2
    assert hits[0].metadata["source_path"] == "docs/vec.md"
    assert hits[0].score > hits[1].score
    assert all(h.metadata["project_id"] == 1 for h in hits)

    await store.delete_by_source(1, "docs/vec.md")
    hits_after = await store.search(q_vec, limit=5, project_id=1)
    assert len(hits_after) == 1
    assert hits_after[0].metadata["source_path"] == "docs/py.md"


@pytest.mark.asyncio
async def test_local_embedding_client_falls_back_to_hash_embedder() -> None:
    client = LocalEmbeddingClient(base_url="http://127.0.0.1:9999/v1", fallback_to_hash=True)
    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.__aexit__.return_value = None
    mock_http.post.side_effect = RuntimeError("connection refused")

    with patch("app.rag.httpx.AsyncClient", return_value=mock_http):
        vecs = await client.embed(["offline semantic search", "qdrant fallback"])
    assert len(vecs) == 2
    assert len(vecs[0]) == 256
    assert sum(v * v for v in vecs[0]) > 0.9


@pytest.mark.asyncio
async def test_qdrant_vector_store_ensures_collection_and_raises_for_status() -> None:
    store = QdrantVectorStore(base_url="http://qdrant:6333", collection="test_col")
    get_404 = MagicMock(status_code=404)
    put_ok = MagicMock(status_code=200)
    put_ok.raise_for_status = MagicMock()
    post_search = MagicMock(status_code=200)
    post_search.raise_for_status = MagicMock()
    post_search.json.return_value = {
        "result": [{"id": "id1", "score": 0.91, "payload": {"text": "hello", "project_id": 1, "source_path": "a.md"}}]
    }

    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.__aexit__.return_value = None
    mock_http.get.return_value = get_404
    mock_http.put.return_value = put_ok
    mock_http.post.return_value = post_search

    with patch("app.rag.httpx.AsyncClient", return_value=mock_http):
        count = await index_document("hello qdrant", "a.md", 1, MockEmbedder(), store)
        assert count == 1
        assert mock_http.put.call_count == 2  # ensure_collection PUT + upsert PUT
        hits = await store.search([0.0, 1.0, 0.0], limit=3, project_id=1)
        assert len(hits) == 1
        assert hits[0].score == 0.91
        await store.delete_by_source(1, "a.md")
        assert mock_http.post.call_count == 2


@pytest.mark.asyncio
async def test_index_workspace_skips_unchanged_and_hybrid_search_and_rest() -> None:
    demo_dir = settings.projects_dir / "demo"
    (demo_dir / "handbook.md").write_text("# Air-Gap Handbook\nUse local Qdrant and solar battery telemetry.", encoding="utf-8")
    add_memory(1, "Remember solar battery telemetry calibration formula.", "solar,telemetry")

    stats1 = await index_project_workspace(1)
    assert stats1["indexed_files"] == 1
    assert stats1["skipped_files"] == 0
    assert stats1["total_chunks"] >= 1

    # Second run skips unchanged file
    stats2 = await index_project_workspace(1)
    assert stats2["indexed_files"] == 0
    assert stats2["skipped_files"] == 1

    hits = await hybrid_search(1, "solar battery telemetry", limit=5)
    source_types = {h["source_type"] for h in hits}
    assert "document" in source_types
    assert "memory" in source_types

    client = TestClient(app)
    idx_resp = client.post("/api/projects/1/rag/index")
    assert idx_resp.status_code == 200
    assert idx_resp.json()["skipped_files"] == 1

    docs_resp = client.get("/api/projects/1/rag/documents")
    assert docs_resp.status_code == 200
    assert docs_resp.json()[0]["source_path"] == "handbook.md"

    search_resp = client.post("/api/projects/1/rag/search", json={"query": "handbook telemetry", "limit": 4})
    assert search_resp.status_code == 200
    assert len(search_resp.json()) >= 1
