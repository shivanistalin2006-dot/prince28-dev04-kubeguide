"""RAG v1: route the question, retrieve chunks, number them, generate, cite, check.

question -> router (docs / personal / off_topic)
         -> top-k chunks (from the retriever)
         -> too far from every chunk? refuse without calling the model
         -> numbered sources + the question -> the model
         -> citations [n] -> check them -> answer, or refuse
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from typing import Any

from kubeguide.ingest.chunk import CHARS, PARENT_TOKENS
from kubeguide.ingest.chunk import tokens as estimate_tokens
from kubeguide.llm.classify import classify
from kubeguide.llm.gateway import LLMGateway, ProviderResult, StreamChunk, cost_inr
from kubeguide.rag.grounding import REFUSAL, Report, check
from kubeguide.retrieval.retriever import Retriever
from kubeguide.retrieval.vector import Hit

_UNTRUSTED_TAGS = re.compile(r"(</?(?:sources?|question)\b[^>]*>)", re.IGNORECASE)

REASONS: dict[str, str] = {
    "personal": "This needs live or personal information, which no document contains.",
    "off_topic": "This question is outside what my documents cover.",
    "no_match": "No passage in my documents is close enough to this question.",
    "not_in_sources": "The passages found don't contain the answer.",
    "ungrounded": "The draft answer was not supported by its sources, so it was withheld.",
}


@dataclass
class AskConfig:
    """Runtime settings for one `Answerer` execution."""

    prompt: str
    version: str  # e.g. answer_v1: logged with every call
    k: int = 5
    min_score: float = 0.65  # below this similarity, no chunk is about the question
    router: tuple[str, str] | None = None  # (prompt text, version) of the classifier
    expand_parents: bool = True
    max_context_tokens: int = 2400
    max_source_chars: int = PARENT_TOKENS * CHARS


@dataclass
class Answer:
    """Complete grounded answer or structured refusal returned by `POST /v1/ask`."""

    question: str
    answer: str
    refused: bool
    reason: str = ""  # one of REASONS, when refused
    citations: list[dict[str, Any]] = field(default_factory=list)
    hits: list[Hit] = field(default_factory=list)
    route: str = "docs"
    grounding: dict[str, Any] = field(default_factory=dict)
    llm: dict[str, Any] = field(default_factory=dict)  # provider, tokens, cost_inr
    parents_expanded: int = 0
    context_tokens: int = 0

    def public(self) -> dict[str, Any]:
        """Serialize public API payload matching D14 `POST /v1/ask` schema."""
        return {
            "question": self.question,
            "answer": self.answer,
            "refused": self.refused,
            "reason": REASONS.get(self.reason, ""),
            "citations": self.citations,
            "route": self.route,
            "grounding": self.grounding,
            "llm": self.llm,
        }


def _sanitize_untrusted(text: str) -> str:
    """Neutralize prompt delimiter tags inside untrusted document text or user questions."""
    return _UNTRUSTED_TAGS.sub(
        lambda m: m.group(1).replace("<", "&lt;").replace(">", "&gt;"),
        text,
    )


def _sanitize_attr(value: str) -> str:
    """Escape XML attribute delimiter characters in source headers."""
    return (
        value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    )


def expand_parent_context(
    hits: list[Hit],
    parent_texts: dict[int, str],
    *,
    max_context_tokens: int = 2400,
    max_source_chars: int = PARENT_TOKENS * CHARS,
) -> tuple[list[Hit], int, int]:
    """Expand child hits with unique parent section context within token limits."""
    if not hits:
        return [], 0, 0
    clipped_children = [hit.text[:max_source_chars] for hit in hits]
    used_tokens = sum(estimate_tokens(body) for body in clipped_children)
    seen_parents: set[int] = set()
    expanded_hits: list[Hit] = []
    expanded_count = 0

    for hit, child_body in zip(hits, clipped_children, strict=True):
        parent_id = hit.parent_id
        raw_parent = parent_texts.get(parent_id) if parent_id is not None else None
        if (
            parent_id is None
            or parent_id in seen_parents
            or not raw_parent
            or not raw_parent.strip()
        ):
            expanded_hits.append(hit)
            continue

        candidate = raw_parent.strip()[:max_source_chars]
        if len(candidate) <= len(child_body.strip()):
            expanded_hits.append(hit)
            continue

        extra_tokens = max(0, estimate_tokens(candidate) - estimate_tokens(child_body))
        if used_tokens + extra_tokens > max_context_tokens:
            expanded_hits.append(hit)
            continue

        seen_parents.add(parent_id)
        used_tokens += extra_tokens
        expanded_count += 1
        expanded_hits.append(replace(hit, text=candidate))

    return expanded_hits, expanded_count, used_tokens


def number_sources(hits: list[Hit], chars: int = 2400) -> str:
    """Format retrieved chunks as numbered `<source id="n" ...>` XML-like blocks."""
    blocks = []
    for number, hit in enumerate(hits, start=1):
        section = _sanitize_attr(" > ".join(hit.headings))
        doc_name = _sanitize_attr(hit.document)
        head = (
            f'<source id="{number}" document="{doc_name}" page="{hit.page_no}" section="{section}">'
        )
        body = _sanitize_untrusted(hit.text[:chars])
        blocks.append(f"{head}\n{body}\n</source>")
    return "\n".join(blocks)


def build_messages(
    prompt: str,
    question: str,
    hits: list[Hit],
    *,
    source_chars: int = PARENT_TOKENS * CHARS,
) -> list[dict[str, str]]:
    """Build system + user messages treating numbered sources and question as data."""
    safe_question = _sanitize_untrusted(question)
    user = (
        f"<sources>\n{number_sources(hits, chars=source_chars)}\n</sources>\n\n"
        f"<question>\n{safe_question}\n</question>"
    )
    return [{"role": "system", "content": prompt}, {"role": "user", "content": user}]


def citations(report: Report, hits: list[Hit]) -> list[dict[str, Any]]:
    """Map every valid first-use `[n]` marker in `report` back to hit citation fields."""
    out = []
    for number in report.cited:
        hit = hits[number - 1].public(snippet=240)
        out.append(
            {
                "source": number,
                **{k: hit[k] for k in ("document", "url", "page")},
                "section": " > ".join(hit["headings"]),
                "snippet": hit["snippet"],
            }
        )
    return out


def llm_summary(
    result: ProviderResult | StreamChunk | None,
    usd_inr: float = 95.0,
) -> dict[str, Any]:
    """Extract token, latency, provider, and INR cost fields from gateway results."""
    if result is None:
        return {}
    keys = ("provider", "model", "tokens_in", "tokens_out", "latency_ms")
    summary = {key: getattr(result, key) for key in keys}
    inr = getattr(result, "cost_inr", None)
    if inr is None:
        inr = cost_inr(result.model, result.tokens_in, result.tokens_out, usd_inr)
    summary["cost_inr"] = inr
    return summary


class Answerer:
    """Grounded RAG pipeline: route -> retrieve -> similarity gate -> generate -> check."""

    def __init__(
        self,
        gateway: LLMGateway,
        retriever: Retriever,
        config: AskConfig,
    ) -> None:
        self.gateway = gateway
        self.retriever = retriever
        self.config = config

    async def route(self, question: str) -> str:
        """Classify `question` into `docs`, `personal`, or `off_topic` if router enabled."""
        if not self.config.router:
            return "docs"
        prompt, version = self.config.router
        label, _ = await classify(self.gateway, prompt, version, question)
        return label if label in REASONS else "docs"

    async def _expand_hits(self, hits: list[Hit]) -> tuple[list[Hit], int, int]:
        """Fetch needed parent chunk texts once and expand hits respecting token budget."""
        parent_ids = list(
            dict.fromkeys(int(hit.parent_id) for hit in hits if hit.parent_id is not None)
        )
        parent_map: dict[int, str] = {}
        if self.config.expand_parents and parent_ids:
            fetcher = getattr(self.retriever, "parent_texts", None)
            if callable(fetcher):
                parent_map = await fetcher(parent_ids)
        return expand_parent_context(
            hits,
            parent_map,
            max_context_tokens=self.config.max_context_tokens,
            max_source_chars=self.config.max_source_chars,
        )

    async def _prepare_context(
        self,
        question: str,
        filters: dict[str, str] | None = None,
    ) -> Answer | tuple[list[Hit], list[Hit], list[dict[str, str]], int, int]:
        route = await self.route(question)
        if route != "docs":
            return Answer(
                question=question, answer=REFUSAL, refused=True, reason=route, route=route
            )

        hits = await self.retriever.search(question, k=self.config.k, filters=filters)
        if not hits or max(hit.score for hit in hits) < self.config.min_score:
            return Answer(
                question=question,
                answer=REFUSAL,
                refused=True,
                reason="no_match",
                hits=hits,
            )

        context_hits, expanded_count, ctx_tokens = await self._expand_hits(hits)
        messages = build_messages(
            self.config.prompt,
            question,
            context_hits,
            source_chars=self.config.max_source_chars,
        )
        return hits, context_hits, messages, expanded_count, ctx_tokens

    async def prepare(
        self,
        question: str,
        filters: dict[str, str] | None = None,
    ) -> Answer | tuple[list[Hit], list[dict[str, str]]]:
        """Run pre-generation refusal gates (router + retrieval threshold) and build messages."""
        ready = await self._prepare_context(question, filters)
        if isinstance(ready, Answer):
            return ready
        _child_hits, context_hits, messages, _expanded, _tokens = ready
        return context_hits, messages

    def finish(
        self,
        question: str,
        hits: list[Hit],
        text: str,
        result: ProviderResult | StreamChunk | None,
        *,
        context_hits: list[Hit] | None = None,
        parents_expanded: int = 0,
        context_tokens: int = 0,
    ) -> Answer:
        """Run post-generation grounding checks and withhold ungrounded answers."""
        check_hits = context_hits if context_hits is not None else hits
        sources = {
            number: hit.text[: self.config.max_source_chars]
            for number, hit in enumerate(check_hits, start=1)
        }
        report = check(text, sources)
        usd_inr = float(getattr(self.gateway, "usd_inr", 95.0))
        resolved_tokens = context_tokens or sum(
            estimate_tokens(hit.text[: self.config.max_source_chars]) for hit in check_hits
        )
        answer = Answer(
            question=question,
            answer=text.strip(),
            refused=report.refused,
            reason="not_in_sources" if report.refused else "",
            citations=citations(report, hits),
            hits=hits,
            grounding=report.summary(),
            llm=llm_summary(result, usd_inr=usd_inr),
            parents_expanded=parents_expanded,
            context_tokens=resolved_tokens,
        )
        if not report.grounded:
            answer.answer = REFUSAL
            answer.refused = True
            answer.reason = "ungrounded"
            answer.citations = []
        return answer

    async def ask(
        self,
        question: str,
        filters: dict[str, str] | None = None,
        *,
        request_id: str | None = None,
    ) -> Answer:
        """Generate a complete grounded answer or refusal for `question`."""
        ready = await self._prepare_context(question, filters)
        if isinstance(ready, Answer):
            return ready
        hits, context_hits, messages, expanded_count, ctx_tokens = ready
        result = await self.gateway.generate(
            messages,
            request_id=request_id,
            purpose="answer",
            prompt_version=self.config.version,
        )
        return self.finish(
            question,
            hits,
            result.text,
            result,
            context_hits=context_hits,
            parents_expanded=expanded_count,
            context_tokens=ctx_tokens,
        )

    async def stream(
        self,
        question: str,
        filters: dict[str, str] | None = None,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str | Answer]:
        """Yield incremental text deltas followed by the final checked `Answer`."""
        ready = await self._prepare_context(question, filters)
        if isinstance(ready, Answer):
            yield ready
            return
        hits, context_hits, messages, expanded_count, ctx_tokens = ready
        parts: list[str] = []
        result: StreamChunk | None = None
        req_id = request_id or uuid.uuid4().hex
        chunk_stream = self.gateway.stream(
            messages,
            request_id=req_id,
            purpose="answer",
            prompt_version=self.config.version,
        )
        async for chunk in chunk_stream:
            if chunk.delta:
                parts.append(chunk.delta)
                yield chunk.delta
            if chunk.done:
                result = chunk
        yield self.finish(
            question,
            hits,
            "".join(parts),
            result,
            context_hits=context_hits,
            parents_expanded=expanded_count,
            context_tokens=ctx_tokens,
        )
