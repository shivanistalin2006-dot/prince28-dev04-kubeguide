"""Unit tests for GET /v1/search and pgvector retrieval contracts."""

from __future__ import annotations

from fastapi.testclient import TestClient

from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.retrieval.vector import Hit


def test_search_returns_ranked_results_with_expected_fields(client: TestClient) -> None:
    """GET /v1/search returns cited chunks with document, page, headings, score, and snippet."""
    response = client.get("/v1/search", params={"q": "CrashLoopBackOff"})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "CrashLoopBackOff"
    assert body["k"] == 5
    assert body["total"] == 2
    first = body["results"][0]
    assert first["document"] == "Pod Lifecycle"
    assert first["page"] == 2
    assert first["headings"] == ["Container states"]
    assert first["score"] == 0.91
    assert "CrashLoopBackOff" in first["snippet"]


def test_search_respects_k_limit_and_validates_bounds(client: TestClient) -> None:
    """GET /v1/search limits results to k and rejects invalid k bounds."""
    limited = client.get("/v1/search", params={"q": "CrashLoopBackOff", "k": 1})
    assert limited.status_code == 200
    assert len(limited.json()["results"]) == 1

    too_small = client.get("/v1/search", params={"q": "CrashLoopBackOff", "k": 0})
    assert too_small.status_code == 422

    too_large = client.get("/v1/search", params={"q": "CrashLoopBackOff", "k": 21})
    assert too_large.status_code == 422


def test_search_applies_metadata_filters_and_empty_match(client: TestClient) -> None:
    """GET /v1/search filters by metadata fields and returns an empty list on zero matches."""
    filtered = client.get("/v1/search", params={"q": "migration", "doc_kind": "reference"})
    assert filtered.status_code == 200
    body = filtered.json()
    assert body["filters"] == {"doc_kind": "reference"}
    assert [r["document"] for r in body["results"]] == ["Deprecated API Migration Guide"]

    no_match = client.get("/v1/search", params={"q": "migration", "doc_kind": "nonexistent"})
    assert no_match.status_code == 200
    assert no_match.json()["results"] == []


def test_search_rejects_bad_filter_name_and_blank_query(client: TestClient) -> None:
    """Invalid filter keys and blank queries return 400; missing q returns 422."""
    bad_filter = client.get("/v1/search", params={"q": "pods", "Bad-Name": "1"})
    assert bad_filter.status_code == 400

    blank_query = client.get("/v1/search", params={"q": "   "})
    assert blank_query.status_code == 400

    missing_query = client.get("/v1/search")
    assert missing_query.status_code == 422


def test_search_returns_503_without_api_key_while_health_stays_200() -> None:
    """Real retriever without GEMINI_API_KEY/EMBED_API_KEY answers 503 while /health is 200."""
    no_key_settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        gemini_api_key="",
        embed_api_key="",
        _env_file=None,
    )
    app = create_app(no_key_settings)
    with TestClient(app) as unconfigured_client:
        health = unconfigured_client.get("/health")
        assert health.status_code == 200

        search = unconfigured_client.get("/v1/search", params={"q": "CrashLoopBackOff"})
        assert search.status_code == 503
        assert "No embedding model is configured." in search.json()["detail"]


def test_hit_row_and_snippet_truncation() -> None:
    """Hit.row() preserves path/external_id and Hit.public() truncates long snippets."""
    long_text = "word " * 100
    hit = Hit(
        chunk_id=9,
        document_id=3,
        document="Long Doc",
        url="https://kubernetes.io/docs/long",
        page_no=4,
        page_end=5,
        headings=["H1"],
        kind="text",
        text=long_text,
        score=0.77777,
        metadata={"external_id": "docs/long.md"},
        ranks={"vector": 1},
    )
    row = hit.row()
    assert row["path"] == "docs/long.md"
    public = hit.public(snippet=20)
    assert public["score"] == 0.7778
    assert public["snippet"].endswith("...")
    assert public["ranks"] == {"vector": 1}
