"""Unit tests for Feature D: Kubernetes knowledge connections."""

from __future__ import annotations

from kubeguide.retrieval.knowledge import build_knowledge_links, find_knowledge_links


def test_knowledge_links_valid_missing_and_conflict() -> None:
    """build_knowledge_links handles valid metadata, skips missing doc_ref, and flags conflicts."""
    chunks = [
        {
            "url": "https://kubernetes.io/docs/concepts/workloads/pods/",
            "k8s_version": "1.30",
            "metadata": {
                "error_message": "CrashLoopBackOff",
                "root_cause": "Container exits repeatedly",
                "resource": "Pod",
                "api_version": "v1",
                "remediation": "Check kubectl logs --previous",
            },
        },
        {
            "path": "missing_doc_should_be_skipped",
            "url": "",
            "document": "",
            "metadata": {},
        },
        {
            "path": "policy/psp.md",
            "k8s_version": "1.25",
            "metadata": {
                "resource": "PodSecurityPolicy",
                "api_version": "policy/v1beta1",
                "deprecated_api": "policy/v1beta1",
                "remediation": "Migrate to Pod Security Admission",
            },
        },
        {
            "path": "policy/psp-alt.md",
            "k8s_version": "1.25",
            "metadata": {
                "resource": "PodSecurityPolicy",
                "api_version": "policy/v1",
            },
        },
    ]

    links = build_knowledge_links(chunks)
    assert len(links) == 3
    assert links[0].conflict is False
    assert "k8s=1.30" in links[0].explanation
    assert links[1].conflict is True
    assert "conflict" in links[1].explanation

    pod_links = find_knowledge_links("CrashLoopBackOff", links, k8s_version="1.30")
    assert len(pod_links) == 1
    assert pod_links[0].remediation == "Check kubectl logs --previous"
    assert find_knowledge_links("CrashLoopBackOff", links, k8s_version="1.29") == []
