"""All SQL, metadata validation, observability, and stats for the chunks table."""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from kubeguide.db.models import Chunk, Document, Page
from kubeguide.ingest.chunk import STRATEGIES, Pages, Piece

logger = logging.getLogger("kubeguide.chunks")

# Bookkeeping keys of documents.metadata that search filters have no use for
SKIP_KEYS = {"extract", "parser", "pages", "tables", "chars", "summary"}
BUCKETS = (0, 50, 100, 200, 300, 400, 600, 1000)


class ChunkMetadataError(ValueError):
    """Raised when required source metadata or chunk provenance fails validation."""


@dataclass
class ChunkRunMetrics:
    """Structured batch chunking metrics without sensitive configuration details."""

    strategy: str
    processed: int = 0
    skipped_existing: int = 0
    skipped_empty: int = 0
    failed: int = 0
    chunks_created: int = 0
    parents_created: int = 0
    duplicate_chunks: int = 0
    duration_ms: float = 0.0
    error_categories: dict[str, int] = field(default_factory=dict)

    def record_error(self, category: str) -> None:
        self.failed += 1
        self.error_categories[category] = self.error_categories.get(category, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "processed": self.processed,
            "skipped_existing": self.skipped_existing,
            "skipped_empty": self.skipped_empty,
            "failed": self.failed,
            "chunks_created": self.chunks_created,
            "parents_created": self.parents_created,
            "duplicate_chunks": self.duplicate_chunks,
            "duration_ms": round(self.duration_ms, 1),
            "error_categories": dict(self.error_categories),
        }


def classify_chunk_error(exc: Exception) -> str:
    """Classify a chunking or persistence exception into a safe diagnostic category."""
    if isinstance(exc, ChunkMetadataError):
        return "invalid_metadata"
    if isinstance(exc, ValueError):
        msg = str(exc).lower()
        if "strategy" in msg:
            return "invalid_strategy"
        if "empty" in msg or "page" in msg:
            return "empty_pages"
        return "validation_error"
    if isinstance(exc, IntegrityError):
        return "integrity_error"
    if isinstance(exc, SQLAlchemyError):
        return "persistence_error"
    return f"unexpected_{type(exc).__name__.lower()}"


def chunk_metadata(document: Document) -> dict[str, Any]:
    """Copy filter metadata and source identity onto chunks without inventing versions."""
    raw = document.metadata_ or {}
    kept: dict[str, Any] = {
        key: value
        for key, value in raw.items()
        if key not in SKIP_KEYS and value not in (None, "", [])
    }
    meta: dict[str, Any] = {**kept, "doc_type": document.doc_type}
    external_id = getattr(document, "external_id", None)
    source_url = getattr(document, "source_url", None)
    if external_id not in (None, "") and "external_id" not in meta:
        meta["external_id"] = external_id
    if source_url not in (None, "") and "source_url" not in meta:
        meta["source_url"] = source_url
    return meta


def validate_chunk_metadata(document: Document, meta: dict[str, Any]) -> None:
    """Verify chunk metadata preserves available source identity and Kubernetes versions."""
    if not meta.get("doc_type"):
        raise ChunkMetadataError("chunk metadata missing doc_type")

    raw = document.metadata_ or {}
    doc_versions = raw.get("k8s_versions")
    if doc_versions:
        if meta.get("k8s_versions") != doc_versions:
            raise ChunkMetadataError("chunk metadata altered or dropped available k8s_versions")
    elif "k8s_versions" in meta and meta["k8s_versions"]:
        raise ChunkMetadataError("chunk metadata invented k8s_versions absent from source document")

    external_id = getattr(document, "external_id", None)
    if external_id not in (None, "") and meta.get("external_id") != external_id:
        raise ChunkMetadataError("chunk metadata dropped document external_id")

    source_url = getattr(document, "source_url", None)
    if source_url not in (None, "") and meta.get("source_url") != source_url:
        raise ChunkMetadataError("chunk metadata dropped document source_url")


def validate_chunk_pieces(pieces: list[Piece], strategy: str) -> None:
    """Validate strategy name, page provenance, headings type, and parent-child integrity."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}: use one of {sorted(STRATEGIES)}")

    ordinals: set[int] = set()
    parents: set[int] = set()
    for piece in pieces:
        if piece.ordinal in ordinals:
            raise ChunkMetadataError(f"duplicate chunk ordinal {piece.ordinal}")
        ordinals.add(piece.ordinal)
        if not piece.text.strip():
            raise ChunkMetadataError(f"empty text in chunk ordinal {piece.ordinal}")
        if piece.page_no < 1 or piece.page_end < piece.page_no:
            raise ChunkMetadataError(
                f"invalid page range ({piece.page_no}, {piece.page_end}) on ordinal {piece.ordinal}"
            )
        if not isinstance(piece.headings, list):
            raise ChunkMetadataError(f"headings must be a list on ordinal {piece.ordinal}")
        if piece.kind == "parent":
            parents.add(piece.ordinal)

    for piece in pieces:
        if piece.parent is not None:
            if piece.kind == "parent":
                raise ChunkMetadataError(
                    f"parent chunk ordinal {piece.ordinal} cannot have a parent"
                )
            if piece.parent == piece.ordinal or piece.parent not in parents:
                raise ChunkMetadataError(
                    f"chunk ordinal {piece.ordinal} points to missing/non-parent "
                    f"ordinal {piece.parent}"
                )


def percentile(values: list[int], q: float) -> int:
    """Return the nearest-rank percentile from a sorted list of integer sizes."""
    return values[min(len(values) - 1, int(q * len(values)))] if values else 0


class ChunkRepository:
    """Manage Chunk storage, metadata validation, observability, stats, and spot samples."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def pages(self, document_id: int) -> Pages:
        rows = (
            await self.session.execute(
                select(Page.page_no, Page.text, Page.headings)
                .where(Page.document_id == document_id)
                .order_by(Page.page_no)
            )
        ).all()
        return [(page_no, text, list(headings or [])) for page_no, text, headings in rows]

    async def exists(self, document_id: int, strategy: str) -> bool:
        stmt = select(Chunk.id).where(Chunk.document_id == document_id, Chunk.strategy == strategy)
        return (await self.session.scalar(stmt.limit(1))) is not None

    async def todo(self, strategy: str, *, rebuild: bool = False) -> list[Document]:
        """Parsed documents that have no chunks of this strategy yet (or all, if rebuild=True)."""
        stmt = select(Document).where(Document.doc_type != "record").order_by(Document.id)
        if not rebuild:
            done = select(Chunk.document_id).where(Chunk.strategy == strategy)
            stmt = stmt.where(Document.id.not_in(done))
        return list(await self.session.scalars(stmt))

    async def replace(self, document: Document, strategy: str, pieces: list[Piece]) -> int:
        """Swap this document's chunks of one strategy for validated new ones in one transaction."""
        started = time.perf_counter()
        validate_chunk_pieces(pieces, strategy)
        meta = chunk_metadata(document)
        validate_chunk_metadata(document, meta)

        try:
            await self.session.execute(
                delete(Chunk).where(Chunk.document_id == document.id, Chunk.strategy == strategy)
            )
            rows = {
                piece.ordinal: Chunk(
                    document_id=document.id,
                    strategy=strategy,
                    ordinal=piece.ordinal,
                    kind=piece.kind,
                    page_no=piece.page_no,
                    page_end=piece.page_end,
                    headings=piece.headings,
                    metadata_=meta,
                    tokens=piece.tokens,
                    sha256=piece.sha256,
                    text=piece.text,
                )
                for piece in pieces
            }
            self.session.add_all([rows[p.ordinal] for p in pieces if p.kind == "parent"])
            await self.session.flush()  # parent rows receive DB ids first
            for piece in pieces:
                if piece.parent is not None:
                    rows[piece.ordinal].parent_id = rows[piece.parent].id
            self.session.add_all([rows[p.ordinal] for p in pieces if p.kind != "parent"])
            await self.session.commit()
        except Exception as exc:
            logger.warning(
                "chunk_replace_failed strategy=%s document_id=%s category=%s",
                strategy,
                getattr(document, "id", None),
                classify_chunk_error(exc),
            )
            raise

        parents = sum(piece.kind == "parent" for piece in pieces)
        children = len(pieces) - parents
        hashes = [piece.sha256 for piece in pieces if piece.kind != "parent"]
        duplicates = len(hashes) - len(set(hashes))
        duration_ms = (time.perf_counter() - started) * 1000
        logger.info(
            "chunk_replace strategy=%s document_id=%s children=%d parents=%d "
            "duplicates=%d duration_ms=%.1f",
            strategy,
            getattr(document, "id", None),
            children,
            parents,
            duplicates,
            duration_ms,
        )
        return children

    async def refresh_metadata(self, document: Document) -> None:
        """Copy validated Document metadata onto all stored chunks of that document."""
        started = time.perf_counter()
        meta = chunk_metadata(document)
        validate_chunk_metadata(document, meta)
        chunks = list(
            await self.session.scalars(select(Chunk).where(Chunk.document_id == document.id))
        )
        for chunk in chunks:
            chunk.metadata_ = meta
        await self.session.commit()
        logger.info(
            "chunk_refresh_metadata document_id=%s chunks=%d duration_ms=%.1f",
            getattr(document, "id", None),
            len(chunks),
            (time.perf_counter() - started) * 1000,
        )

    async def stats(self, strategy: str, limit_tokens: int) -> dict[str, Any]:
        """Aggregate chunk size distribution and counts for one strategy (excluding parents)."""
        rows = (
            await self.session.execute(
                select(Chunk.kind, Chunk.tokens, Chunk.sha256).where(Chunk.strategy == strategy)
            )
        ).all()
        sizes = sorted(tok for kind, tok, _ in rows if kind != "parent")
        hashes = [sha for kind, _, sha in rows if kind != "parent"]
        kinds: dict[str, int] = {}
        for kind, _, _ in rows:
            kinds[kind] = kinds.get(kind, 0) + 1
        edges = [*BUCKETS, 10**9]
        histogram = [
            sum(low <= size < high for size in sizes)
            for low, high in zip(edges, edges[1:], strict=False)
        ]
        documents = await self.session.scalar(
            select(func.count(func.distinct(Chunk.document_id))).where(Chunk.strategy == strategy)
        )
        biggest = (
            await self.session.execute(
                select(Document.title, func.count())
                .join(Chunk, Chunk.document_id == Document.id)
                .where(Chunk.strategy == strategy, Chunk.kind != "parent")
                .group_by(Document.id)
                .order_by(func.count().desc())
                .limit(1)
            )
        ).first()
        return {
            "strategy": strategy,
            "documents": int(documents or 0),
            "biggest": f"{biggest[0][:40]} ({biggest[1] * 100 // len(sizes)}%)"
            if biggest and sizes
            else "none",
            "chunks": len(sizes),
            "parents": kinds.pop("parent", 0),
            "kinds": kinds,
            "tokens": sum(sizes),
            "min": sizes[0] if sizes else 0,
            "p10": percentile(sizes, 0.10),
            "median": percentile(sizes, 0.50),
            "p90": percentile(sizes, 0.90),
            "max": sizes[-1] if sizes else 0,
            "tiny": sum(size < 20 for size in sizes),
            "over": sum(size > limit_tokens for size in sizes),
            "duplicates": len(hashes) - len(set(hashes)),
            "histogram": histogram,
        }

    async def sample(self, strategy: str, count: int, seed: int) -> list[dict[str, Any]]:
        """Pick `count` deterministic non-parent chunks by `seed` for manual spot-checking."""
        ids = list(
            await self.session.scalars(
                select(Chunk.id)
                .where(Chunk.strategy == strategy, Chunk.kind != "parent")
                .order_by(Chunk.id)
            )
        )
        chosen = random.Random(seed).sample(ids, min(count, len(ids)))
        if not chosen:
            return []
        rows = await self.session.execute(
            select(Chunk, Document.title)
            .join(Document, Document.id == Chunk.document_id)
            .where(Chunk.id.in_(chosen))
            .order_by(Chunk.id)
        )
        return [
            {
                "id": chunk.id,
                "document": title,
                "page": chunk.page_no,
                "headings": chunk.headings,
                "kind": chunk.kind,
                "tokens": chunk.tokens,
                "text": chunk.text,
            }
            for chunk, title in rows
        ]
