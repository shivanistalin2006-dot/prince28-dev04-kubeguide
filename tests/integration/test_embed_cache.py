"""Integration tests for embedding_cache persistence and deduplication in PostgreSQL."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import delete, func, select

from kubeguide.config import Settings
from kubeguide.db.chunks import ChunkRepository
from kubeguide.db.models import Document, EmbeddingCache, Page
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.chunk import chunk_pages
from kubeguide.ingest.embed import FakeEmbedder, cache_counts, embed_chunks


@pytest.fixture
def settings(database_url: str) -> Settings:
    return Settings(app_env="ci", database_url=database_url, _env_file=None)


async def _seed_chunked_doc(session, external_id: str, body: str) -> Document:
    doc = Document(
        external_id=external_id,
        title="Embed Cache Doc",
        source_url="https://kubernetes.io/docs/test/",
        licence="CC BY 4.0",
        doc_type="text",
        sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
        metadata_={"doc_kind": "concept"},
    )
    session.add(doc)
    await session.flush()
    session.add(Page(document_id=doc.id, page_no=1, text=body, headings=[]))
    await session.commit()
    repo = ChunkRepository(session)
    await repo.replace(doc, "structure", chunk_pages(await repo.pages(doc.id), "structure"))
    return doc


@pytest.mark.asyncio
async def test_embed_chunks_caches_once_and_hits_cache_on_rerun(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-embed-a", dims=32)
    try:
        async with sessionmaker() as session:
            doc = await _seed_chunked_doc(
                session,
                "embed_once.md",
                "# Pods\n\nContainers in CrashLoopBackOff restart with backoff.",
            )
            first = await embed_chunks(session, embedder, "structure", document_id=doc.id)
            assert first["embedded"] >= 1
            calls_after_first = embedder.calls

            second = await embed_chunks(session, embedder, "structure", document_id=doc.id)
            assert second == {"embedded": 0, "tokens": 0, "batches": 0}
            assert embedder.calls == calls_after_first
    finally:
        async with sessionmaker() as session:
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.execute(delete(Document).where(Document.external_id == "embed_once.md"))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_embed_cache_separates_models_and_dimensions(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    e1 = FakeEmbedder(model="model-x", dims=32)
    e2 = FakeEmbedder(model="model-x", dims=16)
    e3 = FakeEmbedder(model="model-y", dims=32)
    try:
        async with sessionmaker() as session:
            doc = await _seed_chunked_doc(
                session,
                "embed_models.md",
                "# RBAC\n\nRoleBindings grant permissions inside a namespace.",
            )
            await embed_chunks(session, e1, "structure", document_id=doc.id)
            await embed_chunks(session, e2, "structure", document_id=doc.id)
            await embed_chunks(session, e3, "structure", document_id=doc.id)

            total_rows = await session.scalar(
                select(func.count())
                .select_from(EmbeddingCache)
                .where(EmbeddingCache.model.in_(["model-x", "model-y"]))
            )
            assert (total_rows or 0) >= 3
    finally:
        async with sessionmaker() as session:
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model.in_(["model-x", "model-y"]))
            )
            await session.execute(delete(Document).where(Document.external_id == "embed_models.md"))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_cache_counts_reports_cached_and_missing(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="count-model", dims=16)
    try:
        async with sessionmaker() as session:
            doc = await _seed_chunked_doc(
                session,
                "embed_counts.md",
                "# Eviction\n\nDiskPressure triggers pod eviction on nodes.",
            )
            before = await cache_counts(session, embedder, "structure")
            assert before["missing"] >= 1

            await embed_chunks(session, embedder, "structure", document_id=doc.id)
            after = await cache_counts(session, embedder, "structure")
            assert after["cached"] >= before["cached"] + 1
    finally:
        async with sessionmaker() as session:
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.execute(delete(Document).where(Document.external_id == "embed_counts.md"))
            await session.commit()
        await engine.dispose()
