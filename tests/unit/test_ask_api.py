"""Unit tests for the D14 grounded Q&A pipeline and `POST /v1/ask` endpoint."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kubeguide.api.deps import check_db, get_gateway, get_retriever
from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.llm.gateway import FakeLLM, LLMGateway, ProviderError, StreamChunk
from kubeguide.rag.answer import REASONS
from kubeguide.rag.grounding import REFUSAL
from tests.conftest import FakeRetriever
from tests.unit.helpers import make_hit


def _make_ask_client(
    *,
    responses: list[str],
    errors: list[Exception] | None = None,
    fallback_errors: list[Exception] | None = None,
    hits: list[Any] | None = None,
    settings_override: Settings | None = None,
) -> tuple[TestClient, FakeLLM, FakeRetriever]:
    """Build a TestClient overriding gateway, retriever, and DB health with offline fakes."""
    app_settings = settings_override or Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        gemini_api_key="fake-gemini",  # pragma: allowlist secret
        groq_api_key="fake-groq",  # pragma: allowlist secret
        _env_file=None,
    )
    primary = FakeLLM(
        name="gemini",
        model="gemini-3.8-flash",
        responses=responses,
        errors=errors,
        tokens_in=120,
        tokens_out=45,
        latency_ms=180,
    )
    fallback = FakeLLM(
        name="groq",
        model="openai/gpt-oss-20b",
        responses=["Fallback answer [1]."],
        errors=fallback_errors,
    )
    gateway = LLMGateway(primary=primary, fallback=fallback, usd_inr=95.0)
    retriever = FakeRetriever(
        hits
        if hits is not None
        else [
            make_hit(
                chunk_id=1,
                document="Pod Lifecycle",
                url="https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
                page_no=4,
                headings=["Container states", "CrashLoopBackOff"],
                text=(
                    "CrashLoopBackOff occurs when a container exits repeatedly "
                    "and kubelet applies exponential restart backoff."
                ),
                score=0.88,
                metadata={"doc_kind": "concept"},
            ),
            make_hit(
                chunk_id=2,
                document="Debug Pods",
                url="https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/",
                page_no=2,
                headings=["Inspecting Pods"],
                text="Inspect failing container logs with kubectl logs --previous.",
                score=0.79,
                metadata={"doc_kind": "task"},
            ),
        ]
    )
    app = create_app(app_settings)
    app.dependency_overrides[check_db] = lambda: True
    app.dependency_overrides[get_gateway] = lambda: gateway
    app.dependency_overrides[get_retriever] = lambda: retriever
    return TestClient(app), primary, retriever


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse SSE frames into `(event_name, json_payload)` pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_ask_answerable_question_returns_grounded_citations_and_contract() -> None:
    """Answerable query returns 200 with grounded `[1]` citation, metadata, and `llm` stats."""
    client, primary, retriever = _make_ask_client(
        responses=[
            "docs",
            (
                "CrashLoopBackOff happens when a container exits repeatedly "
                "and kubelet waits with exponential restart backoff [1]."
            ),
        ]
    )
    with client:
        resp = client.post(
            "/v1/ask",
            json={
                "question": "Why does CrashLoopBackOff happen?",
                "filters": {"doc_kind": "concept"},
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["question"] == "Why does CrashLoopBackOff happen?"
    assert body["refused"] is False
    assert body["reason"] == ""
    assert body["route"] == "docs"
    assert body["grounding"]["grounded"] is True
    assert len(body["citations"]) == 1
    assert body["citations"][0]["source"] == 1
    assert body["citations"][0]["document"] == "Pod Lifecycle"
    assert body["citations"][0]["page"] == 4
    assert body["citations"][0]["section"] == "Container states > CrashLoopBackOff"
    assert body["llm"]["provider"] == "gemini"
    assert body["llm"]["tokens_in"] == 120
    assert body["llm"]["tokens_out"] == 45
    assert body["llm"]["cost_inr"] > 0
    assert retriever.calls == [("Why does CrashLoopBackOff happen?", 5, {"doc_kind": "concept"})]
    assert primary.call_count == 2


def test_ask_router_refusal_blocks_personal_and_off_topic_without_retrieval() -> None:
    """Router classification of `personal` or `off_topic` refuses before retriever search."""
    for label in ("personal", "off_topic"):
        client, primary, retriever = _make_ask_client(responses=[label])
        with client:
            resp = client.post("/v1/ask", json={"question": "Is production cluster healthy?"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["refused"] is True
        assert body["answer"] == REFUSAL
        assert body["reason"] == REASONS[label]
        assert body["route"] == label
        assert body["citations"] == []
        assert retriever.calls == []
        assert primary.call_count == 1


def test_ask_similarity_refusal_below_min_score_skips_answer_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Q6-style score (0.5783) below default ask_min_score (0.65) refuses without calling LLM."""
    monkeypatch.delenv("ASK_MIN_SCORE", raising=False)
    low_hit = make_hit(chunk_id=9, score=0.5783, text="Managing Secrets with kubectl.")
    client, primary, retriever = _make_ask_client(responses=["docs"], hits=[low_hit])
    with client:
        resp = client.post("/v1/ask", json={"question": "What is my cluster DB password?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["answer"] == REFUSAL
    assert body["reason"] == REASONS["no_match"]
    assert body["citations"] == []
    assert len(retriever.calls) == 1
    assert primary.call_count == 1


def test_an_answer_with_an_invented_citation_is_withheld() -> None:
    """Invented citation `[7]` causes `finish()` to withhold the draft and refuse."""
    client, _primary, _retriever = _make_ask_client(
        responses=[
            "docs",
            "Restart policies trigger exponential backoff delays across pods [7].",
        ]
    )
    with client:
        resp = client.post("/v1/ask", json={"question": "Why does Pod restart?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["answer"] == REFUSAL
    assert body["reason"] == REASONS["ungrounded"]
    assert body["citations"] == []
    assert body["grounding"]["grounded"] is False
    assert body["grounding"]["unknown_sources"] == [7]


def test_ask_model_in_sources_refusal_sets_not_in_sources_reason() -> None:
    """When the model itself replies with REFUSAL, grounding passes and reason is not_in_sources."""
    client, _primary, _retriever = _make_ask_client(responses=["docs", REFUSAL])
    with client:
        resp = client.post("/v1/ask", json={"question": "Does K8s support proprietary X?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["answer"] == REFUSAL
    assert body["reason"] == REASONS["not_in_sources"]
    assert body["citations"] == []
    assert body["grounding"]["grounded"] is True


def test_ask_citations_preserve_first_use_order_and_source_metadata() -> None:
    """Multiple cited sources appear in first-use order with exact hit citation metadata."""
    client, _primary, _retriever = _make_ask_client(
        responses=[
            "docs",
            (
                "Inspect failing container logs with kubectl logs --previous [2]. "
                "CrashLoopBackOff occurs when a container exits repeatedly [1]."
            ),
        ]
    )
    with client:
        resp = client.post("/v1/ask", json={"question": "How do I debug CrashLoopBackOff?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is False
    assert [c["source"] for c in body["citations"]] == [2, 1]
    assert body["citations"][0]["document"] == "Debug Pods"
    assert body["citations"][0]["page"] == 2
    assert (
        body["citations"][0]["url"]
        == "https://kubernetes.io/docs/tasks/debug/debug-application/debug-pods/"
    )
    assert body["citations"][1]["document"] == "Pod Lifecycle"
    assert body["citations"][1]["page"] == 4


def test_ask_provider_or_retriever_failure_returns_503_and_invalid_input_400() -> None:
    """Both LLM failure and missing embedder return 503; blank question/bad filter return 400."""
    # 1. All LLM providers fail
    client_503, _p, _r = _make_ask_client(
        responses=[],
        errors=[ProviderError("gemini", 503, "Capacity exceeded", retryable=True)],
        fallback_errors=[ProviderError("groq", 503, "Overloaded", retryable=True)],
    )
    with client_503:
        bad_q = client_503.post("/v1/ask", json={"question": "   "})
        assert bad_q.status_code == 400
        bad_flt = client_503.post(
            "/v1/ask",
            json={"question": "CrashLoopBackOff?", "filters": {"Bad-Key": "1"}},
        )
        assert bad_flt.status_code == 400

        failed_llm = client_503.post("/v1/ask", json={"question": "CrashLoopBackOff?"})
        assert failed_llm.status_code == 503
        assert "unavailable" in failed_llm.json()["detail"].lower()

    # 2. Missing embedder (RetrieverUnavailableError -> 503 while /health stays 200)
    no_key_settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        gemini_api_key="",
        embed_api_key="",
        ask_router=False,
        _env_file=None,
    )
    app = create_app(no_key_settings)
    app.dependency_overrides[get_gateway] = lambda: LLMGateway(
        primary=FakeLLM(responses=[]),
        fallback=FakeLLM(responses=[]),
    )
    with TestClient(app) as unconfigured_client:
        assert unconfigured_client.get("/health").status_code == 200
        search_res = unconfigured_client.post("/v1/ask", json={"question": "CrashLoopBackOff?"})
        assert search_res.status_code == 503
        assert "No embedding model is configured." in search_res.json()["detail"]


def test_ask_streaming_emits_deltas_and_done_then_handles_midstream_error() -> None:
    """`stream=True` emits `delta` JSON chunks followed by `event: done`, or `event: error`."""
    client, _primary, _retriever = _make_ask_client(
        responses=[
            "docs",
            (
                "CrashLoopBackOff occurs when a container exits repeatedly "
                "with exponential restart backoff [1]."
            ),
        ]
    )
    with client:
        resp = client.post(
            "/v1/ask",
            json={"question": "Explain CrashLoopBackOff", "stream": True},
        )
    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    events = _parse_sse(resp.text)
    delta_events = [payload for name, payload in events if name == "message"]
    done_events = [payload for name, payload in events if name == "done"]
    assert delta_events
    assert all("delta" in d for d in delta_events)
    assert len(done_events) == 1
    final_body = done_events[0]
    assert final_body["refused"] is False
    assert final_body["grounding"]["grounded"] is True
    assert final_body["citations"][0]["page"] == 4
    assert final_body["llm"]["cost_inr"] > 0

    # Mid-stream provider interruption emits `event: error` instead of `event: done`
    class MidStreamFailLLM(FakeLLM):
        async def stream(
            self,
            messages: list[dict[str, str]],
            model: str | None = None,
        ) -> AsyncIterator[StreamChunk]:
            yield StreamChunk(delta="Partial ", model=self.default_model, provider=self.name)
            raise RuntimeError("Upstream stream aborted")

    app_settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        ask_router=False,
        _env_file=None,
    )
    failing_gateway = LLMGateway(primary=MidStreamFailLLM(), fallback=FakeLLM())
    app = create_app(app_settings)
    app.dependency_overrides[check_db] = lambda: True
    app.dependency_overrides[get_gateway] = lambda: failing_gateway
    app.dependency_overrides[get_retriever] = lambda: FakeRetriever([make_hit(score=0.9)])
    with TestClient(app) as fail_client:
        err_resp = fail_client.post(
            "/v1/ask",
            json={"question": "Explain CrashLoopBackOff", "stream": True},
        )
    assert err_resp.status_code == 200
    err_events = _parse_sse(err_resp.text)
    assert any(name == "message" and payload["delta"] == "Partial " for name, payload in err_events)
    assert any(name == "error" and "aborted" in payload["detail"] for name, payload in err_events)
    assert not any(name == "done" for name, _ in err_events)


def test_ask_partially_cited_answer_with_uncited_conclusion_is_withheld() -> None:
    """Answers with cited facts plus an uncited factual conclusion are withheld."""
    client, _primary, _retriever = _make_ask_client(
        responses=[
            "docs",
            (
                "CrashLoopBackOff occurs when a container exits repeatedly "
                "and kubelet applies exponential restart backoff [1]. "
                "Hence the Pod enters backoff immediately due to memory limits."
            ),
        ]
    )
    with client:
        resp = client.post("/v1/ask", json={"question": "Why does CrashLoopBackOff happen?"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["refused"] is True
    assert body["answer"] == REFUSAL
    assert body["reason"] == REASONS["ungrounded"]
    assert body["citations"] == []
    assert body["grounding"]["grounded"] is False
    assert body["grounding"]["sentences"] == 2
    assert body["grounding"]["uncited"] == 1


def test_ask_similarity_threshold_boundaries_empty_hits_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threshold 0.65 enforces empty hits, exact boundary, and ASK_MIN_SCORE env overrides."""
    monkeypatch.delenv("ASK_MIN_SCORE", raising=False)
    hit_text = "Resolve NodeNotReady caused by DiskPressure by reclaiming disk space."

    # 1. Empty retrieval hits refuse before answer model generation.
    client_empty, primary_empty, _ = _make_ask_client(responses=["docs"], hits=[])
    with client_empty:
        empty_res = client_empty.post("/v1/ask", json={"question": "DiskPressure NodeNotReady?"})
    assert empty_res.status_code == 200
    assert empty_res.json()["refused"] is True
    assert empty_res.json()["reason"] == REASONS["no_match"]
    assert primary_empty.call_count == 1

    # 2. Exact boundary 0.6499 refuses while exact 0.6500 and 0.6501 pass Gate 2.
    below_hit = make_hit(chunk_id=11, score=0.6499, text=hit_text)
    client_below, primary_below, _ = _make_ask_client(
        responses=["docs", "Reclaim disk space for NodeNotReady [1]."], hits=[below_hit]
    )
    with client_below:
        below_res = client_below.post("/v1/ask", json={"question": "DiskPressure NodeNotReady?"})
    assert below_res.json()["refused"] is True
    assert below_res.json()["reason"] == REASONS["no_match"]
    assert primary_below.call_count == 1

    for passing_score in (0.65, 0.6501):
        pass_hit = make_hit(chunk_id=12, page_no=6, text=hit_text, score=passing_score)
        client_ok, primary_ok, _ = _make_ask_client(
            responses=["docs", "Reclaim disk space for NodeNotReady [1]."], hits=[pass_hit]
        )
        with client_ok:
            ok_res = client_ok.post("/v1/ask", json={"question": "DiskPressure NodeNotReady?"})
        assert ok_res.json()["refused"] is False
        assert ok_res.json()["citations"][0]["page"] == 6
        assert primary_ok.call_count == 2

    # 3. Environment variable override ASK_MIN_SCORE=0.80 overrides default 0.65.
    monkeypatch.setenv("ASK_MIN_SCORE", "0.80")
    override_settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        _env_file=None,
    )
    q9_hit = make_hit(chunk_id=13, score=0.7447, text=hit_text)
    client_ovr, primary_ovr, _ = _make_ask_client(
        responses=["docs"], hits=[q9_hit], settings_override=override_settings
    )
    with client_ovr:
        ovr_res = client_ovr.post("/v1/ask", json={"question": "DiskPressure NodeNotReady?"})
    assert ovr_res.json()["refused"] is True
    assert ovr_res.json()["reason"] == REASONS["no_match"]
    assert primary_ovr.call_count == 1
