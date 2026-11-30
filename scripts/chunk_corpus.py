"""Cut every parsed document in PostgreSQL into chunks for one strategy.

Usage:
    uv run python scripts/chunk_corpus.py --strategy structure
    uv run python scripts/chunk_corpus.py --strategy fixed
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time

from kubeguide.config import get_settings
from kubeguide.db.chunks import ChunkRepository
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.chunk import chunk_pages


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


async def run_chunk_corpus(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)
    started = time.perf_counter()
    docs_count = 0
    total_chunks = 0

    try:
        async with session_factory() as session:
            repo = ChunkRepository(session)
            todo = await repo.todo(args.strategy, rebuild=args.rebuild)
            if args.limit is not None:
                todo = todo[: args.limit]
            if not todo:
                print("Nothing to do")
                return 0
            for doc in todo:
                pages = await repo.pages(doc.id)
                if not pages:
                    continue
                pieces = chunk_pages(
                    pages,
                    strategy=args.strategy,
                    max_tokens=args.tokens,
                    overlap=args.overlap,
                )
                total_chunks += await repo.replace(doc, args.strategy, pieces)
                docs_count += 1
    finally:
        await engine.dispose()

    elapsed = time.perf_counter() - started
    print(
        f"{args.strategy}: {docs_count} document(s) -> {total_chunks} chunk(s) in {elapsed:.1f} s"
    )
    return 0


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
