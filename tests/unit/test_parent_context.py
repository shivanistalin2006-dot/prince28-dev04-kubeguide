"""Unit tests for D14 Stretch 1: parent-chunk context expansion."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kubeguide.api.deps import check_db, get_gateway, get_retriever
from kubeguide.api.main import create_app
from kubeguide.config import Settings
from kubeguide.llm.gateway import FakeLLM, LLMGateway
from kubeguide.rag.answer import REASONS, Answerer, AskConfig, expand_parent_context
from kubeguide.rag.grounding import REFUSAL
from kubeguide.retrieval.vector import Hit
from tests.conftest import FakeRetriever
from tests.unit.helpers import make_hit


def test_expand_parent_context_avoids_duplicates_and_handles_missing() -> None:
    """Only the first hit per `parent_id` expands; missing/empty parents stay intact."""
    sibling_a = make_hit(
        chunk_id=101,
        page_no=4,
        headings=["Container states", "CrashLoopBackOff"],
        text="CrashLoopBackOff means a container exits repeatedly.",
        score=0.92,
        parent_id=10,
    )
    sibling_b = make_hit(
        chunk_id=102,
        page_no=5,
        headings=["Container states", "CrashLoopBackOff"],
        text="Inspect logs with kubectl logs --previous.",
        score=0.86,
        parent_id=10,
    )
    missing_parent_hit = make_hit(
        chunk_id=103,
        page_no=6,
        text="Standalone child whose parent was removed.",
        score=0.80,
        parent_id=999,
    )
    blank_parent_hit = make_hit(
        chunk_id=104,
        page_no=7,
        text="Child whose parent entry is blank.",
        score=0.78,
        parent_id=20,
    )

    parent_full = (
        "CrashLoopBackOff means a container exits repeatedly.\n\n"
        "Inspect logs with kubectl logs --previous and verify memory limits."
    )
    expanded, count, used_tokens = expand_parent_context(
        [sibling_a, sibling_b, missing_parent_hit, blank_parent_hit],
        {10: parent_full, 20: "   "},
        max_context_tokens=2400,
    )

    assert count == 1
    assert used_tokens > 0
    assert expanded[0].text == parent_full
    assert expanded[0].page_no == 4  # citation metadata untouched
    assert expanded[0].headings == ["Container states", "CrashLoopBackOff"]
    # Second sibling under same parent does NOT duplicate parent text.
    assert expanded[1].text == sibling_b.text
    # Missing and whitespace-only parents fall back cleanly.
    assert expanded[2].text == missing_parent_hit.text
    assert expanded[3].text == blank_parent_hit.text


def test_expand_parent_context_respects_token_budget() -> None:
    """Expansion stops once `max_context_tokens` would be exceeded."""
    hit_1 = make_hit(
        chunk_id=1,
        text="Short child chunk one.",
        score=0.90,
        parent_id=11,
    )
    hit_2 = make_hit(
        chunk_id=2,
        text="Short child chunk two.",
        score=0.85,
        parent_id=22,
    )
    parent_1 = " ".join(["oomkilled"] * 30)  # ~74 tokens
    parent_2 = " ".join(["eviction"] * 80)  # ~179 tokens

    expanded, count, used_tokens = expand_parent_context(
        [hit_1, hit_2],
        {11: parent_1, 22: parent_2},
        max_context_tokens=110,
    )
    assert count == 1
    assert used_tokens <= 110
    assert expanded[0].text == parent_1
    assert expanded[1].text == hit_2.text


async def test_before_vs_after_parent_expansion_on_sibling_facts() -> None:
    """Without parent expansion sibling remediation fails grounding; with it, it passes."""
    child_hit = make_hit(
        chunk_id=201,
        document="Pod Lifecycle",
        page_no=4,
        headings=["Container states", "CrashLoopBackOff"],
        text="CrashLoopBackOff indicates repeated container startup failures.",
        score=0.91,
        parent_id=50,
    )
    parent_text = (
        "CrashLoopBackOff indicates repeated container startup failures.\n\n"
        "Remediation: check previous logs with kubectl logs --previous "
        "and raise container memory limits if exit code 137 appears."
    )
    answer_text = (
        "CrashLoopBackOff indicates repeated container failures; check previous logs with "
        "kubectl logs --previous and raise memory limits for exit code 137 [1]."
    )

    retriever_before = FakeRetriever([child_hit], parents={50: parent_text})
    before = Answerer(
        gateway=LLMGateway(primary=FakeLLM(responses=[answer_text]), fallback=FakeLLM()),
        retriever=retriever_before,
        config=AskConfig(
            prompt="Answer only from sources.",
            version="answer_v3",
            min_score=0.65,
            expand_parents=False,
        ),
    )
    ans_before = await before.ask("How do I diagnose CrashLoopBackOff?")
    assert ans_before.refused is True
    assert ans_before.reason == "ungrounded"
    assert retriever_before.parent_calls == []

    retriever_after = FakeRetriever([child_hit], parents={50: parent_text})
    after = Answerer(
        gateway=LLMGateway(primary=FakeLLM(responses=[answer_text]), fallback=FakeLLM()),
        retriever=retriever_after,
        config=AskConfig(
            prompt="Answer only from sources.",
            version="answer_v3",
            min_score=0.65,
            expand_parents=True,
        ),
    )
    ans_after = await after.ask("How do I diagnose CrashLoopBackOff?")
    assert ans_after.refused is False
    assert ans_after.parents_expanded == 1
    assert ans_after.context_tokens > 25
    assert ans_after.citations[0]["document"] == "Pod Lifecycle"
    assert ans_after.citations[0]["page"] == 4
    assert ans_after.citations[0]["section"] == "Container states > CrashLoopBackOff"
    assert child_hit.text[:40] in ans_after.citations[0]["snippet"]
    assert retriever_after.parent_calls == [[50]]


async def test_legacy_retriever_without_parent_texts_method_works() -> None:
    """Retrievers defining only `search()` work seamlessly when parent expansion is enabled."""

    class SearchOnlyRetriever:
        async def search(
            self, query: str, *, k: int = 5, filters: dict[str, str] | None = None
        ) -> list[Hit]:
            del query, k, filters
            return [
                make_hit(
                    chunk_id=1,
                    text="PodSecurityPolicy was removed in Kubernetes v1.25.",
                    score=0.90,
                    parent_id=777,
                )
            ]

    gw = LLMGateway(
        primary=FakeLLM(responses=["PodSecurityPolicy was removed in Kubernetes v1.25 [1]."]),
        fallback=FakeLLM(),
    )
    answerer = Answerer(
        gateway=gw,
        retriever=SearchOnlyRetriever(),
        config=AskConfig(prompt="Cite [1].", version="answer_v3", expand_parents=True),
    )
    ans = await answerer.ask("When was PodSecurityPolicy removed?")
    assert ans.refused is False
    assert ans.parents_expanded == 0
    assert ans.citations[0]["page"] == 2


def test_parent_context_settings_and_api_endpoint_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings default `ask_parent_context=True` / `2400` tokens and support env overrides."""
    monkeypatch.delenv("ASK_PARENT_CONTEXT", raising=False)
    monkeypatch.delenv("ASK_MAX_CONTEXT_TOKENS", raising=False)
    defaults = Settings(app_env="ci", database_url="postgresql://localhost/u", _env_file=None)
    assert defaults.ask_parent_context is True
    assert defaults.ask_max_context_tokens == 2400

    monkeypatch.setenv("ASK_PARENT_CONTEXT", "false")
    monkeypatch.setenv("ASK_MAX_CONTEXT_TOKENS", "900")
    overridden = Settings(app_env="ci", database_url="postgresql://localhost/u", _env_file=None)
    assert overridden.ask_parent_context is False
    assert overridden.ask_max_context_tokens == 900

    hit = make_hit(
        chunk_id=1,
        text="Container exits repeatedly during Pod startup.",
        score=0.90,
        parent_id=10,
    )
    parent = "Container exits repeatedly.\n\nInspect logs using kubectl logs --previous."
    app = create_app(overridden)
    app.dependency_overrides[check_db] = lambda: True
    app.dependency_overrides[get_gateway] = lambda: LLMGateway(
        primary=FakeLLM(responses=["docs", "Inspect logs using kubectl logs --previous [1]."]),
        fallback=FakeLLM(),
    )
    app.dependency_overrides[get_retriever] = lambda: FakeRetriever([hit], parents={10: parent})
    with TestClient(app) as client:
        res = client.post("/v1/ask", json={"question": "How do I inspect CrashLoopBackOff logs?"})
    assert res.status_code == 200
    assert res.json()["refused"] is True
    assert res.json()["answer"] == REFUSAL
    assert res.json()["reason"] == REASONS["ungrounded"]
