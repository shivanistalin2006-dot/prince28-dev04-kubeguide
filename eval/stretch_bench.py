"""D13 Advanced Retrieval Engineering benchmarks: filter selectivity, no-keyword eval, halfvec.

Runs read-only PostgreSQL benchmarks using existing stored vectors (`chunks.embedding`) and cached
local embedding vectors (`embedding_cache`) without calling external embedding APIs.

Usage:
    python -m uv run python -u -m eval.stretch_bench --section all
    python -m uv run python -u -m eval.stretch_bench --section filters --queries 20 --k 10 --ef 40
    python -m uv run python -u -m eval.stretch_bench --section semantic --semantic-k 5
    python -m uv run python -u -m eval.stretch_bench --section halfvec
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import re
import statistics
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import ClauseElement, Executable

from eval.index_bench import p95
from kubeguide.config import get_settings
from kubeguide.db.models import Chunk, Document, EmbeddingCache
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.embed import Embedder, build_embedder, cosine
from kubeguide.retrieval.evalset import Case, first_hit, summarise
from kubeguide.retrieval.vector import pgvector_version, with_filters
from scripts.vector_capacity import megabytes

DEFAULT_FILTER_SPECS: tuple[tuple[str, dict[str, str], str], ...] = (
    ("~1% (error_codes=oomkilled)", {"error_codes": "oomkilled"}, "Edge sparse filter (<40 rows)"),
    ("~5% (topics=security)", {"topics": "security"}, "Matches ~5% of docs and chunks"),
    ("~10% (object_kinds=node)", {"object_kinds": "node"}, "Matches ~10% of docs"),
    ("~30% (object_kinds=pod)", {"object_kinds": "pod"}, "Nearest natural tier to ~25%"),
    (
        "~40% (doc_kind=concept)",
        {"doc_kind": "concept"},
        "Nearest intermediate tier (<50% due to partial enrichment)",
    ),
)

_VECTOR_LITERAL_RE = re.compile(r"'\[[^\]]*\]'")


@dataclass(frozen=True)
class FilterTierResult:
    """Measured latency, cardinality, and recall metrics for one metadata filter tier."""

    label: str
    filters: dict[str, str]
    notes: str
    matching_chunks: int
    total_chunks: int
    chunk_pct: float
    matching_docs: int
    total_docs: int
    doc_pct: float
    k: int
    ef_search: int
    exact_avg_returned: float
    exact_p95_ms: float
    exact_median_ms: float
    off_avg_returned: float
    off_min_returned: int
    off_short_queries: int
    off_recall: float
    off_p95_ms: float
    off_median_ms: float
    strict_avg_returned: float
    strict_min_returned: int
    strict_short_queries: int
    strict_recall: float
    strict_p95_ms: float
    strict_median_ms: float
    explain_off: str
    explain_strict: str


@dataclass(frozen=True)
class SemanticCase:
    """No-keyword retrieval evaluation case with expected path and semantic explanation."""

    case: Case
    expected_path: str
    rationale: str


@dataclass(frozen=True)
class SemanticQuestionResult:
    """Per-question retrieval rank, score, top citation, and Hit@k status."""

    index: int
    question: str
    expected: str
    expected_path: str
    rationale: str
    rank: int | None
    top_score: float
    top_document: str
    top_path: str
    top_page: int
    hit: bool


@dataclass(frozen=True)
class SemanticModelResult:
    """Aggregate no-keyword semantic evaluation result for one embedding model."""

    model_label: str
    vector_count: int
    dims: int
    hit_at_k: float
    mrr: float
    k: int
    ms_per_query: float
    rows: list[SemanticQuestionResult]


@dataclass(frozen=True)
class HalfvecScaleRow:
    """Float32 vs float16 (`halfvec`) vector storage comparison at one corpus scale."""

    label: str
    chunks: float
    pages: float | None
    files: float | None
    dims: int
    bytes_per_float32: int
    bytes_per_halfvec: int
    float32_mb: float
    halfvec_mb: float
    saved_mb: float
    saved_pct: float


def build_arg_parser() -> argparse.ArgumentParser:
    """Create CLI parser for D13 Stretch benchmarks."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--section",
        choices=("all", "filters", "semantic", "halfvec"),
        default="all",
        help="Which stretch benchmark(s) to execute.",
    )
    parser.add_argument("--ef", type=int, default=40, help="hnsw.ef_search for filter benchmark.")
    parser.add_argument("--queries", type=int, default=15, help="Queries sampled per filter test.")
    parser.add_argument("--k", type=int, default=10, help="Top-k for filter benchmark.")
    parser.add_argument("--seed", type=int, default=13, help="Random seed for query sampling.")
    parser.add_argument(
        "--semantic-set",
        type=Path,
        default=Path("eval/semantic_no_keyword.jsonl"),
        help="JSONL path for no-keyword semantic test cases.",
    )
    parser.add_argument("--semantic-k", type=int, default=5, help="Cutoff k for semantic Hit@k.")
    parser.add_argument(
        "--models",
        nargs="+",
        default=[
            "local:BAAI/bge-small-en-v1.5@384",
            "local:sentence-transformers/all-MiniLM-L6-v2@384",
        ],
        help="Cached embedding model specs for Stretch 3 (never calls Gemini unless requested).",
    )
    parser.add_argument("--target-pages", type=int, default=2500)
    parser.add_argument("--target-files", type=int, default=500)
    parser.add_argument("--json-out", type=Path, default=None, help="Optional JSON output path.")
    return parser


def _filtered_ids_stmt(
    query_vec: list[float],
    strategy: str,
    filters: dict[str, str],
    k: int,
) -> Any:
    """Build SQLAlchemy `SELECT chunks.id` filtered vector search matching `vector_search`."""
    distance = Chunk.embedding.cosine_distance(query_vec)
    stmt = (
        select(Chunk.id)
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.embedding.is_not(None), Chunk.strategy == strategy)
        .order_by(distance)
        .limit(k)
    )
    return with_filters(stmt, filters)


async def _timed_ids(
    session: AsyncSession,
    settings_sql: list[str],
    stmt: Any,
) -> tuple[list[int], float]:
    """Run planner settings + filtered SELECT in a read-only rolled-back transaction."""
    tx = await session.begin()
    try:
        for line in settings_sql:
            await session.execute(text(line))
        started = time.perf_counter()
        ids = list(await session.scalars(stmt))
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        await tx.rollback()
    return ids, elapsed_ms


class Explain(Executable, ClauseElement):
    """Executable SQLAlchemy wrapper for `EXPLAIN [ANALYZE] <select>`."""

    inherit_cache = False

    def __init__(self, statement: Any, *, analyze: bool = True) -> None:
        self.statement = statement
        self.analyze = analyze


@compiles(Explain, "postgresql")
def _compile_explain_postgresql(element: Explain, compiler: Any, **_kw: Any) -> str:
    prefix = "EXPLAIN ANALYZE " if element.analyze else "EXPLAIN "
    return prefix + compiler.process(element.statement)


async def _explain_filtered(
    session: AsyncSession,
    settings_sql: list[str],
    stmt: Any,
) -> str:
    """Return redacted `EXPLAIN ANALYZE` plan for a filtered vector query."""
    tx = await session.begin()
    try:
        for line in settings_sql:
            await session.execute(text(line))
        plan_lines = list(await session.scalars(Explain(stmt)))
    finally:
        await tx.rollback()
    return _VECTOR_LITERAL_RE.sub("'[...]'", "\n".join(plan_lines))


def _recall_at_k(truth: set[int], got: list[int], denom_k: int) -> float:
    """Compute recall against exact filtered ground truth capped by truth cardinality."""
    if not truth:
        return 1.0 if not got else 0.0
    return len(truth & set(got)) / min(denom_k, len(truth))


async def run_filter_bench(
    session: AsyncSession,
    *,
    strategy: str = "structure",
    filter_specs: tuple[tuple[str, dict[str, str], str], ...] = DEFAULT_FILTER_SPECS,
    query_count: int = 15,
    k: int = 10,
    ef_search: int = 40,
    seed: int = 13,
) -> list[FilterTierResult]:
    """Evaluate filter latency, result counts, and recall across selectivity tiers."""
    total_chunks = int(
        await session.scalar(
            select(func.count())
            .select_from(Chunk)
            .where(Chunk.strategy == strategy, Chunk.embedding.is_not(None))
        )
        or 0
    )
    total_docs = int(
        await session.scalar(
            select(func.count(func.distinct(Chunk.document_id))).where(
                Chunk.strategy == strategy, Chunk.embedding.is_not(None)
            )
        )
        or 0
    )
    sample_rows = (
        await session.execute(
            select(Chunk.id, Chunk.embedding).where(
                Chunk.strategy == strategy, Chunk.embedding.is_not(None)
            )
        )
    ).all()
    await session.rollback()

    if not sample_rows:
        raise RuntimeError("No indexed vectors found in chunks.embedding.")

    picks = random.Random(seed).sample(sample_rows, min(query_count, len(sample_rows)))
    queries = [[float(x) for x in vec] for _, vec in picks]
    pg_ver = await pgvector_version(session)
    await session.rollback()
    supports_iterative = pg_ver >= (0, 8)

    results: list[FilterTierResult] = []
    for label, filters, notes in filter_specs:
        match_chunks = int(
            await session.scalar(
                with_filters(
                    select(func.count())
                    .select_from(Chunk)
                    .where(Chunk.strategy == strategy, Chunk.embedding.is_not(None)),
                    filters,
                )
            )
            or 0
        )
        match_docs = int(
            await session.scalar(
                with_filters(
                    select(func.count(func.distinct(Chunk.document_id))).where(
                        Chunk.strategy == strategy, Chunk.embedding.is_not(None)
                    ),
                    filters,
                )
            )
            or 0
        )
        await session.rollback()

        exact_sets: list[set[int]] = []
        exact_ms: list[float] = []
        exact_counts: list[int] = []
        off_recalls: list[float] = []
        off_ms: list[float] = []
        off_counts: list[int] = []
        strict_recalls: list[float] = []
        strict_ms: list[float] = []
        strict_counts: list[int] = []

        off_settings = [f"SET LOCAL hnsw.ef_search = {int(ef_search)}"]
        strict_settings = [f"SET LOCAL hnsw.ef_search = {int(ef_search)}"]
        if supports_iterative:
            off_settings.append("SET LOCAL hnsw.iterative_scan = off")
            strict_settings.append("SET LOCAL hnsw.iterative_scan = strict_order")

        for qvec in queries:
            stmt = _filtered_ids_stmt(qvec, strategy, filters, k)
            e_ids, e_time = await _timed_ids(
                session,
                ["SET LOCAL enable_indexscan = off", "SET LOCAL enable_bitmapscan = off"],
                stmt,
            )
            truth = set(e_ids)
            exact_sets.append(truth)
            exact_ms.append(e_time)
            exact_counts.append(len(e_ids))

            o_ids, o_time = await _timed_ids(session, off_settings, stmt)
            off_recalls.append(_recall_at_k(truth, o_ids, k))
            off_ms.append(o_time)
            off_counts.append(len(o_ids))

            s_ids, s_time = await _timed_ids(session, strict_settings, stmt)
            strict_recalls.append(_recall_at_k(truth, s_ids, k))
            strict_ms.append(s_time)
            strict_counts.append(len(s_ids))

        first_stmt = _filtered_ids_stmt(queries[0], strategy, filters, k)
        explain_off = await _explain_filtered(session, off_settings, first_stmt)
        explain_strict = await _explain_filtered(session, strict_settings, first_stmt)
        print(
            f"  filter {label}: chunks={match_chunks}, "
            f"off_recall={statistics.mean(off_recalls):.1%}, "
            f"strict_recall={statistics.mean(strict_recalls):.1%}",
            flush=True,
        )

        results.append(
            FilterTierResult(
                label=label,
                filters=filters,
                notes=notes,
                matching_chunks=match_chunks,
                total_chunks=total_chunks,
                chunk_pct=(100.0 * match_chunks / total_chunks) if total_chunks else 0.0,
                matching_docs=match_docs,
                total_docs=total_docs,
                doc_pct=(100.0 * match_docs / total_docs) if total_docs else 0.0,
                k=k,
                ef_search=ef_search,
                exact_avg_returned=statistics.mean(exact_counts),
                exact_p95_ms=p95(exact_ms),
                exact_median_ms=statistics.median(exact_ms),
                off_avg_returned=statistics.mean(off_counts),
                off_min_returned=min(off_counts),
                off_short_queries=sum(1 for c in off_counts if c < k),
                off_recall=statistics.mean(off_recalls),
                off_p95_ms=p95(off_ms),
                off_median_ms=statistics.median(off_ms),
                strict_avg_returned=statistics.mean(strict_counts),
                strict_min_returned=min(strict_counts),
                strict_short_queries=sum(1 for c in strict_counts if c < k),
                strict_recall=statistics.mean(strict_recalls),
                strict_p95_ms=p95(strict_ms),
                strict_median_ms=statistics.median(strict_ms),
                explain_off=explain_off,
                explain_strict=explain_strict,
            )
        )
    return results


def format_filter_markdown(results: list[FilterTierResult]) -> str:
    """Format Stretch 2 filter comparison results as Markdown table."""
    lines = [
        (
            "| Filter | Docs (%) | Chunks (%) | Exact p95/med ms | "
            "HNSW `off` recall@k (min ret, short) | "
            "HNSW `strict_order` recall@k (min ret, short) | `strict_order` p95/med ms |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in results:
        off_cell = (
            f"{r.off_recall:.1%} (min={r.off_min_returned}/{r.k}, short={r.off_short_queries})"
        )
        strict_cell = (
            f"{r.strict_recall:.1%} (min={r.strict_min_returned}/{r.k}, "
            f"short={r.strict_short_queries})"
        )
        lines.append(
            f"| {r.label} | {r.matching_docs}/{r.total_docs} ({r.doc_pct:.1f}%) "
            f"| {r.matching_chunks}/{r.total_chunks} ({r.chunk_pct:.1f}%) "
            f"| {r.exact_p95_ms:.1f} / {r.exact_median_ms:.1f} "
            f"| {off_cell} "
            f"| {strict_cell} "
            f"| {r.strict_p95_ms:.1f} / {r.strict_median_ms:.1f} |"
        )
    return "\n".join(lines)


def load_semantic_cases(path: Path = Path("eval/semantic_no_keyword.jsonl")) -> list[SemanticCase]:
    """Load Stretch 3 no-keyword semantic cases with expected corpus paths and explanations."""
    cases: list[SemanticCase] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        raw = json.loads(stripped)
        cases.append(
            SemanticCase(
                case=Case(q=str(raw["q"]), expect=list(raw.get("expect") or [])),
                expected_path=str(raw.get("expected_path") or ""),
                rationale=str(raw.get("rationale") or ""),
            )
        )
    return cases


async def load_cached_vectors(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str = "structure",
) -> list[tuple[dict[str, Any], list[float]]]:
    """Load non-parent chunk citations paired with cached vectors without pulling `embedding`."""
    stmt = (
        select(
            Chunk.page_no,
            Chunk.page_end,
            Chunk.metadata_,
            Document.external_id,
            Document.title,
            Document.source_url,
            EmbeddingCache.vector,
        )
        .join(Document, Document.id == Chunk.document_id)
        .join(EmbeddingCache, EmbeddingCache.sha256 == Chunk.sha256)
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            EmbeddingCache.model == embedder.model,
            EmbeddingCache.dims == embedder.dims,
        )
    )
    rows: list[tuple[dict[str, Any], list[float]]] = []
    for page_no, page_end, metadata_, ext_id, title, url, vector in await session.execute(stmt):
        meta = metadata_ or {}
        row = {
            "document": title,
            "url": url,
            "path": meta.get("path") or meta.get("external_id") or ext_id or "",
            "page_no": page_no,
            "page_end": page_end,
        }
        rows.append((row, list(vector)))
    await session.rollback()
    return rows


def _rank_top(
    question_vec: list[float],
    rows: list[tuple[dict[str, Any], list[float]]],
    k: int,
) -> list[dict[str, Any]]:
    """Rank cached chunk vectors by descending cosine similarity."""
    scored = sorted(
        ((cosine(question_vec, vector), row) for row, vector in rows),
        key=lambda pair: pair[0],
        reverse=True,
    )
    return [{**row, "score": round(score, 4)} for score, row in scored[:k]]


async def evaluate_semantic_cases(
    embedder: Embedder,
    rows: list[tuple[dict[str, Any], list[float]]],
    cases: list[SemanticCase],
    *,
    k: int = 5,
    top_pool: int = 20,
) -> SemanticModelResult:
    """Embed non-keyword troubleshooting scenarios and score Hit@k and MRR against `rows`."""
    if not rows:
        raise RuntimeError(f"No cached vectors available for {embedder.model} @ {embedder.dims}.")

    started = time.perf_counter()
    qvecs = await embedder.embed([sc.case.q for sc in cases], query=True)
    ms_per_query = (time.perf_counter() - started) * 1000 / max(1, len(cases))

    ranks: list[int | None] = []
    q_results: list[SemanticQuestionResult] = []
    for idx, (sc, qvec) in enumerate(zip(cases, qvecs, strict=True), start=1):
        ranked = _rank_top(qvec, rows, max(k, top_pool))
        rank = first_hit(sc.case, ranked)
        ranks.append(rank)
        top1 = ranked[0] if ranked else {}
        expected_label = ", ".join(str(e.get("doc", "")) for e in sc.case.expect)
        q_results.append(
            SemanticQuestionResult(
                index=idx,
                question=sc.case.q,
                expected=expected_label,
                expected_path=sc.expected_path,
                rationale=sc.rationale,
                rank=rank,
                top_score=float(top1.get("score") or 0.0),
                top_document=str(top1.get("document") or ""),
                top_path=str(top1.get("path") or ""),
                top_page=int(top1.get("page_no") or 0),
                hit=rank is not None and rank <= k,
            )
        )

    metrics = summarise(ranks, k=k)
    return SemanticModelResult(
        model_label=f"{embedder.model} @ {embedder.dims}",
        vector_count=len(rows),
        dims=embedder.dims,
        hit_at_k=metrics["hit"],
        mrr=metrics["mrr"],
        k=k,
        ms_per_query=ms_per_query,
        rows=q_results,
    )


def format_semantic_markdown(result: SemanticModelResult) -> str:
    """Format per-question Stretch 3 no-keyword evaluation table as Markdown."""
    lines = [
        f"Model: `{result.model_label}` over `{result.vector_count:,}` cached vectors — "
        f"Hit@{result.k}: **{result.hit_at_k:.1%}**, MRR: **{result.mrr:.3f}** "
        f"({result.ms_per_query:.1f} ms/query).",
        "",
        "| # | Expected doc | Rank | Hit@5 | Top-1 score | Top-1 retrieved path |",
        "| ---: | --- | ---: | :---: | ---: | --- |",
    ]
    for r in result.rows:
        rank_str = str(r.rank) if r.rank is not None else "-"
        hit_str = "PASS" if r.hit else "MISS"
        lines.append(
            f"| {r.index} | `{r.expected}` | {rank_str} | {hit_str} "
            f"| {r.top_score:.4f} | `{r.top_path}` (p.{r.top_page}) |"
        )
    return "\n".join(lines)


def halfvec_megabytes(chunks: float, dims: int) -> float:
    """Estimate float16 (`halfvec`) vector payload size at 2 bytes per dimension."""
    return chunks * dims * 2 / 1e6


def compute_halfvec_scales(
    *,
    current_chunks: int,
    current_pages: int,
    current_files: int,
    dims: int = 768,
    target_pages: int = 2500,
    target_files: int = 500,
) -> list[HalfvecScaleRow]:
    """Compute exact float32 vs halfvec payload storage across three corpus scales."""
    chunks_per_page = current_chunks / max(1, current_pages)
    chunks_per_file = current_chunks / max(1, current_files)
    specs: list[tuple[str, float, float | None, float | None]] = [
        ("Current Neon corpus", float(current_chunks), float(current_pages), float(current_files)),
        (
            f"Target ({target_pages:,} pages)",
            chunks_per_page * target_pages,
            float(target_pages),
            None,
        ),
        (
            f"Target ({target_files:,} files)",
            chunks_per_file * target_files,
            None,
            float(target_files),
        ),
    ]
    rows: list[HalfvecScaleRow] = []
    for label, chunks, pages, files in specs:
        f32 = megabytes(chunks, dims)
        f16 = halfvec_megabytes(chunks, dims)
        saved = f32 - f16
        pct = (saved / f32 * 100.0) if f32 > 0 else 0.0
        rows.append(
            HalfvecScaleRow(
                label=label,
                chunks=chunks,
                pages=pages,
                files=files,
                dims=dims,
                bytes_per_float32=dims * 4,
                bytes_per_halfvec=dims * 2,
                float32_mb=f32,
                halfvec_mb=f16,
                saved_mb=saved,
                saved_pct=pct,
            )
        )
    return rows


def format_halfvec_markdown(rows: list[HalfvecScaleRow]) -> str:
    """Format Stretch 4 float32 vs halfvec comparison table as Markdown."""
    lines = [
        (
            "| Scale | Chunks | `vector(768)` float32 | `halfvec(768)` float16 "
            "| Saved (MB) | Saved (%) |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        lines.append(
            f"| {r.label} | {r.chunks:,.0f} | {r.float32_mb:.2f} MB | {r.halfvec_mb:.2f} MB "
            f"| {r.saved_mb:.2f} MB | {r.saved_pct:.1f}% |"
        )
    return "\n".join(lines)


async def measure_corpus_counts(
    session: AsyncSession, *, strategy: str = "structure"
) -> dict[str, Any]:
    """Read current indexed chunk count, pages, files, and Postgres table/HNSW index bytes."""
    row = (
        (
            await session.execute(
                text(
                    """
                SELECT
                  COUNT(*) FILTER (WHERE strategy = :strategy AND embedding IS NOT NULL) AS chunks,
                  COUNT(DISTINCT document_id)
                    FILTER (WHERE strategy = :strategy AND embedding IS NOT NULL) AS files,
                  (SELECT COUNT(*) FROM pages WHERE document_id IN (
                      SELECT DISTINCT document_id FROM chunks
                      WHERE strategy = :strategy AND embedding IS NOT NULL
                  )) AS pages,
                  pg_relation_size('chunks') AS chunks_table_bytes,
                  pg_relation_size('ix_chunks_embedding_hnsw') AS hnsw_index_bytes,
                  pg_total_relation_size('chunks') AS chunks_total_bytes
                FROM chunks
                """
                ),
                {"strategy": strategy},
            )
        )
        .mappings()
        .one()
    )
    await session.rollback()
    return {k: int(v or 0) for k, v in row.items()}


async def main_async(args: argparse.Namespace) -> int:
    """Execute requested D13 stretch experiments cleanly without modifying DB records."""
    settings = get_settings()
    engine = make_engine(settings)
    payload: dict[str, Any] = {}
    try:
        async with make_sessionmaker(engine)() as session:
            if args.section in ("all", "filters"):
                filter_results = await run_filter_bench(
                    session,
                    strategy=settings.chunk_strategy,
                    query_count=args.queries,
                    k=args.k,
                    ef_search=args.ef,
                    seed=args.seed,
                )
                payload["filters"] = [asdict(r) for r in filter_results]
                print("\n=== STRETCH 2: FILTER PERFORMANCE & RECALL ===")
                print(format_filter_markdown(filter_results))

            if args.section in ("all", "semantic"):
                semantic_cases = load_semantic_cases(args.semantic_set)
                semantic_out: list[dict[str, Any]] = []
                print("\n=== STRETCH 3: SEMANTIC SEARCH WITHOUT KEYWORD OVERLAP ===")
                for spec in args.models:
                    name, _, size = spec.partition("@")
                    dims = int(size) if size else None
                    if not name.startswith("local:"):
                        raise RuntimeError(
                            f"Refusing non-local model '{spec}' during offline/cache benchmark."
                        )
                    embedder = build_embedder(settings, name, dims)
                    if embedder is None:
                        raise RuntimeError(f"Could not construct embedder for '{spec}'.")
                    print(f"  loading cached vectors for {spec}...", flush=True)
                    rows = await load_cached_vectors(
                        session, embedder, strategy=settings.chunk_strategy
                    )
                    print(
                        f"  loaded {len(rows)} vectors; scoring {len(semantic_cases)} queries...",
                        flush=True,
                    )
                    res = await evaluate_semantic_cases(
                        embedder, rows, semantic_cases, k=args.semantic_k
                    )
                    semantic_out.append(asdict(res))
                    print("\n" + format_semantic_markdown(res))
                payload["semantic"] = semantic_out

            if args.section in ("all", "halfvec"):
                counts = await measure_corpus_counts(session, strategy=settings.chunk_strategy)
                scales = compute_halfvec_scales(
                    current_chunks=counts["chunks"],
                    current_pages=counts["pages"],
                    current_files=counts["files"],
                    dims=settings.embed_dims,
                    target_pages=args.target_pages,
                    target_files=args.target_files,
                )
                payload["halfvec"] = {
                    "measured": counts,
                    "scales": [asdict(s) for s in scales],
                }
                print("\n=== STRETCH 4: HALFVEC CAPACITY ANALYSIS ===")
                print(
                    f"Measured chunks={counts['chunks']:,}, pages={counts['pages']:,}, "
                    f"files={counts['files']:,}, "
                    f"hnsw_index_mb={counts['hnsw_index_bytes'] / 1e6:.2f}"
                )
                print(format_halfvec_markdown(scales))
    finally:
        await engine.dispose()

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to {args.json_out}")
    return 0


def main() -> int:
    """CLI entrypoint."""
    args = build_arg_parser().parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
