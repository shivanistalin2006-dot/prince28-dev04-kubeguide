"""Integration tests for pgvector indexing, HNSW nearest-neighbor search, and metadata filters."""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.db.models import Chunk, Document, EmbeddingCache
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.embed import FakeEmbedder, embed_chunks
from kubeguide.retrieval.vector import clear_embeddings, index_embeddings, vector_search


async def _seed_docs_and_chunks(session, dims: int, prefix: str):
    docs = [
        (
            f"{prefix}-1",
            "Pod Lifecycle",
            "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
            {"doc_kind": "concept", "year": 2025},
            "CrashLoopBackOff means container exits repeatedly and kubelet backs off.",
            "text",
        ),
        (
            f"{prefix}-2",
            "Deprecated API Guide",
            "https://kubernetes.io/docs/reference/using-api/deprecation-guide/",
            {"doc_kind": "reference", "year": 2024},
            "PodSecurityPolicy was removed in Kubernetes v1.25.",
            "text",
        ),
        (
            f"{prefix}-3",
            "Parent Section Doc",
            "https://kubernetes.io/docs/concepts/parent/",
            {"doc_kind": "concept", "year": 2025},
            "CrashLoopBackOff parent wrapper chunk that must not be indexed.",
            "parent",
        ),
    ]
    created_ids = []
    for ext_id, title, url, meta, body, kind in docs:
        doc = Document(
            external_id=ext_id,
            title=title,
            doc_type="k8s",
            source_url=url,
            metadata_=meta,
            sha256=hashlib.sha256(ext_id.encode()).hexdigest(),
        )
        session.add(doc)
        await session.flush()
        created_ids.append(doc.id)
        session.add(
            Chunk(
                document_id=doc.id,
                strategy="structure",
                ordinal=0,
                kind=kind,
                page_no=1,
                page_end=1,
                headings=[title],
                metadata_={**meta, "external_id": ext_id},
                tokens=12,
                sha256=hashlib.sha256(body.encode()).hexdigest(),
                text=body,
            )
        )
    await session.commit()
    return created_ids


@pytest.mark.asyncio
async def test_index_and_clear_embeddings_postgres(database_url: str) -> None:
    """index_embeddings copies non-parent cache vectors onto chunks; clear_embeddings resets."""
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-pgvec-1", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_docs_and_chunks(session, 768, "pgvec-idx")
            await embed_chunks(session, embedder, "structure")
            indexed = await index_embeddings(session, embedder.model, embedder.dims, "structure")
            assert indexed >= 2

            parent_vec = await session.scalar(
                select(Chunk.embedding).where(Chunk.document_id == doc_ids[2])
            )
            assert parent_vec is None

            cleared = await clear_embeddings(session)
            assert cleared >= 2
    finally:
        async with sessionmaker() as session:
            if doc_ids:
                await session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_vector_search_ranks_nearest_chunk_in_pgvector(database_url: str) -> None:
    """vector_search ranks matching text first via HNSW cosine distance (`1 - distance`)."""
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-pgvec-2", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_docs_and_chunks(session, 768, "pgvec-rank")
            await embed_chunks(session, embedder, "structure")
            await index_embeddings(session, embedder.model, embedder.dims, "structure")

            [qvec] = await embedder.embed(
                ["CrashLoopBackOff container exits repeatedly"], query=True
            )
            hits = await vector_search(session, qvec, strategy="structure", k=5, ef_search=40)
            assert len(hits) >= 2
            assert hits[0].document == "Pod Lifecycle"
            assert hits[0].score > hits[1].score
            assert all(h.kind != "parent" for h in hits)
    finally:
        async with sessionmaker() as session:
            if doc_ids:
                await session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_vector_search_applies_metadata_filters(database_url: str) -> None:
    """vector_search restricts results using JSONB metadata containment filters."""
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-pgvec-3", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_docs_and_chunks(session, 768, "pgvec-flt")
            await embed_chunks(session, embedder, "structure")
            await index_embeddings(session, embedder.model, embedder.dims, "structure")

            [qvec] = await embedder.embed(["Kubernetes pod security"], query=True)
            hits = await vector_search(
                session,
                qvec,
                strategy="structure",
                k=5,
                filters={"doc_kind": "reference", "year": "2024"},
            )
            assert len(hits) == 1
            assert hits[0].document == "Deprecated API Guide"
    finally:
        async with sessionmaker() as session:
            if doc_ids:
                await session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_search_api_endpoint_against_real_pgvector(database_url: str) -> None:
    """GET /v1/search executes end-to-end against real Postgres pgvector using FakeEmbedder."""
    settings = Settings(app_env="ci", database_url=database_url, _env_file=None)
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-pgvec-4", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_docs_and_chunks(session, 768, "pgvec-api")
            await embed_chunks(session, embedder, "structure")
            await index_embeddings(session, embedder.model, embedder.dims, "structure")
            total_indexed = await session.scalar(
                select(func.count()).select_from(Chunk).where(Chunk.embedding.is_not(None))
            )
            assert (total_indexed or 0) >= 2

        app = create_app(settings)
        with TestClient(app) as client:
            app.state.embedder = embedder
            res = client.get("/v1/search", params={"q": "CrashLoopBackOff", "doc_kind": "concept"})
            assert res.status_code == 200
            data = res.json()
            assert data["total"] >= 1
            assert data["results"][0]["document"] == "Pod Lifecycle"
    finally:
        async with sessionmaker() as session:
            if doc_ids:
                await session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.commit()
        await engine.dispose()
