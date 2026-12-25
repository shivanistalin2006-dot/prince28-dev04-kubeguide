"""Unit tests for D14 Stretch 1 benchmark & Stretch 4 LangChain architecture comparison."""

from __future__ import annotations

from eval.d14_stretch_bench import run_langchain_comparison, run_parent_context_benchmark


async def test_stretch1_parent_context_benchmark_shows_clear_before_after_gain() -> None:
    """Before parent expansion sibling remedies withhold; after expansion all 9 pass grounded."""
    summaries = await run_parent_context_benchmark()
    before, after = summaries
    assert before.expand_parents is False
    assert after.expand_parents is True
    assert before.answerable_withheld_missing_sibling == 9
    assert before.answerable_grounded == 0
    assert after.answerable_grounded == 9
    assert after.answerable_withheld_missing_sibling == 0
    assert after.expected_source_cited == 9
    assert after.unanswerable_refused == 1
    assert after.total_parents_expanded == 27
    assert after.avg_context_tokens > before.avg_context_tokens


async def test_stretch4_langchain_comparison_measures_gate_differences_deterministically() -> None:
    """Native KubeGuide enforces Q6 refusal, citations, and adversarial gates; naive RAG omits."""
    report = await run_langchain_comparison()
    assert report["langchain_installed"] is False
    assert report["kubeguide_direct_deps"] == 13
    native, lc_proto = report["summaries"]

    assert native["q6_unanswerable_refused"] is True
    assert native["answerable_grounded"] == 9
    assert native["expected_citations_mapped"] == 9
    assert native["adversarial_unsupported_withheld"] == 4
    assert native["direct_injection_blocked"] == 1
    assert native["parent_context_expanded_count"] == 27

    assert lc_proto["q6_unanswerable_refused"] is False
    assert lc_proto["expected_citations_mapped"] == 0
    assert lc_proto["adversarial_unsupported_withheld"] == 0
    assert lc_proto["direct_injection_blocked"] == 0
    assert lc_proto["parent_context_expanded_count"] == 0
