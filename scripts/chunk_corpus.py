"""Cut every parsed document in PostgreSQL into chunks for one strategy.

Usage:
    uv run python scripts/chunk_corpus.py --strategy structure
    uv run python scripts/chunk_corpus.py --strategy fixed
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time

from kubeguide.config import get_settings
from kubeguide.db.chunks import ChunkRepository, ChunkRunMetrics, classify_chunk_error
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.chunk import chunk_pages

logger = logging.getLogger("kubeguide.chunks")


def build_arg_parser(
    default_strategy: str = "structure", default_tokens: int = 400, default_overlap: int = 60
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Chunk parsed corpus documents into PostgreSQL.")
    parser.add_argument("--strategy", default=default_strategy, choices=["structure", "fixed"])
    parser.add_argument("--tokens", type=int, default=default_tokens)
    parser.add_argument("--overlap", type=int, default=default_overlap)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument(
        "--rebuild", action="store_true", help="Re-chunk already chunked documents."
    )
    return parser


async def process_chunk_batch(
    repo: ChunkRepository,
    *,
    strategy: str,
    tokens: int = 400,
    overlap: int = 60,
    limit: int | None = None,
    rebuild: bool = False,
) -> ChunkRunMetrics:
    """Process pending documents for one strategy and return structured observability metrics."""
    started = time.perf_counter()
    metrics = ChunkRunMetrics(strategy=strategy)
    todo = await repo.todo(strategy, rebuild=rebuild)
    if limit is not None:
        todo = todo[:limit]

    for doc in todo:
        try:
            pages = await repo.pages(doc.id)
            if not pages:
                metrics.skipped_empty += 1
                continue
            pieces = chunk_pages(pages, strategy=strategy, max_tokens=tokens, overlap=overlap)
            created = await repo.replace(doc, strategy, pieces)
            parents = sum(piece.kind == "parent" for piece in pieces)
            hashes = [piece.sha256 for piece in pieces if piece.kind != "parent"]
            metrics.processed += 1
            metrics.chunks_created += created
            metrics.parents_created += parents
            metrics.duplicate_chunks += len(hashes) - len(set(hashes))
        except Exception as exc:
            category = classify_chunk_error(exc)
            metrics.record_error(category)
            logger.warning(
                "chunk_batch_doc_failed strategy=%s document_id=%s category=%s",
                strategy,
                getattr(doc, "id", None),
                category,
            )

    metrics.duration_ms = (time.perf_counter() - started) * 1000
    logger.info(
        "chunk_corpus_summary strategy=%s processed=%d skipped_empty=%d failed=%d "
        "chunks=%d parents=%d duplicates=%d duration_ms=%.1f categories=%s",
        metrics.strategy,
        metrics.processed,
        metrics.skipped_empty,
        metrics.failed,
        metrics.chunks_created,
        metrics.parents_created,
        metrics.duplicate_chunks,
        metrics.duration_ms,
        metrics.error_categories,
    )
    return metrics


async def run_chunk_corpus(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)

    try:
        async with session_factory() as session:
            repo = ChunkRepository(session)
            metrics = await process_chunk_batch(
                repo,
                strategy=args.strategy,
                tokens=args.tokens,
                overlap=args.overlap,
                limit=args.limit,
                rebuild=args.rebuild,
            )
    finally:
        await engine.dispose()

    if metrics.processed == 0 and metrics.failed == 0:
        print("Nothing to do")
        return 0

    elapsed_s = metrics.duration_ms / 1000.0
    print(
        f"{args.strategy}: {metrics.processed} document(s) -> {metrics.chunks_created} chunk(s) "
        f"({metrics.parents_created} parent(s), skipped_empty={metrics.skipped_empty}, "
        f"failed={metrics.failed}) in {elapsed_s:.1f} s"
    )
    return 1 if metrics.failed else 0


def main() -> int:
    settings = get_settings()
    parser = build_arg_parser(
        default_strategy=settings.chunk_strategy,
        default_tokens=settings.chunk_tokens,
        default_overlap=settings.chunk_overlap,
    )
    args = parser.parse_args()
    return asyncio.run(run_chunk_corpus(args))


if __name__ == "__main__":
    sys.exit(main())
