"""Offline retrieval analytics: strategy comparison, refusal thresholds, and explainability."""

from __future__ import annotations

import statistics
from typing import Any

from kubeguide.ingest.embed import Embedder, cosine
from kubeguide.retrieval.evalset import Case, first_hit, summarise


def explain_hit(
    row: dict[str, Any],
    *,
    rank: int,
    score: float,
    strategy: str,
    query: str,
) -> dict[str, Any]:
    """Attach explainable metadata to a retrieved chunk without treating score as probability."""
    query_terms = {w.lower() for w in query.split() if len(w) > 2}
    text_lower = str(row.get("text") or "").lower()
    overlap = sorted(term for term in query_terms if term in text_lower)[:5]
    reason = (
        f"cosine={score:.3f}; shared terms: {', '.join(overlap)}"
        if overlap
        else f"cosine={score:.3f}; semantic similarity"
    )
    return {
        "document": row.get("document") or "",
        "k8s_version": row.get("k8s_version") or "",
        "resource": row.get("resource") or "",
        "strategy": strategy,
        "rank": rank,
        "score": round(score, 4),
        "match_reason": reason,
        "url": row.get("url") or "",
    }


def build_quality_dashboard(
    cases: list[Case],
    ranked_by_query: dict[str, list[dict[str, Any]]],
    *,
    model: str,
    dims: int,
    strategy: str,
) -> dict[str, Any]:
    """Compute Hit@1, Hit@3, Hit@5, MRR, and unanswerable stats from ranked results."""
    answerable = [c for c in cases if c.answerable]
    unanswerable = [c for c in cases if not c.answerable]
    ranks = [first_hit(c, ranked_by_query.get(c.q, [])) for c in answerable]
    unans_max = max(
        (
            float(ranked_by_query[c.q][0].get("score", 0.0))
            for c in unanswerable
            if ranked_by_query.get(c.q)
        ),
        default=0.0,
    )
    return {
        "model": model,
        "dims": dims,
        "strategy": strategy,
        "question_count": len(cases),
        "answerable_count": len(answerable),
        "unanswerable_count": len(unanswerable),
        "hit_at_1": summarise(ranks, 1)["hit"],
        "hit_at_3": summarise(ranks, 3)["hit"],
        "hit_at_5": summarise(ranks, 5)["hit"],
        "mrr": summarise(ranks, 5)["mrr"],
        "unanswerable_max_score": round(unans_max, 4),
    }


async def compare_strategies(
    embedder: Embedder,
    cases: list[Case],
    chunks_by_strategy: dict[str, list[dict[str, Any]]],
    *,
    k: int = 5,
) -> dict[str, dict[str, Any]]:
    """Compare chunking strategies (e.g. structure vs fixed) using the same embedder."""
    qvecs = await embedder.embed([c.q for c in cases], query=True)
    out: dict[str, dict[str, Any]] = {}
    for strategy, rows in chunks_by_strategy.items():
        rvecs = await embedder.embed([str(r.get("text") or "") for r in rows], query=False)
        ranked_by_query: dict[str, list[dict[str, Any]]] = {}
        for case, qvec in zip(cases, qvecs, strict=True):
            scored = sorted(
                ((cosine(qvec, rvec), row) for row, rvec in zip(rows, rvecs, strict=True)),
                key=lambda pair: pair[0],
                reverse=True,
            )
            ranked_by_query[case.q] = [{**row, "score": round(s, 4)} for s, row in scored[:k]]
        out[strategy] = build_quality_dashboard(
            cases,
            ranked_by_query,
            model=embedder.model,
            dims=embedder.dims,
            strategy=strategy,
        )
    return out


def analyse_refusal_thresholds(
    answerable_scores: list[float],
    unanswerable_scores: list[float],
    thresholds: list[float],
) -> dict[str, Any]:
    """Evaluate false acceptance and false refusal across candidate similarity thresholds."""
    experiments = []
    for t in thresholds:
        false_accept = sum(1 for s in unanswerable_scores if s >= t)
        false_refuse = sum(1 for s in answerable_scores if s < t)
        experiments.append(
            {
                "threshold": t,
                "false_acceptance": false_accept,
                "false_refusal": false_refuse,
                "total_errors": false_accept + false_refuse,
            }
        )
    best = min(experiments, key=lambda e: (e["total_errors"], e["false_acceptance"]))
    return {
        "answerable_min": min(answerable_scores, default=0.0),
        "answerable_median": statistics.median(answerable_scores) if answerable_scores else 0.0,
        "unanswerable_max": max(unanswerable_scores, default=0.0),
        "experiments": experiments,
        "recommended_threshold": best["threshold"],
    }


def embedding_health_summary(
    *,
    total_chunks: int,
    cached_vectors: int,
    model: str,
    dims: int,
    requests: int = 0,
    failures: int = 0,
) -> dict[str, Any]:
    """Return operational embedding cache & request health metrics without secrets."""
    missing_vectors = max(0, total_chunks - cached_vectors)
    hit_rate = round(cached_vectors / total_chunks, 4) if total_chunks > 0 else 0.0
    return {
        "total_chunks": total_chunks,
        "cached_vectors": cached_vectors,
        "missing_vectors": missing_vectors,
        "cache_hit_rate": hit_rate,
        "model": model,
        "dims": dims,
        "requests": requests,
        "failures": failures,
    }
