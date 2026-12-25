"""Vector search inside Postgres (pgvector): the chunks nearest to a question.

`<=>` is cosine distance: 0 = same direction, 1 = unrelated, 2 = opposite.
We report similarity = 1 - distance, so a higher score is a better match.
Filters follow the same rules as `/v1/documents` (`_value_candidates` from Day 9).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from kubeguide.db.models import Chunk, Document
from kubeguide.db.repository import _value_candidates

_VERSION: dict[str, tuple[int, ...]] = {}


@dataclass
class Hit:
    """One retrieved chunk paired with document citation fields and similarity score."""

    chunk_id: int
    document_id: int
    document: str
    url: str | None
    page_no: int
    page_end: int
    headings: list[str]
    kind: str
    text: str
    score: float
    metadata: dict[str, Any] = field(default_factory=dict)
    parent_id: int | None = None
    ranks: dict[str, int] = field(default_factory=dict)

    @property
    def path(self) -> str:
        return str(self.metadata.get("path") or self.metadata.get("external_id", ""))

    def row(self) -> dict[str, Any]:
        """Dict shape compatible with `retrieval.evalset`."""
        return {**asdict(self), "path": self.path}

    def public(self, snippet: int = 300) -> dict[str, Any]:
        """Public API payload showing citation, score, and snippet."""
        body = " ".join(self.text.split())
        return {
            "chunk_id": self.chunk_id,
            "document": self.document,
            "url": self.url,
            "page": self.page_no,
            "headings": self.headings,
            "kind": self.kind,
            "score": round(self.score, 4),
            "snippet": body[:snippet] + ("..." if len(body) > snippet else ""),
            **({"ranks": self.ranks} if self.ranks else {}),
        }


def to_hit(chunk: Chunk, title: str, url: str | None, score: float) -> Hit:
    """Construct a `Hit` from an ORM `Chunk` row and its parent document fields."""
    return Hit(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        document=title,
        url=url,
        page_no=chunk.page_no,
        page_end=chunk.page_end,
        headings=list(chunk.headings or []),
        kind=chunk.kind,
        text=chunk.text,
        score=float(score),
        metadata=dict(chunk.metadata_ or {}),
        parent_id=chunk.parent_id,
    )


def with_filters(stmt: Any, filters: dict[str, str] | None) -> Any:
    """Apply `metadata @> '{key: val}'` clauses matching `/v1/documents` semantics."""
    for key, value in (filters or {}).items():
        options = (Chunk.metadata_.contains({key: v}) for v in _value_candidates(value))
        stmt = stmt.where(or_(*options))
    return stmt


async def pgvector_version(session: AsyncSession) -> tuple[int, ...]:
    """Return cached pgvector extension version tuple (e.g. `(0, 8, 0)`)."""
    if "v" not in _VERSION:
        found = await session.scalar(
            text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        )
        parts = [int(p) for p in str(found or "0").split(".") if p.isdigit()]
        _VERSION["v"] = tuple(parts) if parts else (0,)
    return _VERSION["v"]


async def fetch_parent_texts(session: AsyncSession, parent_ids: Sequence[int]) -> dict[int, str]:
    """Batch-fetch non-empty parent chunk texts in one SQL query for child `parent_id`s."""
    unique_ids = list(dict.fromkeys(int(pid) for pid in parent_ids if pid is not None))
    if not unique_ids:
        return {}
    stmt = select(Chunk.id, Chunk.text).where(Chunk.id.in_(unique_ids), Chunk.kind == "parent")
    rows = await session.execute(stmt)
    return {int(row_id): str(body) for row_id, body in rows if body and body.strip()}


async def index_embeddings(
    session: AsyncSession,
    model: str,
    dims: int,
    strategy: str,
    document_id: int | None = None,
) -> int:
    """Copy vectors from `embedding_cache` into `chunks.embedding` for `(model, dims)`."""
    sql = text(
        """
        UPDATE chunks AS c SET embedding = CAST(e.vector AS vector)
        FROM embedding_cache AS e
        WHERE e.sha256 = c.sha256 AND e.model = :model AND e.dims = :dims
          AND c.strategy = :strategy AND c.kind <> 'parent' AND c.embedding IS NULL
          AND (CAST(:document_id AS integer) IS NULL OR c.document_id = :document_id)
        """
    )
    values = {"model": model, "dims": dims, "strategy": strategy, "document_id": document_id}
    result = await session.execute(sql, values)
    await session.commit()
    return int(result.rowcount or 0)


async def clear_embeddings(session: AsyncSession) -> int:
    """Clear `chunks.embedding` before switching embedding model or dimension size."""
    result = await session.execute(text("UPDATE chunks SET embedding = NULL"))
    await session.commit()
    return int(result.rowcount or 0)


async def vector_search(
    session: AsyncSession,
    query: list[float],
    *,
    strategy: str,
    k: int = 5,
    filters: dict[str, str] | None = None,
    ef_search: int | None = None,
) -> list[Hit]:
    """Return the `k` nearest indexed chunks ordered by cosine similarity (`1 - distance`)."""
    if ef_search:
        await session.execute(text(f"SET LOCAL hnsw.ef_search = {int(ef_search)}"))
    if filters and await pgvector_version(session) >= (0, 8):
        # Filters run after graph walk; iterative_scan preserves recall on selective filters.
        await session.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    distance = Chunk.embedding.cosine_distance(query)
    stmt = (
        select(Chunk, Document.title, Document.source_url, distance.label("distance"))
        .join(Document, Document.id == Chunk.document_id)
        .where(Chunk.embedding.is_not(None), Chunk.strategy == strategy)
        .order_by(distance)
        .limit(k)
    )
    rows = await session.execute(with_filters(stmt, filters))
    return [to_hit(chunk, title, url, 1.0 - float(dist)) for chunk, title, url, dist in rows]
