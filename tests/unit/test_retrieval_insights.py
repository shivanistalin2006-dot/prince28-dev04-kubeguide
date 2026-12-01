"""Unit tests for offline retrieval insights, strategy comparison, thresholds, and health."""

from __future__ import annotations

import pytest

from kubeguide.ingest.embed import FakeEmbedder
from kubeguide.retrieval.evalset import Case
from kubeguide.retrieval.insights import (
    analyse_refusal_thresholds,
    build_quality_dashboard,
    compare_strategies,
    embedding_health_summary,
    explain_hit,
)


def test_explain_hit_and_dashboard() -> None:
    """explain_hit and build_quality_dashboard compute Hit@1/3/5, MRR, and match reasons."""
    row = {
        "document": "CrashLoopBackOff",
        "path": "crash.md",
        "k8s_version": "1.30",
        "resource": "Pod",
        "page_no": 1,
        "page_end": 1,
        "text": "CrashLoopBackOff means container restarts repeatedly.",
        "url": "https://kubernetes.io/docs/concepts/workloads/pods/",
        "score": 0.88,
    }
    explained = explain_hit(row, rank=1, score=0.88, strategy="structure", query="CrashLoopBackOff")
    assert explained["rank"] == 1
    assert explained["k8s_version"] == "1.30"
    assert "crashloopbackoff" in explained["match_reason"].lower()

    cases = [
        Case(q="CrashLoopBackOff", expect=[{"doc": "crash.md", "page": 1}]),
        Case(q="Unanswerable", expect=[]),
    ]
    dash = build_quality_dashboard(
        cases,
        {"CrashLoopBackOff": [row], "Unanswerable": [{"score": 0.25}]},
        model="fake:16",
        dims=16,
        strategy="structure",
    )
    assert dash["hit_at_1"] == 1.0
    assert dash["hit_at_5"] == 1.0
    assert dash["mrr"] == 1.0
    assert dash["unanswerable_max_score"] == 0.25


@pytest.mark.asyncio
async def test_compare_strategies_offline() -> None:
    """compare_strategies evaluates structure vs fixed deterministically with FakeEmbedder."""
    embedder = FakeEmbedder(dims=16)
    cases = [Case(q="oomkilled pod", expect=[{"doc": "oom.md", "page": 1}])]
    chunks = {
        "structure": [
            {"path": "oom.md", "page_no": 1, "page_end": 1, "text": "oomkilled pod memory limit"}
        ],
        "fixed": [
            {"path": "other.md", "page_no": 1, "page_end": 1, "text": "service clusterip"},
            {"path": "oom.md", "page_no": 1, "page_end": 1, "text": "oomkilled pod memory limit"},
        ],
    }
    res = await compare_strategies(embedder, cases, chunks, k=5)
    assert set(res) == {"structure", "fixed"}
    assert res["structure"]["hit_at_5"] == 1.0
    assert res["fixed"]["hit_at_5"] == 1.0


def test_analyse_refusal_thresholds_and_health() -> None:
    """analyse_refusal_thresholds picks lowest-error threshold; health computes hit rate."""
    analysis = analyse_refusal_thresholds(
        answerable_scores=[0.65, 0.72, 0.80],
        unanswerable_scores=[0.30, 0.42],
        thresholds=[0.35, 0.50, 0.70],
    )
    assert analysis["recommended_threshold"] == 0.50
    assert analysis["answerable_min"] == 0.65
    assert analysis["unanswerable_max"] == 0.42

    health = embedding_health_summary(
        total_chunks=3689,
        cached_vectors=32,
        model="gemini-embedding-001",
        dims=768,
        requests=2,
        failures=0,
    )
    assert health["missing_vectors"] == 3657
    assert health["cache_hit_rate"] == pytest.approx(32 / 3689, abs=1e-4)
