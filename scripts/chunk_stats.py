"""Measure chunking strategies and display seeded spot-check samples.

Usage:
    uv run python scripts/chunk_stats.py
    uv run python scripts/chunk_stats.py --spot 5 --strategy structure
    uv run python scripts/chunk_stats.py --spot 5 --strategy fixed
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from pathlib import Path
from typing import Any

from kubeguide.config import get_settings
from kubeguide.db.chunks import BUCKETS, ChunkRepository

CHUNKS_START = "<!-- chunks:start -->"
CHUNKS_END = "<!-- chunks:end -->"


def format_stats_markdown(rows: list[dict[str, Any]], limit_tokens: int) -> str:
    """Format strategy comparison metrics and token histogram as GitHub Markdown."""
    lines = [
        "### Chunks measurement (Day 11)",
        "",
        (
            "| Strategy | Docs | Chunks | Parents | Median | p10 | p90 | Max | "
            "Tiny (<20) | Over limit | Duplicates | Biggest doc |"
        ),
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for s in rows:
        lines.append(
            f"| `{s['strategy']}` | {s['documents']:,} | {s['chunks']:,} | {s['parents']:,} | "
            f"{s['median']:,} | {s['p10']:,} | {s['p90']:,} | {s['max']:,} | "
            f"{s['tiny']:,} | {s['over']:,} | {s['duplicates']:,} | {s['biggest']} |"
        )
    lines.extend(["", f"Token histogram (target <= {limit_tokens} tokens):", ""])
    bucket_labels = [
        *(f"{a}-{b - 1}" for a, b in zip(BUCKETS, BUCKETS[1:], strict=False)),
        f"{BUCKETS[-1]}+",
    ]
    lines.append("| Range | " + " | ".join(bucket_labels) + " |")
    lines.append("| --- | " + " | ".join(["---:"] * len(bucket_labels)) + " |")
    for s in rows:
        counts = " | ".join(f"{n:,}" for n in s["histogram"])
        lines.append(f"| `{s['strategy']}` | {counts} |")
    return "\n".join(lines)


def write_notes_block(block: str, notes_path: Path = Path("NOTES.md")) -> bool:
    """Replace content between <!-- chunks:start --> and <!-- chunks:end --> in NOTES.md."""
    if not notes_path.exists():
        return False
    text = notes_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"{re.escape(CHUNKS_START)}.*?{re.escape(CHUNKS_END)}", re.DOTALL)
    replacement = f"{CHUNKS_START}\n{block}\n{CHUNKS_END}"
    if pattern.search(text):
        updated = pattern.sub(replacement, text, count=1)
    else:
        updated = text.rstrip() + f"\n\n{replacement}\n"
    notes_path.write_text(updated, encoding="utf-8")
    return True


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = None
    try:
        from kubeguide.db.session import make_engine, make_sessionmaker

        engine = make_engine(settings)
        session_factory = make_sessionmaker(engine)
        async with session_factory() as session:
            repo = ChunkRepository(session)
            if args.spot:
                samples = await repo.sample(args.strategy, args.spot, args.seed)
                for idx, item in enumerate(samples, start=1):
                    heading_str = " > ".join(item["headings"]) if item["headings"] else "(none)"
                    print(
                        f"[{idx}] id={item['id']} | {item['document']} | page {item['page']} "
                        f"| kind={item['kind']} | tokens={item['tokens']} | section={heading_str}"
                    )
                    print(item["text"])
                    print("-" * 60)
                return 0

            stats_rows = [
                await repo.stats("structure", settings.chunk_tokens),
                await repo.stats("fixed", settings.chunk_tokens),
            ]
    finally:
        if engine is not None:
            await engine.dispose()

    block = format_stats_markdown(stats_rows, settings.chunk_tokens)
    print(block)
    if write_notes_block(block):
        print("\nWritten to NOTES.md between the chunks markers.")
    return 0


def build_arg_parser(default_strategy: str = "structure") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Show chunking stats or spot samples.")
    parser.add_argument("--spot", type=int, default=0, help="Show N seeded random chunks")
    parser.add_argument("--seed", type=int, default=11, help="Random seed for --spot")
    parser.add_argument("--strategy", default=default_strategy, choices=["structure", "fixed"])
    return parser


def main() -> int:
    settings = get_settings()
    parser = build_arg_parser(default_strategy=settings.chunk_strategy)
    args = parser.parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
