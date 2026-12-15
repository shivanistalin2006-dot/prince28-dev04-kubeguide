"""Unit tests for pgvector helpers, VectorRetriever, and `eval/index_bench.py`."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval import index_bench
from kubeguide.ingest.embed import FakeEmbedder
from kubeguide.retrieval.retriever import RetrieverUnavailableError, VectorRetriever
from kubeguide.retrieval.vector import to_hit, with_filters


def test_index_bench_helpers_and_notes(tmp_path: Path) -> None:
    """index_bench computes p95, renders markdown table, and updates NOTES.md markers."""
    assert index_bench.p95([10.0, 20.0, 30.0, 40.0, 50.0]) == 50.0
    block = index_bench.format_report(
        total_vectors=2500,
        query_count=50,
        k=10,
        exact_ms=[12.0, 15.0],
        results=[(10, 0.96, 3.1, 2.0), (40, 0.99, 4.2, 2.8)],
        first_ef=10,
        plan_text="Index Scan using ix_chunks_embedding_hnsw",
    )
    assert "2,500 vectors, 50 queries, k = 10." in block
    assert "HNSW, ef_search = 40 | 99%" in block
    assert "ix_chunks_embedding_hnsw" in block

    notes = tmp_path / "NOTES.md"
    notes.write_text("# Notes\n\n<!-- index:start -->\nold\n<!-- index:end -->\n", encoding="utf-8")
    index_bench.write_notes(notes, block)
    updated = notes.read_text(encoding="utf-8")
    assert "HNSW, ef_search = 10" in updated
    assert "old" not in updated

    parser = index_bench.build_arg_parser()
    args = parser.parse_args(["--ef", "1", "4", "400", "--queries", "25", "--k", "5"])
    assert args.ef == [1, 4, 400]
    assert args.queries == 25
    assert args.k == 5


def test_to_hit_and_with_filters() -> None:
    """to_hit maps ORM fields cleanly and with_filters chains WHERE clauses."""
    fake_chunk = SimpleNamespace(
        id=11,
        document_id=3,
        page_no=2,
        page_end=2,
        headings=["Probes"],
        kind="text",
        text="Liveness probe restarts failing containers.",
        metadata_={"doc_kind": "concept", "year": 2025, "external_id": "docs/probes.md"},
        parent_id=None,
    )
    hit = to_hit(fake_chunk, "Configure Probes", "https://kubernetes.io/docs/probes", 0.89)
    assert hit.chunk_id == 11
    assert hit.path == "docs/probes.md"
    assert hit.score == 0.89

    mock_stmt = MagicMock()
    mock_stmt.where.return_value = mock_stmt
    filtered = with_filters(mock_stmt, {"doc_kind": "concept", "year": "2025"})
    assert filtered is mock_stmt
    assert mock_stmt.where.call_count == 2


@pytest.mark.asyncio
async def test_vector_retriever_requires_embedder_and_delegates_search() -> None:
    """VectorRetriever raises RetrieverUnavailableError without embedder and calls vector_search."""
    session = AsyncMock()
    missing_retriever = VectorRetriever(session=session, embedder=None, strategy="structure")
    with pytest.raises(RetrieverUnavailableError, match="No embedding model"):
        await missing_retriever.search("CrashLoopBackOff")

    embedder = FakeEmbedder(dims=8)
    retriever = VectorRetriever(
        session=session, embedder=embedder, strategy="structure", ef_search=40
    )
    with patch("kubeguide.retrieval.retriever.vector_search", AsyncMock(return_value=[])) as mocked:
        result = await retriever.search("CrashLoopBackOff", k=3, filters={"doc_kind": "concept"})
        assert result == []
        mocked.assert_awaited_once()
        assert embedder.calls == 1
