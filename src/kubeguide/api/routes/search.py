"""Semantic vector search endpoint (`GET /v1/search`)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from kubeguide.api.deps import get_retriever
from kubeguide.db.repository import FILTER_KEY
from kubeguide.ingest.embed import EmbeddingError
from kubeguide.retrieval.retriever import Retriever, RetrieverUnavailableError

router = APIRouter(prefix="/v1/search", tags=["search"])

RESERVED_PARAMS = {"q", "k"}


@router.get(
    "",
    summary="Semantic chunk search",
    description=(
        "Search indexed documentation chunks by semantic similarity with metadata filters."
    ),
)
async def search_chunks(
    request: Request,
    retriever: Annotated[Retriever, Depends(get_retriever)],
    q: str = Query(min_length=1, description="Natural-language troubleshooting query"),
    k: int = Query(default=5, ge=1, le=20, description="Maximum number of results to return"),
) -> dict[str, Any]:
    """Embed query `q` and return top-`k` matching chunks."""
    if not q.strip():
        raise HTTPException(status_code=400, detail="Query parameter 'q' cannot be empty.")

    filters: dict[str, str] = {}
    for key, value in request.query_params.items():
        if key in RESERVED_PARAMS:
            continue
        if not FILTER_KEY.match(key):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid filter parameter '{key}'.",
            )
        filters[key] = value

    try:
        hits = await retriever.search(q, k=k, filters=filters)
    except (RetrieverUnavailableError, EmbeddingError) as error:
        raise HTTPException(status_code=503, detail=str(error)) from error

    return {
        "query": q,
        "k": k,
        "filters": filters,
        "total": len(hits),
        "results": [hit.public() for hit in hits],
    }
