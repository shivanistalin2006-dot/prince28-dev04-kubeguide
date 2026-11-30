"""Offline corpus integrity and parse/extraction coverage audit report.

Usage:
    uv run python scripts/corpus_audit.py [--json] [--db]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sqlalchemy import select

from kubeguide.config import get_settings
from kubeguide.db.models import Document
from kubeguide.db.session import make_engine, make_sessionmaker
from kubeguide.ingest.audit import audit_corpus_integrity, audit_parse_and_extraction_coverage


async def _fetch_db_metadata() -> list[dict[str, Any]]:
    settings = get_settings()
    engine = make_engine(settings)
    session_factory = make_sessionmaker(engine)
    try:
        async with session_factory() as session:
            docs = (
                await session.scalars(select(Document).where(Document.doc_type != "record"))
            ).all()
            return [{"id": d.external_id, **(d.metadata_ or {})} for d in docs]
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit corpus integrity and extraction coverage.")
    parser.add_argument("--manifest", type=Path, default=Path("data/manifest.jsonl"))
    parser.add_argument("--sources", type=Path, default=Path("data/sources.csv"))
    parser.add_argument("--db", action="store_true", help="Also query PostgreSQL metadata coverage")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    integrity = audit_corpus_integrity(manifest_path=args.manifest, sources_path=args.sources)
    db_docs = asyncio.run(_fetch_db_metadata()) if args.db else None
    coverage = audit_parse_and_extraction_coverage(manifest_path=args.manifest, db_docs=db_docs)

    if args.json:
        print(
            json.dumps(
                {"integrity": asdict(integrity), "coverage": asdict(coverage)},
                indent=2,
            )
        )
        return 0

    print("=== Corpus Integrity ===")
    print(
        f"manifest_entries={integrity.manifest_entries} "
        f"invalid_lines={integrity.invalid_manifest_lines} "
        f"unique_paths={integrity.unique_paths} unique_hashes={integrity.unique_hashes}"
    )
    print(
        f"missing_licences={integrity.missing_licences} "
        f"unpinned_git={integrity.unpinned_git_records} "
        f"missing_raw={len(integrity.missing_raw_files)} "
        f"sha_mismatches={len(integrity.sha_mismatches)} "
        f"crlf_only_mismatches={len(integrity.crlf_only_mismatches)}"
    )
    print(
        f"dup_paths={len(integrity.duplicate_paths)} "
        f"dup_urls={len(integrity.duplicate_urls)} "
        f"dup_hashes={len(integrity.duplicate_hashes)} "
        f"unmanifested={len(integrity.unmanifested_files)}"
    )
    print("\n=== Parse & Extraction Coverage ===")
    print(
        f"total_manifest={coverage.total_manifest} parsed_ok={coverage.parsed_ok} "
        f"pages={coverage.extracted_pages} chars={coverage.extracted_chars} "
        f"est_tokens={coverage.est_tokens}"
    )
    print(
        f"recoverable_failures={coverage.parse_failures_recoverable} "
        f"permanent_failures={coverage.parse_failures_permanent} "
        f"scanned={coverage.scanned_no_text_layer} unsupported={coverage.unsupported} "
        f"reasons={coverage.failure_reasons}"
    )
    if args.db:
        print(
            f"db_metadata: complete={coverage.metadata_completed} "
            f"partial={coverage.metadata_partial} "
            f"pending={coverage.metadata_pending} "
            f"failed={coverage.metadata_failed}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
