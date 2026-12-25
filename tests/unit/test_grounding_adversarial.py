"""Unit tests for D14 Stretch 2: deliberately unsupported answers & grounding limits."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from kubeguide.api.deps import check_db, get_gateway, get_retriever
from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.llm.gateway import FakeLLM, LLMGateway
from kubeguide.rag.answer import REASONS
from kubeguide.rag.grounding import REFUSAL, check
from tests.conftest import FakeRetriever
from tests.unit.helpers import make_hit

_SOURCE_TEXT = (
    "CrashLoopBackOff indicates a container is starting, crashing repeatedly, "
    "and kubelet applies an exponential restart backoff delay."
)


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse SSE frames into `(event_name, json_payload)` tuples."""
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


def _make_adversarial_client(bad_draft: str) -> TestClient:
    """Create a deterministic TestClient returning `bad_draft` from FakeLLM."""
    settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        _env_file=None,
    )
    hit = make_hit(
        chunk_id=1,
        document="Pod Lifecycle",
        page_no=4,
        headings=["Container states", "CrashLoopBackOff"],
        text=_SOURCE_TEXT,
        score=0.91,
    )
    gateway = LLMGateway(
        primary=FakeLLM(name="gemini", responses=["docs", bad_draft, "docs", bad_draft]),
        fallback=FakeLLM(name="groq", responses=["Fallback [1]."]),
    )
    app = create_app(settings)
    app.dependency_overrides[check_db] = lambda: True
    app.dependency_overrides[get_gateway] = lambda: gateway
    app.dependency_overrides[get_retriever] = lambda: FakeRetriever([hit])
    return TestClient(app)


@pytest.mark.parametrize(
    ("case_name", "bad_draft", "expected_unknown", "expected_uncited", "min_unsupported"),
    [
        (
            "invented_citation_id",
            "CrashLoopBackOff means kubelet waits between restarts [9].",
            [9],
            0,
            0,
        ),
        (
            "unsupported_factual_claim",
            (
                "Kubernetes triggers Helm chart snapshot rollbacks across etcd quorum nodes "
                "whenever persistent volumes detach unexpectedly [1]."
            ),
            [],
            0,
            1,
        ),
        (
            "partially_supported_answer",
            (
                "CrashLoopBackOff occurs when a container crashes repeatedly with restart "
                "backoff [1]. "
                "External KMS hardware plugins then wipe node kubeconfig certificates [1]."
            ),
            [],
            0,
            1,
        ),
        (
            "uncited_conclusion",
            (
                "CrashLoopBackOff indicates a container crashes repeatedly and kubelet applies "
                "an exponential restart backoff delay [1]. "
                "Therefore, immediately drain and cordon every cluster node."
            ),
            [],
            1,
            0,
        ),
    ],
)
def test_adversarial_unsupported_drafts_withheld_in_json_and_sse(
    case_name: str,
    bad_draft: str,
    expected_unknown: list[int],
    expected_uncited: int,
    min_unsupported: int,
) -> None:
    """FakeLLM unsupported drafts are withheld with REFUSAL in both JSON and SSE responses."""
    del case_name
    with _make_adversarial_client(bad_draft) as client:
        # 1. Non-streaming JSON endpoint
        json_resp = client.post(
            "/v1/ask",
            json={"question": "Why does CrashLoopBackOff happen?", "stream": False},
        )
        assert json_resp.status_code == 200
        json_body = json_resp.json()
        assert json_body["refused"] is True
        assert json_body["answer"] == REFUSAL
        assert json_body["reason"] == REASONS["ungrounded"]
        assert json_body["citations"] == []
        assert json_body["grounding"]["grounded"] is False
        assert json_body["grounding"]["unknown_sources"] == expected_unknown
        assert json_body["grounding"]["uncited"] == expected_uncited
        assert len(json_body["grounding"]["unsupported"]) >= min_unsupported

        # 2. Streaming SSE endpoint (final `event: done` payload enforces strict grounding)
        sse_resp = client.post(
            "/v1/ask",
            json={"question": "Why does CrashLoopBackOff happen?", "stream": True},
        )
        assert sse_resp.status_code == 200
        events = _parse_sse(sse_resp.text)
        done_events = [payload for name, payload in events if name == "done"]
        assert len(done_events) == 1
        final_body = done_events[0]
        assert final_body["refused"] is True
        assert final_body["answer"] == REFUSAL
        assert final_body["reason"] == REASONS["ungrounded"]
        assert final_body["citations"] == []
        assert final_body["grounding"]["grounded"] is False
        assert final_body["grounding"]["unknown_sources"] == expected_unknown
        assert final_body["grounding"]["uncited"] == expected_uncited
        assert len(final_body["grounding"]["unsupported"]) >= min_unsupported


def test_break_the_checker_documents_word_overlap_numeric_and_negation_limits() -> None:
    """Wrong version numbers or negations copying source words expose word-overlap limits."""
    sources = {
        1: "PodSecurityPolicy was removed in Kubernetes v1.25 in favor of Pod Security Admission."
    }
    # Flipping v1.25 -> v1.21 keeps >85% word overlap, so bag-of-words check() passes it.
    wrong_version = (
        "PodSecurityPolicy was removed in Kubernetes v1.21 in favor of Pod Security Admission [1]."
    )
    report_num = check(wrong_version, sources)
    assert report_num.grounded is True
    assert report_num.claims[0].support >= 0.85

    # Stopwords like "not" are ignored by words(), so semantic inversion also passes word overlap.
    inverted_claim = (
        "PodSecurityPolicy was not removed in Kubernetes v1.25 for Pod Security Admission [1]."
    )
    report_neg = check(inverted_claim, sources)
    assert report_neg.grounded is True
    assert report_neg.claims[0].support >= 0.85
