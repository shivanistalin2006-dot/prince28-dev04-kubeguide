"""Kubernetes knowledge connections linking errors, resources, APIs, versions, and docs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class KnowledgeLink:
    """Explainable relationship extracted from chunk/document metadata."""

    error_message: str
    root_cause: str
    resource: str
    api_version: str
    deprecated_api: str
    k8s_version: str
    doc_ref: str
    remediation: str
    conflict: bool = False
    explanation: str = ""


def build_knowledge_links(chunks: list[dict[str, Any]]) -> list[KnowledgeLink]:
    """Build version-aware knowledge links from existing chunk metadata without inventing docs."""
    links: list[KnowledgeLink] = []
    seen_versions: dict[tuple[str, str], set[str]] = {}
    for row in chunks:
        meta = row.get("metadata") or {}
        resource = str(row.get("resource") or meta.get("resource") or "").strip()
        api_version = str(row.get("api_version") or meta.get("api_version") or "").strip()
        k8s_version = str(row.get("k8s_version") or meta.get("k8s_version") or "").strip()
        if resource and api_version:
            seen_versions.setdefault((resource, k8s_version), set()).add(api_version)

    for row in chunks:
        meta = row.get("metadata") or {}
        error_msg = str(row.get("error_message") or meta.get("error_message") or "").strip()
        resource = str(row.get("resource") or meta.get("resource") or "").strip()
        api_version = str(row.get("api_version") or meta.get("api_version") or "").strip()
        deprecated_api = str(row.get("deprecated_api") or meta.get("deprecated_api") or "").strip()
        k8s_version = str(row.get("k8s_version") or meta.get("k8s_version") or "").strip()
        doc_ref = str(row.get("url") or row.get("path") or row.get("document") or "").strip()
        root_cause = str(row.get("root_cause") or meta.get("root_cause") or "").strip()
        remediation = str(row.get("remediation") or meta.get("remediation") or "").strip()

        if not (error_msg or resource or deprecated_api) or not doc_ref:
            continue

        conflict = len(seen_versions.get((resource, k8s_version), set())) > 1
        explanation = (
            f"resource={resource or 'unknown'} api={api_version or 'unspecified'} "
            f"k8s={k8s_version or 'unspecified'} doc={doc_ref}"
        )
        if conflict:
            explanation += " [conflict: multiple api_versions for resource/k8s_version]"

        links.append(
            KnowledgeLink(
                error_message=error_msg,
                root_cause=root_cause,
                resource=resource,
                api_version=api_version,
                deprecated_api=deprecated_api,
                k8s_version=k8s_version,
                doc_ref=doc_ref,
                remediation=remediation,
                conflict=conflict,
                explanation=explanation,
            )
        )
    return links


def find_knowledge_links(
    query: str,
    links: list[KnowledgeLink],
    *,
    k8s_version: str | None = None,
) -> list[KnowledgeLink]:
    """Return matching knowledge links filtered optionally by Kubernetes version."""
    needle = query.strip().lower()
    if not needle:
        return []
    matches: list[KnowledgeLink] = []
    for link in links:
        if k8s_version and link.k8s_version and link.k8s_version != k8s_version:
            continue
        haystack = " ".join(
            [link.error_message, link.root_cause, link.resource, link.deprecated_api]
        ).lower()
        if any(term in haystack for term in needle.split() if len(term) > 2):
            matches.append(link)
    return matches
