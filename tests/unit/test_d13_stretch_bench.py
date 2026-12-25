"""Unit tests for D13 Stretch benchmarks (`eval/stretch_bench.py` & semantic eval set)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from eval import stretch_bench
from kubeguide.ingest.embed import FakeEmbedder


def test_load_semantic_no_keyword_cases() -> None:
    """All 10 Stretch 3 scenarios load cleanly with verified expected paths and rationales."""
    cases = stretch_bench.load_semantic_cases(Path("eval/semantic_no_keyword.jsonl"))
    assert len(cases) == 10
    for sc in cases:
        assert sc.case.q.strip()
        assert sc.case.answerable
        assert sc.expected_path
        assert sc.rationale


@pytest.mark.asyncio
async def test_evaluate_semantic_cases_deterministic_hit_and_miss() -> None:
    """evaluate_semantic_cases ranks cached chunks deterministically using cosine similarity."""
    embedder = FakeEmbedder(model="local:fake-bge", dims=16)
    texts = [
        "Container keeps restarting after boot failures.",
        "Kernel terminates workload exceeding RAM limits.",
        "Unrelated cluster ingress guide.",
    ]
    vecs = await embedder.embed(texts)
    rows = [
        (
            {
                "document": "Pod Lifecycle",
                "url": "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
                "path": "data/raw/kubernetes-io/pod-lifecycle-3e34f258.html",
                "page_no": 4,
                "page_end": 4,
                "text": texts[0],
            },
            vecs[0],
        ),
        (
            {
                "document": "Resource Management",
                "url": "https://kubernetes.io/docs/concepts/configuration/manage-resources/",
                "path": "data/raw/kubernetes-io/manage-resources-containers-d3611dbe.html",
                "page_no": 10,
                "page_end": 10,
                "text": texts[1],
            },
            vecs[1],
        ),
        (
            {
                "document": "Ingress",
                "url": "https://kubernetes.io/docs/concepts/services-networking/ingress/",
                "path": "data/raw/k8s-docs/ingress.md",
                "page_no": 1,
                "page_end": 1,
                "text": texts[2],
            },
            vecs[2],
        ),
    ]
    cases = [
        stretch_bench.SemanticCase(
            case=stretch_bench.Case(q=texts[0], expect=[{"doc": "pod-lifecycle"}]),
            expected_path="data/raw/kubernetes-io/pod-lifecycle-3e34f258.html",
            rationale="Matches restart scenario.",
        ),
        stretch_bench.SemanticCase(
            case=stretch_bench.Case(q=texts[1], expect=[{"doc": "nonexistent-doc"}]),
            expected_path="missing.md",
            rationale="Tests clean miss reporting.",
        ),
    ]
    res1 = await stretch_bench.evaluate_semantic_cases(embedder, rows, cases, k=5)
    res2 = await stretch_bench.evaluate_semantic_cases(embedder, rows, cases, k=5)
    assert res1.rows == res2.rows
    assert res1.hit_at_k == res2.hit_at_k
    assert res1.mrr == res2.mrr
    assert res1.rows[0].hit is True
    assert res1.rows[0].rank == 1
    assert res1.rows[1].hit is False
    assert res1.rows[1].rank is None
    assert res1.hit_at_k == pytest.approx(0.5)
    assert res1.mrr == pytest.approx(0.5)

    md = stretch_bench.format_semantic_markdown(res1)
    assert "local:fake-bge @ 16" in md
    assert "PASS" in md and "MISS" in md


def test_halfvec_capacity_scales_and_formatting() -> None:
    """compute_halfvec_scales projects float32 vs float16 storage at 50% reduction."""
    rows = stretch_bench.compute_halfvec_scales(
        current_chunks=3713,
        current_pages=1250,
        current_files=283,
        dims=768,
        target_pages=2500,
        target_files=500,
    )
    assert [r.label for r in rows] == [
        "Current Neon corpus",
        "Target (2,500 pages)",
        "Target (500 files)",
    ]
    current, pages_row, files_row = rows
    assert current.bytes_per_float32 == 3072
    assert current.bytes_per_halfvec == 1536
    assert current.saved_pct == pytest.approx(50.0)
    assert current.float32_mb == pytest.approx(3713 * 768 * 4 / 1e6)
    assert current.halfvec_mb == pytest.approx(3713 * 768 * 2 / 1e6)
    assert pages_row.chunks == pytest.approx(7426.0)
    assert files_row.chunks == pytest.approx(3713 / 283 * 500)

    md = stretch_bench.format_halfvec_markdown(rows)
    assert "Current Neon corpus" in md
    assert "Target (2,500 pages)" in md
    assert "Target (500 files)" in md
    assert "50.0%" in md


def test_recall_helper_and_filter_markdown_formatting() -> None:
    """_recall_at_k handles exact, subset, and empty truth sets; markdown table renders cleanly."""
    assert stretch_bench._recall_at_k({1, 2, 3, 4}, [1, 3, 9, 10], 10) == pytest.approx(0.5)
    assert stretch_bench._recall_at_k(set(), [], 10) == 1.0
    assert stretch_bench._recall_at_k(set(), [1], 10) == 0.0

    sample = stretch_bench.FilterTierResult(
        label="~5% (topics=security)",
        filters={"topics": "security"},
        notes="test",
        matching_chunks=200,
        total_chunks=3713,
        chunk_pct=5.39,
        matching_docs=14,
        total_docs=283,
        doc_pct=4.95,
        k=10,
        ef_search=40,
        exact_avg_returned=10.0,
        exact_p95_ms=280.0,
        exact_median_ms=250.0,
        off_avg_returned=6.2,
        off_min_returned=2,
        off_short_queries=4,
        off_recall=0.62,
        off_p95_ms=270.0,
        off_median_ms=245.0,
        strict_avg_returned=10.0,
        strict_min_returned=10,
        strict_short_queries=0,
        strict_recall=1.0,
        strict_p95_ms=290.0,
        strict_median_ms=255.0,
        explain_off="Index Scan",
        explain_strict="Index Scan",
    )
    table = stretch_bench.format_filter_markdown([sample])
    assert "~5% (topics=security)" in table
    assert "14/283 (4.9%)" in table or "14/283 (5.0%)" in table
    assert "100.0%" in table


def test_cli_arg_parser_and_non_local_model_guard() -> None:
    """CLI rejects non-local model specs when benchmarking cached semantic vectors offline."""
    args = stretch_bench.build_arg_parser().parse_args(
        ["--section", "semantic", "--models", "gemini-embedding-001", "--semantic-k", "5"]
    )
    assert args.section == "semantic"
    assert args.models == ["gemini-embedding-001"]

    fake_session = AsyncMock()
    fake_sessionmaker = MagicMock(
        return_value=MagicMock(
            __aenter__=AsyncMock(return_value=fake_session), __aexit__=AsyncMock(return_value=False)
        )
    )
    fake_engine = MagicMock(dispose=AsyncMock())
    with (
        patch("eval.stretch_bench.make_engine", return_value=fake_engine),
        patch("eval.stretch_bench.make_sessionmaker", return_value=fake_sessionmaker),
        pytest.raises(RuntimeError, match="Refusing non-local model"),
    ):
        import asyncio

        asyncio.run(stretch_bench.main_async(args))


@pytest.mark.asyncio
async def test_run_filter_bench_with_mocked_session() -> None:
    """run_filter_bench measures short-result starvation on off vs full recall on strict_order."""
    tx = MagicMock(rollback=AsyncMock())
    session = MagicMock()
    session.begin = AsyncMock(return_value=tx)
    session.rollback = AsyncMock()
    sample_res = MagicMock(all=MagicMock(return_value=[(1, [0.1, 0.2]), (2, [0.3, 0.4])]))
    exec_calls = 0

    async def _fake_execute(*_args, **_kwargs):
        nonlocal exec_calls
        exec_calls += 1
        return sample_res if exec_calls == 1 else MagicMock()

    session.execute = AsyncMock(side_effect=_fake_execute)
    session.scalar = AsyncMock(side_effect=[100, 10, 10, 2])
    session.scalars = AsyncMock(
        side_effect=[
            [11, 12, 13, 14, 15],  # exact q1
            [11, 12],  # iterative_scan=off q1 (truncated 2 < k=5)
            [11, 12, 13, 14, 15],  # strict_order q1
            ["Index Scan using ix_chunks_embedding_hnsw"],  # explain_off
            ["Index Scan using ix_chunks_embedding_hnsw"],  # explain_strict
        ]
    )

    with patch("eval.stretch_bench.pgvector_version", AsyncMock(return_value=(0, 8, 7))):
        results = await stretch_bench.run_filter_bench(
            session,
            filter_specs=(("~10%", {"object_kinds": "node"}, "test tier"),),
            query_count=1,
            k=5,
            ef_search=40,
            seed=13,
        )

    assert len(results) == 1
    tier = results[0]
    assert tier.matching_chunks == 10
    assert tier.matching_docs == 2
    assert tier.off_min_returned == 2
    assert tier.off_short_queries == 1
    assert tier.off_recall == pytest.approx(0.4)
    assert tier.strict_min_returned == 5
    assert tier.strict_short_queries == 0
    assert tier.strict_recall == pytest.approx(1.0)
    assert "ix_chunks_embedding_hnsw" in tier.explain_strict


@pytest.mark.asyncio
async def test_explain_clause_and_load_cached_vectors_path_fallback() -> None:
    """Explain compiles cleanly for Postgres and load_cached_vectors falls back to external_id."""
    from sqlalchemy.dialects import postgresql

    stmt = stretch_bench._filtered_ids_stmt([0.1, 0.2], "structure", {"topics": "security"}, 5)
    compiled = str(stretch_bench.Explain(stmt).compile(dialect=postgresql.asyncpg.dialect()))
    assert compiled.startswith("EXPLAIN ANALYZE SELECT ")

    session = MagicMock()
    session.rollback = AsyncMock()
    session.execute = AsyncMock(
        return_value=[
            (3, 4, {}, "data/raw/docs/rbac.md", "RBAC", "https://kubernetes.io/docs/rbac", [0.5])
        ]
    )
    embedder = FakeEmbedder(model="local:fake-bge", dims=1)
    loaded = await stretch_bench.load_cached_vectors(session, embedder, strategy="structure")
    assert len(loaded) == 1
    meta_row, vec = loaded[0]
    assert meta_row["path"] == "data/raw/docs/rbac.md"
    assert meta_row["page_no"] == 3
    assert vec == [0.5]
