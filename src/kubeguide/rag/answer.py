"""RAG v1: route the question, retrieve chunks, number them, generate, cite, check.

question -> router (docs / personal / off_topic)
         -> top-k chunks (from the retriever)
         -> too far from every chunk? refuse without calling the model
         -> numbered sources + the question -> the model
         -> citations [n] -> check them -> answer, or refuse
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from kubeguide.llm.classify import classify
from kubeguide.llm.gateway import LLMGateway, ProviderResult, StreamChunk, cost_inr
from kubeguide.rag.grounding import REFUSAL, Report, check
from kubeguide.retrieval.retriever import Retriever
from kubeguide.retrieval.vector import Hit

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


def number_sources(hits: list[Hit], chars: int = 2400) -> str:
    """Format retrieved chunks as numbered `<source id="n" ...>` XML-like blocks."""
    blocks = []
    for number, hit in enumerate(hits, start=1):
        section = " > ".join(hit.headings)
        head = (
            f'<source id="{number}" document="{hit.document}" '
            f'page="{hit.page_no}" section="{section}">'
        )
        blocks.append(f"{head}\n{hit.text[:chars]}\n</source>")
    return "\n".join(blocks)


def build_messages(prompt: str, question: str, hits: list[Hit]) -> list[dict[str, str]]:
    """Build system + user messages treating numbered sources and question as data."""
    user = f"<sources>\n{number_sources(hits)}\n</sources>\n\n<question>\n{question}\n</question>"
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

    async def prepare(
        self,
        question: str,
        filters: dict[str, str] | None = None,
    ) -> Answer | tuple[list[Hit], list[dict[str, str]]]:
        """Run pre-generation refusal gates (router + retrieval threshold) and build messages."""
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
        return hits, build_messages(self.config.prompt, question, hits)

    def finish(
        self,
        question: str,
        hits: list[Hit],
        text: str,
        result: ProviderResult | StreamChunk | None,
    ) -> Answer:
        """Run post-generation grounding checks and withhold ungrounded answers."""
        sources = {number: hit.text for number, hit in enumerate(hits, start=1)}
        report = check(text, sources)
        usd_inr = float(getattr(self.gateway, "usd_inr", 95.0))
        answer = Answer(
            question=question,
            answer=text.strip(),
            refused=report.refused,
            reason="not_in_sources" if report.refused else "",
            citations=citations(report, hits),
            hits=hits,
            grounding=report.summary(),
            llm=llm_summary(result, usd_inr=usd_inr),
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
        ready = await self.prepare(question, filters)
        if isinstance(ready, Answer):
            return ready
        hits, messages = ready
        result = await self.gateway.generate(
            messages,
            request_id=request_id,
            purpose="answer",
            prompt_version=self.config.version,
        )
        return self.finish(question, hits, result.text, result)

    async def stream(
        self,
        question: str,
        filters: dict[str, str] | None = None,
        *,
        request_id: str | None = None,
    ) -> AsyncIterator[str | Answer]:
        """Yield incremental text deltas followed by the final checked `Answer`."""
        ready = await self.prepare(question, filters)
        if isinstance(ready, Answer):
            yield ready
            return
        hits, messages = ready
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
        yield self.finish(question, hits, "".join(parts), result)
