"""Grounded Q&A endpoint (`POST /v1/ask`) returning cited answers or structured refusals."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from kubeguide.api.deps import get_answerer
from kubeguide.db.repository import FILTER_KEY
from kubeguide.ingest.embed import EmbeddingError
from kubeguide.llm.gateway import AllProvidersFailedError
from kubeguide.rag.answer import Answer, Answerer
from kubeguide.retrieval.retriever import RetrieverUnavailableError

router = APIRouter(prefix="/v1/ask", tags=["ask"])


class AskRequest(BaseModel):
    """Request body for grounded Kubernetes troubleshooting Q&A."""

    question: str = Field(
        ..., min_length=1, max_length=4000, description="Troubleshooting question"
    )
    stream: bool = Field(False, description="Stream answer deltas via SSE when true")
    filters: dict[str, str] | None = Field(
        default=None,
        description="Optional metadata filters applied during vector retrieval",
    )


def _validate_filters(raw_filters: dict[str, str] | None) -> dict[str, str] | None:
    if not raw_filters:
        return None
    for key in raw_filters:
        if not FILTER_KEY.match(key):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid filter parameter '{key}'.",
            )
    return dict(raw_filters)


@router.post(
    "",
    summary="Answer from indexed Kubernetes documents with page citations",
    description=(
        "Routes the question, retrieves matching chunks, enforces ASK_MIN_SCORE, generates a "
        "cited answer, and withholds ungrounded responses."
    ),
)
async def ask_question(
    req: AskRequest,
    request: Request,
    answerer: Annotated[Answerer, Depends(get_answerer)],
) -> Any:
    """Answer `req.question` from KubeGuide's indexed corpus or return a structured refusal."""
    question = req.question.strip()
    if not question:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Question cannot be empty.",
        )

    filters = _validate_filters(req.filters)
    request_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex

    if req.stream:
        gen = answerer.stream(question, filters=filters, request_id=request_id)
        try:
            first_item = await anext(gen)
        except (RetrieverUnavailableError, EmbeddingError) as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
        except AllProvidersFailedError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"All LLM providers are currently unavailable: {exc}",
            ) from exc

        async def event_stream() -> AsyncIterator[str]:
            if isinstance(first_item, Answer):
                yield f"event: done\ndata: {json.dumps(first_item.public())}\n\n"
                return
            yield f"data: {json.dumps({'delta': first_item})}\n\n"
            try:
                async for item in gen:
                    if isinstance(item, Answer):
                        yield f"event: done\ndata: {json.dumps(item.public())}\n\n"
                    else:
                        yield f"data: {json.dumps({'delta': item})}\n\n"
            except Exception as exc:  # noqa: BLE001
                yield f"event: error\ndata: {json.dumps({'detail': str(exc)})}\n\n"

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    try:
        answer = await answerer.ask(question, filters=filters, request_id=request_id)
    except (RetrieverUnavailableError, EmbeddingError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except AllProvidersFailedError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"All LLM providers are currently unavailable: {exc}",
        ) from exc

    return answer.public()
