"""Unit tests for the D14 word-overlap grounding checker (`kubeguide.rag.grounding`)."""

from __future__ import annotations

from kubeguide.rag.grounding import REFUSAL, check, is_refusal, words


def test_supported_answer_passes_and_preserves_first_use_citation_order() -> None:
    """Valid citations with >= 50% lexical overlap pass and list sources in first-use order."""
    sources = {
        1: "The Pod enters CrashLoopBackOff when the container exits repeatedly after startup.",
        2: "Check container logs with kubectl logs before adjusting memory limits.",
    }
    answer = (
        "Inspect container logs with kubectl logs before changing memory limits [2]. "
        "Repeated container exits after startup trigger CrashLoopBackOff [1, 2]."
    )
    report = check(answer, sources)
    assert report.refused is False
    assert report.unknown == []
    assert report.cited == [2, 1]
    assert report.grounded is True
    assert report.summary() == {
        "grounded": True,
        "sentences": 2,
        "uncited": 0,
        "unsupported": [],
        "unknown_sources": [],
    }


def test_refusal_passes_grounding_without_citations() -> None:
    """Explicit refusal answers are treated as grounded without requiring citations."""
    sources = {1: "Deployments manage ReplicaSets declaratively."}
    for reply in (REFUSAL, "I do not know from the provided documents."):
        assert is_refusal(reply) is True
        report = check(reply, sources)
        assert report.refused is True
        assert report.grounded is True
        assert report.cited == []
        assert report.summary()["grounded"] is True


def test_invented_source_number_fails_grounding() -> None:
    """Any citation pointing outside the numbered sources map fails grounding."""
    sources = {1: "CrashLoopBackOff indicates repeated container crashes."}
    answer = "CrashLoopBackOff indicates repeated crashes [1]. Restart policy controls retries [7]."
    report = check(answer, sources)
    assert report.unknown == [7]
    assert report.cited == [1]
    assert report.grounded is False
    assert report.summary()["unknown_sources"] == [7]


def test_unsupported_drifting_sentence_fails_grounding() -> None:
    """A sentence whose key content words do not appear in its cited source is unsupported."""
    sources = {
        1: "PodSecurityPolicy was removed in Kubernetes v1.25 in favor of Pod Security Admission."
    }
    answer = (
        "Helm chart hooks execute arbitrary database backups during cluster upgrades "
        "and store encrypted snapshots inside S3 buckets [1]."
    )
    report = check(answer, sources)
    assert report.unknown == []
    assert report.grounded is False
    assert len(report.claims) == 1
    assert report.claims[0].supported is False
    assert report.claims[0].support < 0.5
    assert len(report.summary()["unsupported"]) == 1


def test_answer_without_any_citations_fails_grounding() -> None:
    """Even matching prose fails grounding when no sentence cites a source marker."""
    sources = {1: "PodSecurityPolicy was removed in Kubernetes v1.25."}
    answer = "PodSecurityPolicy was removed in Kubernetes v1.25."
    report = check(answer, sources)
    assert report.cited == []
    assert report.grounded is False
    assert report.summary()["uncited"] == 1


def test_stemming_empty_answers_and_uncited_lead_in_fails() -> None:
    """words() stems plurals lightly; empty text and uncited lead-ins fail grounding."""
    stemmed = words("The parameters describe Kubernetes deployments and v1.25 pods.")
    assert "parameter" in stemmed
    assert "deployment" in stemmed
    assert "pods" in stemmed  # length == 4 stays unstemmed (`len(word) > 4`)
    assert "the" not in stemmed

    sources = {1: "Vertical scaling changes memory requests without recreating the Pod."}
    mixed = "Let us check the details. Changing memory requests preserves the Pod [1]."
    lead_in_report = check(mixed, sources)
    assert lead_in_report.grounded is False
    assert lead_in_report.summary()["sentences"] == 2
    assert lead_in_report.summary()["uncited"] == 1

    assert check("", sources).grounded is False
    assert check("   ", sources).grounded is False
    assert check("1.", sources).grounded is False
    stopword_only = check("No [1].", sources)
    assert stopword_only.grounded is False
    assert stopword_only.claims[0].support == 0.0


def test_uncited_conclusion_and_partial_citations_fail_grounding() -> None:
    """Every factual sentence including conclusions and transitions must carry a valid citation."""
    sources = {
        1: "The container exits with code 137 after exceeding its memory limit.",
        2: "Kubelet applies exponential backoff delays putting the Pod into CrashLoopBackOff.",
    }

    uncited_conclusion = (
        "The container exited with code 137 after exceeding its memory limit [1]. "
        "Hence the container always needs larger limits."
    )
    concl_report = check(uncited_conclusion, sources)
    assert concl_report.grounded is False
    assert concl_report.summary()["sentences"] == 2
    assert concl_report.summary()["uncited"] == 1

    partial = (
        "The container exits with code 137 after exceeding its memory limit [1]. "
        "That termination triggers an immediate crash loop. "
        "Kubelet applies exponential backoff delays into CrashLoopBackOff [2]. "
        "Thus the Pod restarts continuously."
    )
    partial_report = check(partial, sources)
    assert partial_report.grounded is False
    assert partial_report.summary()["sentences"] == 4
    assert partial_report.summary()["uncited"] == 2


def test_numbered_and_bullet_lists_with_citations_pass_grounding() -> None:
    """Stripping list prefixes prevents fake uncited claims on valid Markdown lists."""
    sources = {
        1: "Check failing container logs using kubectl logs previous.",
        2: "Increase Pod container memory limits in the deployment spec.",
    }

    numbered = (
        "1. Check failing container logs using kubectl logs [1].\n"
        "2) Increase container memory limits in the spec [2]."
    )
    num_report = check(numbered, sources)
    assert num_report.grounded is True
    assert num_report.cited == [1, 2]
    assert num_report.summary() == {
        "grounded": True,
        "sentences": 2,
        "uncited": 0,
        "unsupported": [],
        "unknown_sources": [],
    }

    bulleted = (
        "- Check failing container logs using kubectl logs [1].\n"
        "* Increase container memory limits in the spec [2]."
    )
    bul_report = check(bulleted, sources)
    assert bul_report.grounded is True
    assert bul_report.cited == [1, 2]
    assert bul_report.summary()["uncited"] == 0
