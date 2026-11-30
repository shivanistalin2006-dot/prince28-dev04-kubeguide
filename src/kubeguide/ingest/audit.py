"""Corpus integrity, provenance, parse coverage, and recovery planning utilities."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kubeguide.ingest.fetch import Source, read_sources
from kubeguide.ingest.parse import ParseError, is_recoverable_parse_error, parse_file
from kubeguide.llm.extract import metadata_completeness
from kubeguide.workers.ingest import crlf_sha256_of, sha256_of


@dataclass
class IntegrityReport:
    """Consistency findings across sources, manifest, and local raw corpus files."""

    manifest_entries: int = 0
    invalid_manifest_lines: int = 0
    unique_urls: int = 0
    unique_paths: int = 0
    unique_hashes: int = 0
    by_source: dict[str, int] = field(default_factory=dict)
    by_via: dict[str, int] = field(default_factory=dict)
    missing_licences: int = 0
    unpinned_git_records: int = 0
    duplicate_paths: list[str] = field(default_factory=list)
    duplicate_urls: list[str] = field(default_factory=list)
    duplicate_hashes: list[str] = field(default_factory=list)
    missing_raw_files: list[str] = field(default_factory=list)
    sha_mismatches: list[str] = field(default_factory=list)
    crlf_only_mismatches: list[str] = field(default_factory=list)
    unmanifested_files: list[str] = field(default_factory=list)
    invalid_sources: list[str] = field(default_factory=list)
    missing_configured_urls: list[str] = field(default_factory=list)
    recovery_plan: list[dict[str, str]] = field(default_factory=list)


@dataclass
class CoverageReport:
    """Extraction and parsing readiness coverage across manifest and optional DB records."""

    total_manifest: int = 0
    parsed_ok: int = 0
    extracted_pages: int = 0
    extracted_chars: int = 0
    est_tokens: int = 0
    scanned_no_text_layer: int = 0
    unsupported: int = 0
    parse_failures_recoverable: int = 0
    parse_failures_permanent: int = 0
    failure_reasons: dict[str, int] = field(default_factory=dict)
    recovery_candidates: list[str] = field(default_factory=list)
    metadata_completed: int = 0
    metadata_partial: int = 0
    metadata_pending: int = 0
    metadata_failed: int = 0


def load_manifest_entries(manifest_path: Path) -> tuple[list[dict[str, Any]], int]:
    """Load valid JSONL manifest records and count malformed non-empty lines."""
    if not manifest_path.exists():
        return [], 0
    entries: list[dict[str, Any]] = []
    bad_lines = 0
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                entries.append(parsed)
            else:
                bad_lines += 1
        except json.JSONDecodeError:
            bad_lines += 1
    return entries, bad_lines


def audit_corpus_integrity(
    *,
    root: Path = Path("."),
    manifest_path: Path | None = None,
    sources_path: Path | None = None,
    raw_dir: Path | None = None,
) -> IntegrityReport:
    """Verify manifest/sources/raw-file provenance, hashes, duplicates, and recovery steps."""
    manifest_file = manifest_path or (root / "data" / "manifest.jsonl")
    sources_file = sources_path or (root / "data" / "sources.csv")
    raw_root = raw_dir or (root / "data" / "raw")

    entries, bad_lines = load_manifest_entries(manifest_file)
    report = IntegrityReport(
        manifest_entries=len(entries),
        invalid_manifest_lines=bad_lines,
    )

    sources_by_url: dict[str, Source] = {}
    if sources_file.exists():
        try:
            for src in read_sources(sources_file):
                sources_by_url[src.url] = src
        except ValueError as exc:
            report.invalid_sources.append(str(exc))

    path_counts: Counter[str] = Counter()
    url_counts: Counter[str] = Counter()
    hash_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    via_counts: Counter[str] = Counter()
    manifest_urls: set[str] = set()
    manifest_paths: set[Path] = set()

    for rec in entries:
        src_name = str(rec.get("source") or "")
        via = str(rec.get("via") or "")
        rel = str(rec.get("path") or "")
        url = str(rec.get("url") or "")
        sha = str(rec.get("sha256") or "").strip().lower()
        licence = str(rec.get("licence") or "").strip()

        source_counts[src_name] += 1
        via_counts[via] += 1
        if not licence:
            report.missing_licences += 1
        if via == "git" and not rec.get("commit"):
            report.unpinned_git_records += 1

        if rel:
            path_counts[rel] += 1
        if url:
            url_counts[url] += 1
            manifest_urls.add(url)
        if sha:
            hash_counts[sha] += 1

        if not rel:
            continue
        file_path = root / rel
        manifest_paths.add(file_path.resolve())
        if not file_path.is_file():
            report.missing_raw_files.append(rel)
            report.recovery_plan.append(
                {
                    "path": rel,
                    "source": src_name,
                    "via": via,
                    "action": (
                        "re-download from pinned commit via worker/fetch"
                        if via != "manual"
                        else "manual copy required"
                    ),
                }
            )
            continue

        actual = sha256_of(file_path)
        if sha and actual != sha:
            if via == "git" and crlf_sha256_of(file_path) == sha:
                report.crlf_only_mismatches.append(rel)
            else:
                report.sha_mismatches.append(rel)
                report.recovery_plan.append(
                    {
                        "path": rel,
                        "source": src_name,
                        "via": via,
                        "action": "sha256 mismatch: verify upstream file and re-fetch",
                    }
                )

    report.unique_paths = len(path_counts)
    report.unique_urls = len(url_counts)
    report.unique_hashes = len(hash_counts)
    report.by_source = dict(source_counts)
    report.by_via = dict(via_counts)
    report.duplicate_paths = sorted(k for k, v in path_counts.items() if v > 1)
    report.duplicate_urls = sorted(k for k, v in url_counts.items() if v > 1)
    report.duplicate_hashes = sorted(k for k, v in hash_counts.items() if v > 1)
    report.missing_configured_urls = sorted(u for u in sources_by_url if u not in manifest_urls)

    if raw_root.exists():
        doc_exts = {".md", ".html", ".htm", ".pdf", ".txt", ".rst"}
        for candidate in sorted(raw_root.rglob("*")):
            if not candidate.is_file() or ".git" in candidate.parts:
                continue
            if candidate.suffix.lower() not in doc_exts:
                continue
            if candidate.resolve() not in manifest_paths:
                report.unmanifested_files.append(candidate.relative_to(root).as_posix())

    return report


def audit_parse_and_extraction_coverage(
    *,
    root: Path = Path("."),
    manifest_path: Path | None = None,
    db_docs: list[dict[str, Any]] | None = None,
    prompt_version: str = "extract_v1",
) -> CoverageReport:
    """Measure local parse readiness and optional DB structured-extraction coverage."""
    manifest_file = manifest_path or (root / "data" / "manifest.jsonl")
    entries, _ = load_manifest_entries(manifest_file)
    report = CoverageReport(total_manifest=len(entries))
    reasons: Counter[str] = Counter()

    seen_hashes: set[str] = set()
    for rec in entries:
        rel = str(rec.get("path") or "")
        if not rel:
            continue
        file_path = root / rel
        if not file_path.is_file():
            reasons["missing_file"] += 1
            report.parse_failures_recoverable += 1
            report.recovery_candidates.append(rel)
            continue

        sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
        if sha in seen_hashes:
            continue
        seen_hashes.add(sha)

        try:
            parsed = parse_file(file_path)
            report.parsed_ok += 1
            report.extracted_pages += len(parsed.pages)
            chars = sum(len(page.text) for page in parsed.pages)
            report.extracted_chars += chars
        except ParseError as err:
            reasons[err.reason] += 1
            if err.reason == "no_text_layer":
                report.scanned_no_text_layer += 1
            elif err.reason == "unsupported_type":
                report.unsupported += 1
            if is_recoverable_parse_error(err.reason):
                report.parse_failures_recoverable += 1
                report.recovery_candidates.append(rel)
            else:
                report.parse_failures_permanent += 1

    report.est_tokens = report.extracted_chars // 4
    report.failure_reasons = dict(reasons)

    if db_docs is not None:
        for meta in db_docs:
            comp = metadata_completeness(meta, prompt_version=prompt_version)
            st = comp["status"]
            if st == "complete":
                report.metadata_completed += 1
            elif st == "partial":
                report.metadata_partial += 1
            elif st == "failed":
                report.metadata_failed += 1
                if comp.get("retry_class") == "recoverable":
                    path_val = str(meta.get("path") or meta.get("id") or "")
                    if path_val:
                        report.recovery_candidates.append(path_val)
            else:
                report.metadata_pending += 1

    return report
