"""Offline evaluation CLI comparing KubeGuide chunking strategies.

Usage:
    python -m uv run python scripts/eval_chunks.py
    python -m uv run python scripts/eval_chunks.py --limit 50 --format json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from kubeguide.config import get_settings
from kubeguide.ingest.chunk_eval import (
    compare_chunk_strategies,
    format_chunk_eval_markdown,
    load_local_parsed_corpus,
)


def build_arg_parser(
    default_tokens: int = 400, default_overlap: int = 60
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate structure vs fixed chunking quality offline from the local manifest."
    )
    parser.add_argument("--manifest", type=Path, default=Path("data/manifest.jsonl"))
    parser.add_argument("--tokens", type=int, default=default_tokens)
    parser.add_argument("--overlap", type=int, default=default_overlap)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--format", choices=["markdown", "json"], default="markdown")
    parser.add_argument(
        "--out", type=Path, default=None, help="Optional file path to write report."
    )
    return parser


def main() -> int:
    settings = get_settings()
    parser = build_arg_parser(
        default_tokens=settings.chunk_tokens,
        default_overlap=settings.chunk_overlap,
    )
    args = parser.parse_args()
    corpus_docs, skipped = load_local_parsed_corpus(args.manifest, limit=args.limit)
    report = compare_chunk_strategies(
        corpus_docs,
        max_tokens=args.tokens,
        overlap=args.overlap,
        skipped_documents=skipped,
    )
    rendered = (
        json.dumps(report, indent=2)
        if args.format == "json"
        else format_chunk_eval_markdown(report)
    )
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
