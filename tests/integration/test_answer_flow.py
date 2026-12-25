"""Integration tests for end-to-end grounded Q&A using real Postgres + pgvector."""

from __future__ import annotations

import hashlib

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from kubeguide.api.deps import get_gateway
from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.db.models import Chunk, Document, EmbeddingCache
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.embed import FakeEmbedder, embed_chunks
from kubeguide.llm.gateway import FakeLLM, LLMGateway
from kubeguide.rag.answer import REASONS
from kubeguide.rag.grounding import REFUSAL
from kubeguide.retrieval.vector import index_embeddings


async def _seed_answer_corpus(session, prefix: str) -> list[int]:
    docs = [
        (
            f"{prefix}-pod-lifecycle",
            "Pod Lifecycle",
            "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
            {"doc_kind": "concept", "k8s_versions": ["1.30"]},
            4,
            (
                "CrashLoopBackOff occurs when a container exits repeatedly "
                "and kubelet restarts it with exponential backoff delay."
            ),
            "text",
        ),
        (
            f"{prefix}-deprecation",
            "Deprecated API Migration Guide",
            "https://kubernetes.io/docs/reference/using-api/deprecation-guide/",
            {"doc_kind": "reference", "k8s_versions": ["1.25"]},
            2,
            "PodSecurityPolicy was removed in Kubernetes v1.25 in favor of Pod Security Admission.",
            "text",
        ),
        (
            f"{prefix}-parent-only",
            "CrashLoopBackOff Parent Wrapper",
            "https://kubernetes.io/docs/concepts/workloads/pods/parent/",
            {"doc_kind": "concept"},
            1,
            "Parent wrapper chunk for CrashLoopBackOff that must not be indexed or cited.",
            "parent",
        ),
    ]
    created_ids: list[int] = []
    for ext_id, title, url, meta, page_no, body, kind in docs:
        doc = Document(
            external_id=ext_id,
            title=title,
            doc_type="k8s",
            source_url=url,
            metadata_=meta,
            sha256=hashlib.sha256(ext_id.encode("utf-8")).hexdigest(),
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
                page_no=page_no,
                page_end=page_no,
                headings=[title],
                metadata_={**meta, "external_id": ext_id},
                tokens=16,
                sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                text=body,
            )
        )
    await session.commit()
    return created_ids


@pytest.mark.asyncio
async def test_answer_flow_pgvector_finds_page_and_cites_it(database_url: str) -> None:
    """pgvector finds the matching Pod Lifecycle chunk and POST /v1/ask cites page 4."""
    settings = Settings(
        app_env="ci",
        database_url=database_url,
        ask_k=5,
        ask_min_score=0.25,
        ask_router=True,
        _env_file=None,
    )
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-ask-int-1", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_answer_corpus(session, "ask-int-1")
            await embed_chunks(session, embedder, "structure")
            indexed = await index_embeddings(session, embedder.model, embedder.dims, "structure")
            assert indexed >= 2

        primary = FakeLLM(
            name="gemini",
            model="gemini-3.8-flash",
            responses=[
                "docs",
                (
                    "CrashLoopBackOff occurs when a container exits repeatedly and kubelet "
                    "restarts it with exponential backoff delay [1]."
                ),
            ],
            tokens_in=110,
            tokens_out=32,
            latency_ms=140,
        )
        gateway = LLMGateway(primary=primary, fallback=FakeLLM(), usd_inr=95.0)
        app = create_app(settings)
        app.dependency_overrides[get_gateway] = lambda: gateway

        with TestClient(app) as client:
            app.state.embedder = embedder
            res = client.post(
                "/v1/ask",
                json={
                    "question": "CrashLoopBackOff container exits repeatedly",
                    "filters": {"doc_kind": "concept"},
                },
            )
        assert res.status_code == 200
        body = res.json()
        assert body["refused"] is False
        assert body["route"] == "docs"
        assert body["grounding"]["grounded"] is True
        assert "[1]" in body["answer"]
        assert len(body["citations"]) == 1
        assert body["citations"][0]["document"] == "Pod Lifecycle"
        assert body["citations"][0]["page"] == 4
        assert "pod-lifecycle" in body["citations"][0]["url"]
        assert body["llm"]["provider"] == "gemini"
        assert body["llm"]["cost_inr"] > 0
        assert primary.call_count == 2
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
async def test_answer_flow_refuses_unanswerable_and_low_similarity(database_url: str) -> None:
    """Router refuses personal questions and real pgvector enforces ask_min_score without LLM."""
    settings = Settings(
        app_env="ci",
        database_url=database_url,
        ask_k=5,
        ask_min_score=0.95,
        ask_router=True,
        _env_file=None,
    )
    engine = make_engine(settings)
    sessionmaker = make_sessionmaker(engine)
    embedder = FakeEmbedder(model="fake-ask-int-2", dims=768)
    doc_ids: list[int] = []
    try:
        async with sessionmaker() as session:
            doc_ids = await _seed_answer_corpus(session, "ask-int-2")
            await embed_chunks(session, embedder, "structure")
            await index_embeddings(session, embedder.model, embedder.dims, "structure")

        primary = FakeLLM(
            name="gemini",
            model="gemini-3.8-flash",
            responses=["personal", "docs", "Should never generate [1]."],
        )
        gateway = LLMGateway(primary=primary, fallback=FakeLLM(), usd_inr=95.0)
        app = create_app(settings)
        app.dependency_overrides[get_gateway] = lambda: gateway

        with TestClient(app) as client:
            app.state.embedder = embedder

            # Gate 1: Router blocks live/personal question before pgvector search.
            personal_res = client.post(
                "/v1/ask",
                json={"question": "Is our production cluster healthy right now?"},
            )
            assert personal_res.status_code == 200
            p_body = personal_res.json()
            assert p_body["refused"] is True
            assert p_body["answer"] == REFUSAL
            assert p_body["route"] == "personal"
            assert p_body["reason"] == REASONS["personal"]
            assert p_body["citations"] == []

            # Gate 2: Similarity below ask_min_score (0.95) refuses after real pgvector search.
            low_res = client.post(
                "/v1/ask",
                json={"question": "Unrelated billing invoice ledger export schedule"},
            )
            assert low_res.status_code == 200
            l_body = low_res.json()
            assert l_body["refused"] is True
            assert l_body["answer"] == REFUSAL
            assert l_body["route"] == "docs"
            assert l_body["reason"] == REASONS["no_match"]
            assert l_body["citations"] == []

        # Only the 2 router classifier calls happened; answer LLM was never called.
        assert primary.call_count == 2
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
async def test_answer_flow_expands_parent_chunk_and_preserves_child_citation(
    database_url: str,
) -> None:
    """pgvector retrieves the child chunk; Answerer expands parent once & preserves child page."""
    embedder = FakeEmbedder(model="fake-ask-parent-int", dims=768)
    doc_ids: list[int] = []
    settings_base = Settings(
        app_env="ci",
        database_url=database_url,
        ask_k=5,
        ask_min_score=0.25,
        ask_router=True,
        ask_parent_context=True,
        _env_file=None,
    )
    engine = make_engine(settings_base)
    sessionmaker = make_sessionmaker(engine)
    sibling_reply = (
        "CrashLoopBackOff restarts repeatedly; inspect previous container logs with "
        "kubectl logs previous and increase memory limits [1]."
    )
    try:
        async with sessionmaker() as session:
            doc = Document(
                external_id="ask-int-parent-doc",
                title="Debug Running Pods",
                doc_type="k8s",
                source_url="https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/",
                metadata_={"doc_kind": "task", "k8s_versions": ["1.30"]},
                sha256=hashlib.sha256(b"ask-int-parent-doc").hexdigest(),
            )
            session.add(doc)
            await session.flush()
            doc_ids.append(doc.id)

            parent_text = (
                "CrashLoopBackOff occurs when a container crashes during startup.\n\n"
                "Inspect previous container logs with kubectl logs previous "
                "and increase memory limits for exit code 137."
            )
            parent = Chunk(
                document_id=doc.id,
                strategy="structure",
                ordinal=0,
                kind="parent",
                page_no=4,
                page_end=5,
                headings=["Debug Pods", "CrashLoopBackOff"],
                metadata_={"doc_kind": "task"},
                tokens=36,
                sha256=hashlib.sha256(parent_text.encode("utf-8")).hexdigest(),
                text=parent_text,
            )
            session.add(parent)
            await session.flush()

            child_symptom = "CrashLoopBackOff occurs when a container crashes during startup."
            child = Chunk(
                document_id=doc.id,
                parent_id=parent.id,
                strategy="structure",
                ordinal=1,
                kind="text",
                page_no=4,
                page_end=4,
                headings=["Debug Pods", "CrashLoopBackOff"],
                metadata_={"doc_kind": "task"},
                tokens=10,
                sha256=hashlib.sha256(child_symptom.encode("utf-8")).hexdigest(),
                text=child_symptom,
            )
            session.add(child)
            await session.commit()

            await embed_chunks(session, embedder, "structure")
            await index_embeddings(session, embedder.model, embedder.dims, "structure")
            await session.refresh(parent)
            assert parent.embedding is None  # parent chunks stay unindexed in HNSW

        # 1. With parent expansion enabled, sibling remediation passes grounding & cites child p.4.
        gw_on = LLMGateway(
            primary=FakeLLM(responses=["docs", sibling_reply]),
            fallback=FakeLLM(),
        )
        app_on = create_app(settings_base)
        app_on.dependency_overrides[get_gateway] = lambda: gw_on
        with TestClient(app_on) as client_on:
            app_on.state.embedder = embedder
            res_on = client_on.post(
                "/v1/ask",
                json={"question": "CrashLoopBackOff container crashes during startup"},
            )
        assert res_on.status_code == 200
        body_on = res_on.json()
        assert body_on["refused"] is False
        assert body_on["grounding"]["grounded"] is True
        assert body_on["citations"][0]["document"] == "Debug Running Pods"
        assert body_on["citations"][0]["page"] == 4
        assert body_on["citations"][0]["section"] == "Debug Pods > CrashLoopBackOff"

        # 2. Without parent expansion, only child symptom is present so sibling reply is withheld.
        settings_off = Settings(
            app_env="ci",
            database_url=database_url,
            ask_k=5,
            ask_min_score=0.25,
            ask_router=True,
            ask_parent_context=False,
            _env_file=None,
        )
        gw_off = LLMGateway(
            primary=FakeLLM(responses=["docs", sibling_reply]),
            fallback=FakeLLM(),
        )
        app_off = create_app(settings_off)
        app_off.dependency_overrides[get_gateway] = lambda: gw_off
        with TestClient(app_off) as client_off:
            app_off.state.embedder = embedder
            res_off = client_off.post(
                "/v1/ask",
                json={"question": "CrashLoopBackOff container crashes during startup"},
            )
        assert res_off.status_code == 200
        body_off = res_off.json()
        assert body_off["refused"] is True
        assert body_off["answer"] == REFUSAL
        assert body_off["reason"] == REASONS["ungrounded"]
    finally:
        async with sessionmaker() as session:
            if doc_ids:
                await session.execute(delete(Document).where(Document.id.in_(doc_ids)))
            await session.execute(
                delete(EmbeddingCache).where(EmbeddingCache.model == embedder.model)
            )
            await session.commit()
        await engine.dispose()
