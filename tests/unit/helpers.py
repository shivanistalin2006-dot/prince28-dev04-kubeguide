"""Shared unit test helpers for building retrieval `Hit` fixtures."""

from __future__ import annotations

from typing import Any

from kubeguide.retrieval.vector import Hit


def make_hit(
    *,
    chunk_id: int = 1,
    document_id: int = 1,
    document: str = "Pod Lifecycle",
    url: str | None = "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
    page_no: int = 2,
    page_end: int = 2,
    headings: list[str] | None = None,
    kind: str = "text",
    text: str = "CrashLoopBackOff means a container in the Pod exits repeatedly.",
    score: float = 0.87,
    metadata: dict[str, Any] | None = None,
    parent_id: int | None = None,
) -> Hit:
    """Create a deterministic `Hit` object for unit tests."""
    return Hit(
        chunk_id=chunk_id,
        document_id=document_id,
        document=document,
        url=url,
        page_no=page_no,
        page_end=page_end,
        headings=list(headings if headings is not None else ["Container states"]),
        kind=kind,
        text=text,
        score=score,
        metadata=dict(metadata if metadata is not None else {"doc_kind": "concept", "year": 2025}),
        parent_id=parent_id,
    )
