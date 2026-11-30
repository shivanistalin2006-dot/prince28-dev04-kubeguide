"""Integration tests for ChunkRepository against a temporary PostgreSQL database."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import delete, func, select

from kubeguide.config import Settings
from kubeguide.db.chunks import ChunkRepository
from kubeguide.db.models import Chunk, Document, Page
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.chunk import chunk_pages


@pytest.fixture
def settings(database_url: str) -> Settings:
    return Settings(app_env="ci", database_url=database_url, _env_file=None)


async def _seed_document(session, external_id: str, text: str, metadata: dict) -> Document:
    doc = Document(
        external_id=external_id,
        title="Pod Troubleshooting Guide",
        source_url="https://kubernetes.io/docs/tasks/debug/pod/",
        licence="CC BY 4.0",
        doc_type="text",
        sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        metadata_=metadata,
    )
    session.add(doc)
    await session.flush()
    session.add(Page(document_id=doc.id, page_no=1, text=text, headings=[]))
    await session.commit()
    return doc


@pytest.mark.asyncio
async def test_chunk_replace_stores_parents_children_and_is_idempotent(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    body = "## Troubleshooting\n\n" + ("Restart backoff after OOMKilled exit 137. " * 45)
    try:
        async with sessionmaker() as session:
            doc = await _seed_document(
                session,
                "chunk_test_1.md",
                body,
                {"doc_kind": "task", "k8s_versions": ["1.30"], "parser": "plain"},
            )
            repo = ChunkRepository(session)
            pages = await repo.pages(doc.id)
            pieces = chunk_pages(pages, strategy="structure", max_tokens=150)

            count1 = await repo.replace(doc, "structure", pieces)
            count2 = await repo.replace(doc, "structure", pieces)
            assert count1 == count2
            assert await repo.exists(doc.id, "structure") is True

            children = list(
                await session.scalars(
                    select(Chunk).where(Chunk.document_id == doc.id, Chunk.kind != "parent")
                )
            )
            assert len(children) == count1
            assert all("parser" not in c.metadata_ for c in children)
            assert all(c.metadata_["doc_kind"] == "task" for c in children)
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(Document).where(Document.external_id == "chunk_test_1.md"))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_chunk_todo_skips_completed_unless_rebuild(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with sessionmaker() as session:
            doc = await _seed_document(
                session, "chunk_todo.md", "# Todo\n\nCluster diagnostics.", {}
            )
            repo = ChunkRepository(session)
            assert any(d.id == doc.id for d in await repo.todo("structure"))

            await repo.replace(doc, "structure", chunk_pages(await repo.pages(doc.id), "structure"))
            assert all(d.id != doc.id for d in await repo.todo("structure"))
            assert any(d.id == doc.id for d in await repo.todo("structure", rebuild=True))
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(Document).where(Document.external_id == "chunk_todo.md"))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_chunk_stats_and_sample_deterministic(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with sessionmaker() as session:
            doc = await _seed_document(
                session,
                "chunk_stats.md",
                "# Nodes\n\nCheck node DiskPressure and MemoryPressure.",
                {},
            )
            repo = ChunkRepository(session)
            await repo.replace(doc, "fixed", chunk_pages(await repo.pages(doc.id), "fixed"))

            s = await repo.stats("fixed", limit_tokens=400)
            assert s["documents"] >= 1
            assert s["chunks"] >= 1
            assert s["duplicates"] == 0

            sample1 = await repo.sample("fixed", count=2, seed=11)
            sample2 = await repo.sample("fixed", count=2, seed=11)
            assert sample1 == sample2
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(Document).where(Document.external_id == "chunk_stats.md"))
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_chunk_refresh_metadata_updates_existing_chunks(settings: Settings):
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    try:
        async with sessionmaker() as session:
            doc = await _seed_document(
                session,
                "chunk_meta.md",
                "# Ingress\n\nNetworking v1 ingress routing.",
                {"doc_kind": "concept"},
            )
            repo = ChunkRepository(session)
            await repo.replace(doc, "structure", chunk_pages(await repo.pages(doc.id), "structure"))

            doc.metadata_ = {"doc_kind": "reference", "object_kinds": ["ingress"]}
            await repo.refresh_metadata(doc)

            meta_count = await session.scalar(
                select(func.count())
                .select_from(Chunk)
                .where(
                    Chunk.document_id == doc.id,
                    Chunk.metadata_.contains({"doc_kind": "reference"}),
                )
            )
            assert (meta_count or 0) >= 1
    finally:
        async with sessionmaker() as session:
            await session.execute(delete(Document).where(Document.external_id == "chunk_meta.md"))
            await session.commit()
        await engine.dispose()
