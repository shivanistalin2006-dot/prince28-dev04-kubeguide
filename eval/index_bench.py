"""Measure exact scan vs HNSW recall@k and latency across `hnsw.ef_search` values.

Usage:
    python -m uv run python eval/index_bench.py
    python -m uv run python eval/index_bench.py --ef 10 40 200 --queries 100

Each query is the vector of an existing indexed chunk (no model call). Ground truth comes
from an exact scan (`enable_indexscan = off`), then HNSW is timed at each `ef_search`.
The table and redacted `EXPLAIN ANALYZE` plan are written between index markers in NOTES.md.
"""

from __future__ import annotations

import argparse
import asyncio
import random
import re
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from kubeguide.config import get_settings
from kubeguide.db.models import Chunk
from kubeguide.db.session import make_engine, make_sessionmaker

START, END = "<!-- index:start -->", "<!-- index:end -->"
SQL = (
    "SELECT id FROM chunks WHERE embedding IS NOT NULL AND strategy = :strategy "
    "ORDER BY embedding <=> CAST(:q AS vector) LIMIT :k"
)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--ef", type=int, nargs="+", default=[10, 40, 100])
    parser.add_argument("--queries", type=int, default=50)
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--seed", type=int, default=13)
    parser.add_argument("--notes", default="NOTES.md")
    return parser


def p95(values: list[float]) -> float:
    """Return the 95th percentile from a non-empty list of latency values."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))]


async def timed(
    session: AsyncSession, settings_sql: list[str], params: dict[str, Any]
) -> tuple[list[int], float]:
    """Execute planner settings and benchmark query in one transaction; return `(ids, ms)`."""
    async with session.begin():
        for line in settings_sql:
            await session.execute(text(line))
        started = time.perf_counter()
        ids = list(await session.scalars(text(SQL), params))
        return ids, (time.perf_counter() - started) * 1000


def format_report(
    total_vectors: int,
    query_count: int,
    k: int,
    exact_ms: list[float],
    results: list[tuple[int, float, float, float]],
    first_ef: int,
    plan_text: str,
) -> str:
    """Render benchmark results and sanitized `EXPLAIN ANALYZE` plan as Markdown."""
    lines = [
        f"{total_vectors:,} vectors, {query_count} queries, k = {k}.",
        "",
        f"| Search | recall@{k} | p95 ms | median ms |",
        "| --- | ---: | ---: | ---: |",
        (f"| Exact (no index) | 100% | {p95(exact_ms):.1f} | {statistics.median(exact_ms):.1f} |"),
    ]
    for ef, recall, slow, mid in results:
        lines.append(f"| HNSW, ef_search = {ef} | {recall:.0%} | {slow:.1f} | {mid:.1f} |")
    lines += ["", f"EXPLAIN ANALYZE (ef_search = {first_ef}):", "", "```", plan_text, "```"]
    return "\n".join(lines)


def write_notes(path: Path, block: str) -> None:
    """Insert or replace benchmark output between `<!-- index:start -->` and `<!-- index:end -->`."""  # noqa: E501
    old = path.read_text(encoding="utf-8") if path.exists() else "# Notes\n"
    body = f"{START}\n{block}\n{END}"
    if START in old and END in old:
        new = old[: old.index(START)] + body + old[old.index(END) + len(END) :]
    else:
        new = old.rstrip("\n") + f"\n\n## D13 · The index: recall against speed\n\n{body}\n"
    path.write_text(new, encoding="utf-8")


async def main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings)
    strategy = settings.chunk_strategy
    try:
        async with make_sessionmaker(engine)() as session:
            rows = (
                await session.execute(
                    select(Chunk.id, Chunk.embedding).where(
                        Chunk.embedding.is_not(None), Chunk.strategy == strategy
                    )
                )
            ).all()
            await session.commit()
            if len(rows) < args.k * 2:
                print(
                    "Too few indexed chunks. Run: python -m uv run python scripts/embed_corpus.py"
                )
                return 1

            picks = random.Random(args.seed).sample(rows, min(args.queries, len(rows)))
            queries = [str([float(x) for x in vector]) for _, vector in picks]
            exact: list[set[int]] = []
            exact_ms: list[float] = []
            for q in queries:
                ids, ms = await timed(
                    session,
                    ["SET LOCAL enable_indexscan = off", "SET LOCAL enable_bitmapscan = off"],
                    {"q": q, "k": args.k, "strategy": strategy},
                )
                exact.append(set(ids))
                exact_ms.append(ms)

            results: list[tuple[int, float, float, float]] = []
            for ef in args.ef:
                recalls: list[float] = []
                times: list[float] = []
                for q, truth in zip(queries, exact, strict=True):
                    ids, ms = await timed(
                        session,
                        [f"SET LOCAL hnsw.ef_search = {int(ef)}"],
                        {"q": q, "k": args.k, "strategy": strategy},
                    )
                    recalls.append(len(truth & set(ids)) / args.k)
                    times.append(ms)
                results.append((ef, statistics.mean(recalls), p95(times), statistics.median(times)))

            async with session.begin():
                await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(args.ef[0])}"))
                plan = await session.scalars(
                    text("EXPLAIN ANALYZE " + SQL),
                    {"q": queries[0], "k": args.k, "strategy": strategy},
                )
                plan_text = re.sub(r"'\[[^\]]*\]'", "'[...]'", "\n".join(plan))
    finally:
        await engine.dispose()

    block = format_report(len(rows), len(queries), args.k, exact_ms, results, args.ef[0], plan_text)
    print(block)
    if "hnsw" not in plan_text.lower():
        print("\nNote: the plan does not use the HNSW index. With few rows a full scan is cheaper.")
    write_notes(Path(args.notes), block)
    print(f"\nWritten to {args.notes} between the index markers.")
    return 0


def main() -> int:
    args = build_arg_parser().parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
