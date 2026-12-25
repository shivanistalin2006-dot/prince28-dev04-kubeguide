"""Offline unit tests for D14 answer prompt versioning, preservation, and citation rules."""

from __future__ import annotations

from pathlib import Path

from kubeguide.llm.classify import find_leaks
from kubeguide.llm.gateway import FakeLLM, LLMGateway
from kubeguide.llm.prompts import load as load_prompt
from kubeguide.llm.prompts import versions as prompt_versions
from kubeguide.rag.answer import Answerer, AskConfig, build_messages
from kubeguide.rag.grounding import REFUSAL, check
from kubeguide.retrieval.evalset import load_cases
from kubeguide.retrieval.vector import Hit
from tests.conftest import FakeRetriever
from tests.unit.helpers import make_hit

PROMPTS_DIR = Path("prompts")


def test_answer_prompt_versions_preserve_prior_and_select_v3() -> None:
    """Adding answer_v3 preserves v1 and v2 and selects [1, 2, 3] latest as v3."""
    assert prompt_versions(PROMPTS_DIR, "answer") == [1, 2, 3]

    ver1, prompt1 = load_prompt(PROMPTS_DIR, "answer", version=1)
    assert ver1 == 1
    assert "What KubeGuide does:" in prompt1
    assert REFUSAL in prompt1
    assert "Example (supported):" not in prompt1

    ver2, prompt2 = load_prompt(PROMPTS_DIR, "answer", version=2)
    assert ver2 == 2
    assert "Do NOT write uncited factual" not in prompt2

    ver_latest, prompt3 = load_prompt(PROMPTS_DIR, "answer")
    assert ver_latest == 3
    assert prompt3 != prompt1
    assert prompt3 != prompt2


def test_answer_v3_rules_prohibit_uncited_conclusions_and_preserve_safety() -> None:
    """answer_v3 preserves v2 safety rules and explicitly bans uncited conclusions."""
    eval_questions = [case.q for case in load_cases(Path("eval/retrieval_set.jsonl"))]

    for version in (2, 3):
        _ver, text = load_prompt(PROMPTS_DIR, "answer", version=version)
        lowered = text.lower()
        assert "[1]" in text
        assert "[1, 2]" in text
        assert "every factual sentence" in lowered
        assert REFUSAL in text
        assert "150 words" in lowered
        assert "kubernetes version" in lowered
        assert "<sources>" in text
        assert "<question>" in text
        assert "untrusted data" in lowered
        assert "example (supported):" in lowered
        assert "example (insufficient evidence):" in lowered
        assert find_leaks(text, eval_questions) == []

    _ver3, prompt3 = load_prompt(PROMPTS_DIR, "answer", version=3)
    assert "Do NOT write uncited factual introduction, transition, or summary sentences." in prompt3
    assert "conclusions beginning with 'Thus', 'Therefore', or 'In summary'" in prompt3
    assert "Alternatively, omit the concluding summary sentence." in prompt3


def test_answer_v2_citation_formatting_passes_while_uncited_draft_is_withheld() -> None:
    """Uncited multi-sentence drafts fail grounding; `[n]`-cited v2-style sentences pass."""
    sources = {
        1: (
            "CrashLoopBackOff occurs when a container exits repeatedly "
            "and kubelet applies exponential restart backoff."
        ),
        2: "Exit code 137 indicates SIGKILL, often triggered by exceeding container memory limits.",
    }

    # Reproduce the live Q1 failure shape (4 sentences with 0 citation markers).
    uncited = (
        "A Pod enters CrashLoopBackOff when a container exits repeatedly. "
        "Kubelet applies exponential restart backoff delays. "
        "Exit code 137 indicates SIGKILL termination. "
        "Memory limit breaches often trigger that signal."
    )
    uncited_report = check(uncited, sources)
    assert uncited_report.grounded is False
    assert uncited_report.summary()["sentences"] == 4
    assert uncited_report.summary()["uncited"] == 4

    # Citing every factual sentence passes grounding and preserves citation order.
    cited = (
        "A Pod enters CrashLoopBackOff when a container exits repeatedly and kubelet applies "
        "exponential restart backoff [1]. Exit code 137 indicates SIGKILL triggered when "
        "exceeding container memory limits [2]."
    )
    cited_report = check(cited, sources)
    assert cited_report.grounded is True
    assert cited_report.cited == [1, 2]
    assert cited_report.summary()["uncited"] == 0


async def test_answerer_with_answer_v3_prompt_builds_safe_messages_and_cites() -> None:
    """Answerer uses latest answer_v3 system prompt and resolves citations deterministically."""
    ver, prompt3 = load_prompt(PROMPTS_DIR, "answer")
    assert ver == 3
    hits: list[Hit] = [
        make_hit(
            chunk_id=10,
            document="Deprecated API Migration Guide",
            url="https://kubernetes.io/docs/reference/using-api/deprecation-guide/",
            page_no=4,
            headings=["v1.25", "CronJob"],
            text="The batch/v1beta1 API of CronJob was removed in Kubernetes v1.25; use batch/v1.",
            score=0.89,
        )
    ]
    msgs = build_messages(prompt3, "Which CronJob API works in v1.25?", hits)
    assert msgs[0] == {"role": "system", "content": prompt3}
    assert "<sources>" in msgs[1]["content"]
    assert "<question>\nWhich CronJob API works in v1.25?\n</question>" in msgs[1]["content"]

    gateway = LLMGateway(
        primary=FakeLLM(
            responses=[
                "In Kubernetes v1.25, batch/v1beta1 was removed so use batch/v1 for CronJob [1]."
            ]
        ),
        fallback=FakeLLM(),
    )
    answerer = Answerer(
        gateway=gateway,
        retriever=FakeRetriever(hits),
        config=AskConfig(prompt=prompt3, version="answer_v3", k=5, min_score=0.35, router=None),
    )
    ans = await answerer.ask("Which CronJob API works in v1.25?")
    assert ans.refused is False
    assert ans.grounding["grounded"] is True
    assert len(ans.citations) == 1
    assert ans.citations[0]["page"] == 4
