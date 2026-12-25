"""Query retriever: embeds a natural-language question and runs pgvector search."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from kubeguide.ingest.embed import Embedder
from kubeguide.retrieval.vector import Hit, fetch_parent_texts, vector_search


class RetrieverUnavailableError(RuntimeError):
    """Raised when vector search is requested without a configured embedding model."""


class Retriever(Protocol):
    """Contract implemented by real pgvector retrieval and unit-test fake retrievers."""

    async def search(
        self,
        query: str,
        *,
        k: int = 5,
        filters: dict[str, str] | None = None,
    ) -> list[Hit]: ...


class VectorRetriever:
    """Embed queries with `Embedder(query=True)` and retrieve top-`k` chunks from Postgres."""

    def __init__(
        self,
        *,
        session: AsyncSession,
        embedder: Embedder | None,
        strategy: str,
        ef_search: int | None = None,
    ) -> None:
        self._session = session
        self._embedder = embedder
        self._strategy = strategy
        self._ef_search = ef_search

    async def search(
        self,
        query: str,
        *,
        k: int = 5,
        filters: dict[str, str] | None = None,
    ) -> list[Hit]:
        if self._embedder is None:
            raise RetrieverUnavailableError("No embedding model is configured.")
        vectors = await self._embedder.embed([query], query=True)
        return await vector_search(
            self._session,
            vectors[0],
            strategy=self._strategy,
            k=k,
            filters=filters,
            ef_search=self._ef_search,
        )

    async def parent_texts(self, parent_ids: Sequence[int]) -> dict[int, str]:
        """Batch-fetch stored parent texts referenced by retrieved child hits."""
        return await fetch_parent_texts(self._session, parent_ids)
