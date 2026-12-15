"""Embed every chunk that has no vector yet, then copy vectors into `chunks.embedding`.

Usage:
    python -m uv run python scripts/embed_corpus.py --limit 32
    python -m uv run python scripts/embed_corpus.py
    python -m uv run python scripts/embed_corpus.py --model gemini-embedding-2
    python -m uv run python scripts/embed_corpus.py --model local:BAAI/bge-small-en-v1.5
    python -m uv run python scripts/embed_corpus.py --reindex

Vectors go to `embedding_cache`, keyed by chunk hash, model, and size. Vectors for
`(EMBED_MODEL, EMBED_DIMS)` are then copied onto `chunks.embedding` for HNSW search.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from typing import Any

from kubeguide.config import Settings, get_settings
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.embed import (
    Embedder,
    EmbeddingError,
    TokenPace,
    build_embedder,
    cache_counts,
    embed_chunks,
)
from kubeguide.retrieval.vector import clear_embeddings, index_embeddings


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", help="default: EMBED_MODEL ('local:name' runs on CPU)")
    parser.add_argument("--dims", type=int, help="vector size (default: EMBED_DIMS)")
    parser.add_argument("--strategy", help="default: CHUNK_STRATEGY")
    parser.add_argument("--limit", type=int, default=0, help="embed at most N texts")
    parser.add_argument("--tpm", type=int, help="tokens a minute (default: EMBED_TPM)")
    parser.add_argument(
        "--reindex",
        action="store_true",
        help="empty chunks.embedding first (after changing EMBED_MODEL or EMBED_DIMS)",
    )
    return parser


async def _sync_chunk_index(
    session: Any,
    settings: Settings,
    embedder: Embedder,
    strategy: str,
    *,
    reindex: bool,
) -> int | None:
    mine = (embedder.model, embedder.dims) == (settings.embed_model, settings.embed_dims)
    if not (mine and strategy == settings.chunk_strategy):
        return None
    if reindex:
        print(f"cleared {await clear_embeddings(session)} old vectors")
    indexed = await index_embeddings(session, embedder.model, embedder.dims, strategy)
    print(f"indexed={indexed} chunk(s) now have a vector in chunks.embedding")
    return indexed


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    embedder = build_embedder(settings, args.model, args.dims)
    if embedder is None:
        print("No GEMINI_API_KEY (or EMBED_API_KEY) in .env: nothing can be embedded.")
        return 1

    strategy = args.strategy or settings.chunk_strategy
    engine = make_engine(settings)
    started = time.perf_counter()

    def progress(done: int, total: int) -> None:
        print(f"... {done} of {total}", flush=True)

    try:
        async with make_sessionmaker(engine)() as session:
            before = await cache_counts(session, embedder, strategy)
            print(
                f"{embedder.model} ({embedder.dims} numbers), strategy {strategy}: "
                f"{before['texts']} chunk texts, {before['cached']} in the cache, "
                f"{before['missing']} to embed"
            )
            try:
                made = await embed_chunks(
                    session,
                    embedder,
                    strategy,
                    batch=settings.embed_batch,
                    pace=TokenPace(args.tpm or settings.embed_tpm),
                    limit=args.limit,
                    progress=progress,
                )
            except EmbeddingError as error:
                print(f"\nStopped: {error}\nWhat was embedded so far is saved.")
                await _sync_chunk_index(
                    session,
                    settings,
                    embedder,
                    strategy,
                    reindex=getattr(args, "reindex", False),
                )
                return 1
            await _sync_chunk_index(
                session,
                settings,
                embedder,
                strategy,
                reindex=getattr(args, "reindex", False),
            )
    finally:
        await engine.dispose()
        if hasattr(embedder, "aclose"):
            await embedder.aclose()

    seconds = time.perf_counter() - started
    megabytes = made["embedded"] * embedder.dims * 4 / 1e6
    print(
        f"embedded={made['embedded']} tokens={made['tokens']:,} requests={made['batches']} "
        f"seconds={seconds:.0f} new_vectors_mb={megabytes:.1f}"
    )
    return 0


def main() -> int:
    args = build_arg_parser().parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
