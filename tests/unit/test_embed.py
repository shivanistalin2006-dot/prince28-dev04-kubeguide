"""Unit tests for embedders, Matryoshka normalization, retries, templates, and pacing."""

from __future__ import annotations

import json
import math

import httpx
import pytest

from kubeguide.config import Settings
from kubeguide.ingest.embed import (
    ApiEmbedder,
    EmbeddingError,
    FakeEmbedder,
    TokenPace,
    build_embedder,
    cosine,
    fit,
)


def test_fit_truncates_normalizes_and_rejects_short_vectors():
    vec = fit([3.0, 4.0, 99.0], dims=2)
    assert len(vec) == 2
    assert vec == pytest.approx([0.6, 0.8])
    assert cosine(vec, vec) == pytest.approx(1.0)

    with pytest.raises(EmbeddingError, match="returned 2 numbers, EMBED_DIMS wants 4"):
        fit([1.0, 2.0], dims=4)


def test_cosine_of_unit_vectors_and_fake_embedder_overlap():
    assert cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)

    embedder = FakeEmbedder(dims=64)
    # Identical tokens yield cosine 1.0; shared vocabulary beats disjoint text.
    v_pod = embedder.one("pod crashloopbackoff exit code 137")
    v_pod_reordered = embedder.one("exit 137 pod code crashloopbackoff")
    v_rbac = embedder.one("rolebinding clusterrole permissions watch configmap")
    assert cosine(v_pod, v_pod_reordered) == pytest.approx(1.0)
    assert cosine(v_pod, v_rbac) < cosine(v_pod, v_pod_reordered)
    assert math.isclose(math.sqrt(cosine(v_pod, v_pod)), 1.0, rel_tol=1e-6)


@pytest.mark.asyncio
async def test_fake_embedder_records_calls_and_empty_text():
    embedder = FakeEmbedder(dims=16)
    vecs = await embedder.embed(["kubectl describe pod", "   "])
    assert embedder.calls == 1
    assert len(vecs) == 2
    assert all(len(v) == 16 for v in vecs)
    assert cosine(vecs[1], vecs[1]) == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_api_embedder_batches_sorts_and_normalizes():
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/embeddings"
        payload = json.loads(request.content)
        seen_payloads.append(payload)
        # Return reverse order indices to verify explicit index sorting.
        items = [
            {"index": i, "embedding": [float(i + 1), 2.0, 3.0, 4.0]}
            for i in range(len(payload["input"]) - 1, -1, -1)
        ]
        return httpx.Response(200, json={"data": items})

    client = httpx.AsyncClient(
        base_url="https://api.example.com", transport=httpx.MockTransport(handler)
    )
    embedder = ApiEmbedder(
        "https://api.example.com",
        "key-123",
        "gemini-embedding-001",
        dims=2,
        batch=2,
        client=client,
    )
    try:
        vecs = await embedder.embed(["a", "b", "c"])
    finally:
        await client.aclose()

    assert len(vecs) == 3
    assert embedder.requests == 2
    assert [len(p["input"]) for p in seen_payloads] == [2, 1]
    assert seen_payloads[0]["dimensions"] == 2
    assert all(len(v) == 2 and pytest.approx(1.0) == cosine(v, v) for v in vecs)


@pytest.mark.asyncio
async def test_api_embedder_applies_gemini2_templates_and_truncates():
    seen_inputs: list[tuple[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen_inputs.append((payload["model"], payload["input"]))
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [1.0, 0.0, 0.0]}]},
        )

    client = httpx.AsyncClient(
        base_url="https://api.example.com", transport=httpx.MockTransport(handler)
    )
    embedder = ApiEmbedder(
        "https://api.example.com",
        "key-123",
        "gemini-embedding-2",
        dims=3,
        client=client,
    )
    try:
        long_text = "x" * 9000
        await embedder.embed([long_text], query=False)
        await embedder.embed(["why oomkilled?"], query=True)
    finally:
        await client.aclose()

    assert seen_inputs[0][1][0].startswith("title: none | text: ")
    assert len(seen_inputs[0][1][0]) == len("title: none | text: ") + 8000
    assert seen_inputs[1][1][0] == "task: search result | query: why oomkilled?"


@pytest.mark.asyncio
async def test_api_embedder_retries_429_with_retry_after_and_transport_error():
    sleeps: list[float] = []
    calls = 0

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectTimeout("timeout")
        if calls == 2:
            return httpx.Response(429, headers={"Retry-After": "7"}, text="rate limit")
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [3.0, 4.0]}]})

    client = httpx.AsyncClient(
        base_url="https://api.example.com", transport=httpx.MockTransport(handler)
    )
    embedder = ApiEmbedder(
        "https://api.example.com",
        "k",
        "gemini-embedding-001",
        dims=2,
        client=client,
        sleep=fake_sleep,
    )
    try:
        vecs = await embedder.embed(["hello"])
    finally:
        await client.aclose()

    assert vecs[0] == pytest.approx([0.6, 0.8])
    assert sleeps == [2.0, 7.0]


@pytest.mark.asyncio
async def test_api_embedder_stops_immediately_on_401_and_404():
    for code in (401, 404):
        client = httpx.AsyncClient(
            base_url="https://api.example.com",
            transport=httpx.MockTransport(lambda _r, s=code: httpx.Response(s, text="bad")),
        )
        embedder = ApiEmbedder(
            "https://api.example.com", "bad-key", "bad-model", dims=2, client=client
        )
        try:
            with pytest.raises(EmbeddingError) as exc_info:
                await embedder.embed(["hello"])
            assert exc_info.value.status == code
            assert embedder.requests == 1
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_api_embedder_falls_back_to_batch_1_on_400_or_short_response():
    mode = "400"

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if mode == "400" and len(payload["input"]) > 1:
            return httpx.Response(400, text="batch must be size 1")
        if mode == "short" and len(payload["input"]) > 1:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": i, "embedding": [1.0, 0.0]} for i in range(len(payload["input"]))
                ]
            },
        )

    for m in ("400", "short"):
        mode = m
        client = httpx.AsyncClient(
            base_url="https://api.example.com", transport=httpx.MockTransport(handler)
        )
        embedder = ApiEmbedder(
            "https://api.example.com", "k", "gemini-embedding-001", dims=2, batch=4, client=client
        )
        try:
            vecs = await embedder.embed(["a", "b"])
            assert len(vecs) == 2
            assert embedder.batch == 1
        finally:
            await client.aclose()


def test_build_embedder_respects_keys_and_overrides():
    no_key = Settings(app_env="ci", gemini_api_key="", embed_api_key="", _env_file=None)
    assert build_embedder(no_key) is None

    with_gem = Settings(app_env="ci", gemini_api_key="gem-key", _env_file=None)
    emb = build_embedder(with_gem, model="gemini-embedding-2", dims=256)
    assert isinstance(emb, ApiEmbedder)
    assert emb.model == "gemini-embedding-2"
    assert emb.dims == 256


@pytest.mark.asyncio
async def test_token_pace_enforces_token_budget():
    now = 10.0
    waits: list[float] = []

    def clock() -> float:
        return now

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        waits.append(delay)
        now += delay

    pace = TokenPace(per_minute=600, clock=clock, sleep=fake_sleep)  # 10 tokens/sec
    await pace.wait(100)  # reserves 10s
    await pace.wait(50)  # must sleep 10s before booking +5s
    assert waits == [10.0]


@pytest.mark.asyncio
async def test_api_embedder_rejects_malformed_json_payload():
    client = httpx.AsyncClient(
        base_url="https://api.example.com",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"unexpected": []})),
    )
    embedder = ApiEmbedder("https://api.example.com", "k", "m", dims=2, client=client)
    try:
        with pytest.raises(EmbeddingError, match="malformed embeddings response"):
            await embedder.embed(["hi"])
    finally:
        await client.aclose()
