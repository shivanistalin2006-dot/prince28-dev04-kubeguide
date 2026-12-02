"""Unit tests for S3 LocalEmbedder (BAAI/bge-small-en-v1.5) without downloading models."""

from __future__ import annotations

import math
import sys
from types import SimpleNamespace

import pytest

from kubeguide.config import Settings
from kubeguide.ingest.embed import LocalEmbedder, build_embedder


class _FakeArray:
    def __init__(self, values: list[float]) -> None:
        self._values = values

    def __len__(self) -> int:
        return len(self._values)

    def tolist(self) -> list[float]:
        return list(self._values)


class _FakeTextEmbedding:
    def __init__(self, model_name: str) -> None:
        self.model_name = model_name

    def embed(self, texts: list[str]):
        return [_FakeArray([3.0, 4.0] + [0.0] * 382) for _ in texts]

    def query_embed(self, texts: list[str]):
        return [_FakeArray([0.0, 5.0] + [0.0] * 382) for _ in texts]


@pytest.mark.asyncio
async def test_local_embedder_bge_small_normalized_and_isolated(monkeypatch) -> None:
    """LocalEmbedder normalizes vectors, separates query/doc, and isolates cache model key."""
    monkeypatch.setitem(
        sys.modules,
        "fastembed",
        SimpleNamespace(TextEmbedding=_FakeTextEmbedding),
    )

    embedder = build_embedder(Settings(), model="local:BAAI/bge-small-en-v1.5")
    assert isinstance(embedder, LocalEmbedder)
    assert embedder.model == "local:BAAI/bge-small-en-v1.5"
    assert embedder.dims == 384

    doc_vecs = await embedder.embed(["pod oomkilled"], query=False)
    assert len(doc_vecs[0]) == 384
    assert math.isclose(math.sqrt(sum(x * x for x in doc_vecs[0])), 1.0, rel_tol=1e-6)
    assert doc_vecs[0][:2] == pytest.approx([0.6, 0.8])

    q_vecs = await embedder.embed(["pod oomkilled"], query=True)
    assert q_vecs[0][:2] == pytest.approx([0.0, 1.0])
