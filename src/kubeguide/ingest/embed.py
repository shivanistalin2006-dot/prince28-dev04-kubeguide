"""Turn chunk texts into vectors: in batches, at a polite pace, and never twice.

- ApiEmbedder: any OpenAI-compatible /embeddings endpoint (Gemini by default)
- LocalEmbedder: a small model on your own CPU (optional package: fastembed)
- FakeEmbedder: for tests and CI (no network, no bill)

The `embedding_cache` table holds one row per `(sha256, model, dims)`. Re-running
hits the cache and sends zero duplicate texts; vectors from different models
or dimensions stay cleanly separated.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from typing import Protocol

import httpx
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from kubeguide.config import Settings
from kubeguide.db.models import Chunk, EmbeddingCache

logger = logging.getLogger("kubeguide.embed")

RETRYABLE = {408, 425, 429, 500, 502, 503, 504}
MAX_INPUT_CHARS = 8000  # about 2,000 tokens: safe below embedding model limit
TEMPLATES = {
    "gemini-embedding-2": (
        "title: none | text: {text}",
        "task: search result | query: {text}",
    ),
}


class EmbeddingError(Exception):
    """Raised when an embedding provider returns an error or malformed response."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Embedder(Protocol):
    """Common interface shared by API, local CPU, and fake embedders."""

    model: str
    dims: int

    async def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]: ...


def fit(vector: list[float], dims: int) -> list[float]:
    """Keep the first `dims` coordinates (Matryoshka) and L2-normalize to unit length."""
    if len(vector) < dims:
        raise EmbeddingError(f"the model returned {len(vector)} numbers, EMBED_DIMS wants {dims}")
    cut = [float(x) for x in vector[:dims]]
    norm = math.sqrt(math.sumprod(cut, cut)) or 1.0
    return [x / norm for x in cut]


def cosine(a: list[float], b: list[float]) -> float:
    """Cosine similarity for unit-length vectors is the dot product."""
    return math.sumprod(a, b)


class ApiEmbedder:
    """OpenAI-compatible `/embeddings` client with retries, rate pacing, and Matryoshka fit."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        dims: int,
        *,
        batch: int = 16,
        timeout: float = 30.0,
        max_attempts: int = 4,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.model = model
        self.dims = dims
        self.batch = max(1, batch)
        self.requests = 0
        self._max_attempts = max(1, max_attempts)
        self._sleep = sleep
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )

    def _prepare(self, text: str, query: bool) -> str:
        document, question = TEMPLATES.get(self.model, ("{text}", "{text}"))
        return (question if query else document).format(text=text[:MAX_INPUT_CHARS])

    async def _post(self, inputs: list[str]) -> list[list[float]]:
        body = {"model": self.model, "input": inputs, "dimensions": self.dims}
        for attempt in range(1, self._max_attempts + 1):
            self.requests += 1
            try:
                response = await self._client.post("/embeddings", json=body)
            except httpx.TransportError as exc:
                problem, status, wait = f"network: {type(exc).__name__}", None, 0.0
            else:
                if response.status_code == 200:
                    try:
                        payload = response.json()
                        data = sorted(payload["data"], key=lambda item: item.get("index", 0))
                        return [item["embedding"] for item in data]
                    except (ValueError, KeyError, TypeError) as exc:
                        raise EmbeddingError(
                            f"malformed embeddings response: {type(exc).__name__}"
                        ) from exc
                status = response.status_code
                problem = f"HTTP {status}: {response.text[:200]}"
                raw_wait = response.headers.get("retry-after") or 0
                try:
                    wait = float(raw_wait)
                except ValueError:
                    wait = 0.0

            if attempt == self._max_attempts or (status is not None and status not in RETRYABLE):
                raise EmbeddingError(problem, status)
            await self._sleep(min(30.0, wait or 2.0**attempt))
        raise EmbeddingError("unreachable")  # pragma: no cover

    async def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        """Embed `texts` in batches, falling back to single items on HTTP 400 batch errors."""
        prepared = [self._prepare(text, query) for text in texts]
        vectors: list[list[float]] = []
        while len(vectors) < len(prepared):
            group = prepared[len(vectors) : len(vectors) + self.batch]
            try:
                found = await self._post(group)
            except EmbeddingError as error:
                if error.status == 400 and self.batch > 1:
                    self.batch = 1
                    continue
                raise
            if len(found) != len(group):
                if self.batch > 1:
                    self.batch = 1
                    continue
                raise EmbeddingError(f"asked for {len(group)} vectors, got {len(found)}")
            vectors.extend(fit(vector, self.dims) for vector in found)
        return vectors

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class LocalEmbedder:
    """CPU embedder backed by optional `fastembed` (`uv add --group local fastembed`)."""

    def __init__(self, name: str, dims: int | None = None) -> None:
        from fastembed import TextEmbedding  # imported lazily; optional local dependency

        self._engine = TextEmbedding(model_name=name)
        self.model = f"local:{name}"
        self.dims = dims or len(next(iter(self._engine.embed(["size"]))))

    async def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        if not texts:
            return []
        run = self._engine.query_embed if query else self._engine.embed
        found = await asyncio.to_thread(lambda: [vec.tolist() for vec in run(texts)])
        return [fit(vec, self.dims) for vec in found]


class FakeEmbedder:
    """Deterministic bag-of-words hashed embedder for tests and offline evaluation."""

    def __init__(self, model: str = "fake-embed", dims: int = 64) -> None:
        self.model = model
        self.dims = dims
        self.calls = 0
        self.texts: list[str] = []

    def one(self, text: str) -> list[float]:
        vector = [0.0] * self.dims
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            slot = int.from_bytes(hashlib.blake2b(word.encode(), digest_size=8).digest(), "big")
            vector[slot % self.dims] += 1.0
        return fit(vector, self.dims) if any(vector) else [1.0] + [0.0] * (self.dims - 1)

    async def embed(self, texts: list[str], *, query: bool = False) -> list[list[float]]:
        del query  # FakeEmbedder uses shared vocabulary hashing for queries and docs
        self.calls += 1
        self.texts.extend(texts)
        return [self.one(text) for text in texts]


def build_embedder(
    settings: Settings, model: str | None = None, dims: int | None = None
) -> Embedder | None:
    """Instantiate configured embedder or return None when no API key is configured."""
    name = model or settings.embed_model
    if name.startswith("local:"):
        return LocalEmbedder(name.removeprefix("local:"), dims)
    key = settings.embed_api_key or settings.gemini_api_key
    if not key:
        return None
    size = dims or settings.embed_dims
    return ApiEmbedder(
        settings.embed_base_url,
        key,
        name,
        size,
        batch=settings.embed_batch,
    )


class TokenPace:
    """Token-bucket style pacer keeping requests under `per_minute` tokens."""

    def __init__(
        self,
        per_minute: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._per_second = per_minute / 60 if per_minute > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._next = 0.0

    async def wait(self, tokens: int) -> None:
        if self._per_second <= 0:
            return
        now = self._clock()
        delay = max(0.0, self._next - now)
        self._next = max(now, self._next) + tokens / self._per_second
        if delay:
            await self._sleep(delay)


async def missing(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    document_id: int | None = None,
) -> list[tuple[str, str]]:
    """Return `(sha256, text)` of unique non-parent chunks missing from cache for this model."""
    cached = select(EmbeddingCache.sha256).where(
        EmbeddingCache.model == embedder.model,
        EmbeddingCache.dims == embedder.dims,
    )
    stmt = (
        select(Chunk.sha256, func.min(Chunk.text))
        .where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
            Chunk.sha256.not_in(cached),
        )
        .group_by(Chunk.sha256)
        .order_by(func.min(Chunk.id))
    )
    if document_id is not None:
        stmt = stmt.where(Chunk.document_id == document_id)
    return [(sha, text) for sha, text in await session.execute(stmt)]


async def embed_chunks(
    session: AsyncSession,
    embedder: Embedder,
    strategy: str,
    *,
    batch: int = 16,
    pace: TokenPace | None = None,
    limit: int = 0,
    document_id: int | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, int]:
    """Embed uncached chunks in batches, saving each committed batch into `embedding_cache`."""
    todo = await missing(session, embedder, strategy, document_id=document_id)
    if limit > 0:
        todo = todo[:limit]
    counts = {"embedded": 0, "tokens": 0, "batches": 0}
    step = max(1, batch)
    for start in range(0, len(todo), step):
        group = todo[start : start + step]
        size = sum(max(1, len(text) // 4) for _, text in group)
        if pace is not None:
            await pace.wait(size)
        vectors = await embedder.embed([text for _, text in group])
        rows = [
            {
                "sha256": sha,
                "model": embedder.model,
                "dims": embedder.dims,
                "vector": vector,
            }
            for (sha, _), vector in zip(group, vectors, strict=True)
        ]
        await session.execute(insert(EmbeddingCache).values(rows).on_conflict_do_nothing())
        await session.commit()
        counts["embedded"] += len(group)
        counts["tokens"] += size
        counts["batches"] += 1
        if progress is not None:
            progress(counts["embedded"], len(todo))
    if counts["embedded"] > 0:
        logger.info(
            "embed_chunks model=%s dims=%d strategy=%s embedded=%d tokens=%d batches=%d",
            embedder.model,
            embedder.dims,
            strategy,
            counts["embedded"],
            counts["tokens"],
            counts["batches"],
        )
    return counts


async def cache_counts(session: AsyncSession, embedder: Embedder, strategy: str) -> dict[str, int]:
    """Return unique chunk texts count, cached count, and missing count for `(model, dims)`."""
    texts = await session.scalar(
        select(func.count(func.distinct(Chunk.sha256))).where(
            Chunk.strategy == strategy,
            Chunk.kind != "parent",
        )
    )
    todo = len(await missing(session, embedder, strategy))
    total = int(texts or 0)
    return {"texts": total, "cached": max(0, total - todo), "missing": todo}
