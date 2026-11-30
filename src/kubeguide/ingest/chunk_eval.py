"""Offline quality evaluation comparing KubeGuide document chunking strategies.

Reuses existing `chunk_pages`, `tokens`, `parse_file`, and `percentile` primitives
to produce deterministic, LLM-free quality metrics and Markdown/JSON reports.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from kubeguide.db.chunks import percentile
from kubeguide.ingest.chunk import STRATEGIES, Pages, Piece, chunk_pages
from kubeguide.ingest.parse import ParseError, parse_file

_TERMINAL_END = re.compile(r"(?:[.!?\"')\]`|]|```)\s*$")
_MID_SENTENCE_START = re.compile(r"^[a-z,;:\])]")


@dataclass(frozen=True)
class StrategyEvaluation:
    """Deterministic quality evaluation metrics for one chunking strategy."""

    strategy: str
    documents: int
    skipped_documents: int
    total_chunks: int
    parent_chunks: int
    linked_children: int
    orphan_children: int
    invalid_parent_links: int
    avg_tokens: float
    median_tokens: int
    min_tokens: int
    p10_tokens: int
    p90_tokens: int
    max_tokens: int
    empty_chunks: int
    duplicate_chunks: int
    clean_sentence_boundaries: int
    sentence_boundary_rate: float
    mid_sentence_starts: int
    unterminated_ends: int
    input_pages: int
    covered_pages: int
    page_coverage: float
    multi_page_chunks: int
    total_tokens: int


def is_clean_sentence_boundary(text: str, kind: str = "text") -> tuple[bool, bool, bool]:
    """Return `(is_clean_both, starts_mid_sentence, missing_terminal_end)` for one chunk."""
    stripped = text.strip()
    if not stripped:
        return False, False, True
    if kind in ("code", "table"):
        return True, False, False
    starts_mid = bool(_MID_SENTENCE_START.match(stripped))
    ends_unterminated = not bool(_TERMINAL_END.search(stripped))
    return (not starts_mid and not ends_unterminated), starts_mid, ends_unterminated


def load_local_parsed_corpus(
    manifest_path: Path = Path("data/manifest.jsonl"),
    *,
    limit: int | None = None,
) -> tuple[list[tuple[str, Pages]], int]:
    """Deterministically load and parse local corpus files referenced by `manifest_path`.

    Returns `(parsed_docs, skipped_count)` sorted by normalized relative `path`.
    """
    records = [
        json.loads(line)
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    records.sort(key=lambda rec: str(rec.get("path", "")))
    if limit is not None:
        records = records[:limit]

    parsed_docs: list[tuple[str, Pages]] = []
    skipped = 0
    seen_ids: set[str] = set()
    for rec in records:
        doc_key = str(rec.get("path") or rec.get("url") or "")
        if not doc_key or doc_key in seen_ids:
            continue
        seen_ids.add(doc_key)
        file_path = Path(doc_key)
        if not file_path.is_file():
            skipped += 1
            continue
        try:
            parsed = parse_file(file_path)
        except ParseError:
            skipped += 1
            continue
        pages: Pages = [
            (p.page_no, p.text, list(p.headings)) for p in parsed.pages if p.text.strip()
        ]
        if not pages:
            skipped += 1
            continue
        parsed_docs.append((doc_key, pages))
    return parsed_docs, skipped


def evaluate_strategy_on_corpus(
    corpus_docs: list[tuple[str, Pages]],
    strategy: str,
    *,
    max_tokens: int = 400,
    overlap: int = 60,
    skipped_documents: int = 0,
) -> StrategyEvaluation:
    """Evaluate one chunking strategy across `(doc_id, pages)` using existing `chunk_pages`."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}: use one of {sorted(STRATEGIES)}")

    sizes: list[int] = []
    hashes: list[str] = []
    parent_chunks = 0
    linked_children = 0
    orphan_children = 0
    invalid_parent_links = 0
    empty_chunks = 0
    clean_boundaries = 0
    mid_starts = 0
    unterminated_ends = 0
    multi_page_chunks = 0
    total_input_pages = 0
    total_covered_pages = 0
    evaluated_docs = 0

    for _, pages in sorted(corpus_docs, key=lambda item: item[0]):
        evaluated_docs += 1
        doc_page_set = {page_no for page_no, text, _ in pages if text.strip()}
        total_input_pages += len(doc_page_set)

        pieces: list[Piece] = chunk_pages(
            pages,
            strategy=strategy,
            max_tokens=max_tokens,
            overlap=overlap,
        )
        parent_ordinals = {piece.ordinal for piece in pieces if piece.kind == "parent"}
        parent_chunks += len(parent_ordinals)
        covered_in_doc: set[int] = set()

        for piece in pieces:
            if piece.kind == "parent":
                continue
            if piece.parent is None:
                orphan_children += 1
            elif piece.parent in parent_ordinals:
                linked_children += 1
            else:
                invalid_parent_links += 1

            if not piece.text.strip():
                empty_chunks += 1
            sizes.append(piece.tokens)
            hashes.append(piece.sha256)

            if piece.page_end > piece.page_no:
                multi_page_chunks += 1
            for page_no in range(piece.page_no, piece.page_end + 1):
                if page_no in doc_page_set:
                    covered_in_doc.add(page_no)

            clean, starts_mid, bad_end = is_clean_sentence_boundary(piece.text, piece.kind)
            clean_boundaries += int(clean)
            mid_starts += int(starts_mid)
            unterminated_ends += int(bad_end)

        total_covered_pages += len(covered_in_doc)

    sorted_sizes = sorted(sizes)
    total_chunks = len(sorted_sizes)
    total_tokens = sum(sorted_sizes)
    avg_tokens = round(total_tokens / total_chunks, 1) if total_chunks else 0.0
    boundary_rate = round(clean_boundaries / total_chunks, 4) if total_chunks else 0.0
    page_coverage = round(total_covered_pages / total_input_pages, 4) if total_input_pages else 0.0

    return StrategyEvaluation(
        strategy=strategy,
        documents=evaluated_docs,
        skipped_documents=skipped_documents,
        total_chunks=total_chunks,
        parent_chunks=parent_chunks,
        linked_children=linked_children,
        orphan_children=orphan_children,
        invalid_parent_links=invalid_parent_links,
        avg_tokens=avg_tokens,
        median_tokens=percentile(sorted_sizes, 0.50),
        min_tokens=sorted_sizes[0] if sorted_sizes else 0,
        p10_tokens=percentile(sorted_sizes, 0.10),
        p90_tokens=percentile(sorted_sizes, 0.90),
        max_tokens=sorted_sizes[-1] if sorted_sizes else 0,
        empty_chunks=empty_chunks,
        duplicate_chunks=len(hashes) - len(set(hashes)),
        clean_sentence_boundaries=clean_boundaries,
        sentence_boundary_rate=boundary_rate,
        mid_sentence_starts=mid_starts,
        unterminated_ends=unterminated_ends,
        input_pages=total_input_pages,
        covered_pages=total_covered_pages,
        page_coverage=page_coverage,
        multi_page_chunks=multi_page_chunks,
        total_tokens=total_tokens,
    )


def compare_chunk_strategies(
    corpus_docs: list[tuple[str, Pages]],
    *,
    max_tokens: int = 400,
    overlap: int = 60,
    skipped_documents: int = 0,
    strategies: tuple[str, ...] = ("structure", "fixed"),
) -> dict[str, Any]:
    """Compare chunking strategies deterministically on the same parsed corpus."""
    evaluations = [
        evaluate_strategy_on_corpus(
            corpus_docs,
            strategy,
            max_tokens=max_tokens,
            overlap=overlap,
            skipped_documents=skipped_documents,
        )
        for strategy in strategies
    ]
    by_strategy = {ev.strategy: asdict(ev) for ev in evaluations}
    recommended = max(
        evaluations,
        key=lambda ev: (
            ev.page_coverage,
            ev.sentence_boundary_rate,
            1 if ev.parent_chunks > 0 else 0,
            -ev.empty_chunks,
        ),
    ).strategy
    return {
        "max_tokens": max_tokens,
        "overlap": overlap,
        "strategies": [asdict(ev) for ev in evaluations],
        "by_strategy": by_strategy,
        "recommended": recommended,
    }


def format_chunk_eval_markdown(report: dict[str, Any]) -> str:
    """Format strategy comparison metrics as reproducible GitHub Markdown."""
    lines = [
        (
            f"### Offline Chunk Quality Evaluation "
            f"(max_tokens={report['max_tokens']}, overlap={report['overlap']})"
        ),
        "",
        "| Metric | " + " | ".join(f"`{s['strategy']}`" for s in report["strategies"]) + " |",
        "| --- | " + " | ".join("---:" for _ in report["strategies"]) + " |",
    ]
    rows: list[tuple[str, Any]] = [
        ("Documents evaluated", lambda s: f"{s['documents']:,}"),
        ("Skipped / empty parse docs", lambda s: f"{s['skipped_documents']:,}"),
        ("Searchable chunks", lambda s: f"{s['total_chunks']:,}"),
        ("Parent chunks", lambda s: f"{s['parent_chunks']:,}"),
        (
            "Linked children / Unlinked",
            lambda s: f"{s['linked_children']:,} / {s['orphan_children']:,}",
        ),
        ("Invalid parent links", lambda s: f"{s['invalid_parent_links']:,}"),
        ("Average tokens", lambda s: f"{s['avg_tokens']:.1f}"),
        (
            "Median tokens (p10 / p90)",
            lambda s: f"{s['median_tokens']:,} ({s['p10_tokens']:,} / {s['p90_tokens']:,})",
        ),
        ("Min / Max tokens", lambda s: f"{s['min_tokens']:,} / {s['max_tokens']:,}"),
        ("Empty chunks", lambda s: f"{s['empty_chunks']:,}"),
        ("Duplicate chunks (SHA-256)", lambda s: f"{s['duplicate_chunks']:,}"),
        (
            "Clean sentence boundaries",
            lambda s: (
                f"{s['sentence_boundary_rate'] * 100:.1f}% ({s['clean_sentence_boundaries']:,})"
            ),
        ),
        ("Mid-sentence starts", lambda s: f"{s['mid_sentence_starts']:,}"),
        (
            "Page coverage",
            lambda s: (
                f"{s['page_coverage'] * 100:.1f}% ({s['covered_pages']:,}/{s['input_pages']:,})"
            ),
        ),
        ("Multi-page chunks", lambda s: f"{s['multi_page_chunks']:,}"),
    ]
    for label, fmt in rows:
        lines.append(f"| {label} | " + " | ".join(fmt(s) for s in report["strategies"]) + " |")
    lines.extend(["", f"Recommended strategy (offline heuristic): `{report['recommended']}`."])
    return "\n".join(lines)
