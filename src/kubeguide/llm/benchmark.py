"""Offline 30-scenario Kubernetes troubleshooting retrieval readiness evaluator."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kubeguide.ingest.parse import ParseError, parse_file

_STOPWORDS = frozenset(
    {
        "how",
        "do",
        "does",
        "did",
        "i",
        "the",
        "a",
        "an",
        "in",
        "on",
        "to",
        "for",
        "of",
        "and",
        "or",
        "with",
        "why",
        "what",
        "when",
        "where",
        "is",
        "are",
        "was",
        "were",
        "due",
        "from",
        "can",
        "after",
        "without",
        "into",
        "kubernetes",
        "cluster",
        "pod",
        "pods",
        "container",
        "containers",
    }
)


def _split_camel(token: str) -> list[str]:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token).split()


def _stem(tok: str) -> str:
    if len(tok) > 4 and tok.endswith("ies"):
        return tok[:-3] + "y"
    if len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def _tokenize_list(text: str) -> list[str]:
    raw_tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", text)
    out: list[str] = []
    for raw in raw_tokens:
        for camel_part in _split_camel(raw):
            lowered = camel_part.lower()
            parts = [lowered, *re.split(r"[._-]+", lowered)]
            for part in parts:
                if len(part) >= 2 and part not in _STOPWORDS:
                    out.append(_stem(part))
    return out


def _tokenize(text: str) -> set[str]:
    return set(_tokenize_list(text))


@dataclass
class CorpusEntry:
    path: str
    title: str
    snippet: str
    stem_name: str
    path_tokens: set[str]
    title_tokens: set[str]
    body_counts: Counter[str]
    url: str


@dataclass
class ScenarioResult:
    scenario_id: str
    question: str
    top_matches: list[str]
    expected_docs: list[str]
    top1_hit: bool
    top2_hit: bool
    version_aware: bool
    k8s_versions: list[str] = field(default_factory=list)
    root_cause: str = ""
    recommendation: str = ""


def load_scenarios(path: Path) -> list[dict[str, Any]]:
    """Load JSONL troubleshooting benchmark scenarios."""
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if text:
            rows.append(json.loads(text))
    return rows


def load_local_corpus(
    manifest_path: Path = Path("data/manifest.jsonl"),
    *,
    root: Path = Path("."),
) -> list[CorpusEntry]:
    """Index local manifest documents deterministically without database or LLM calls."""
    entries: list[CorpusEntry] = []
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        text = line.strip()
        if not text:
            continue
        rec = json.loads(text)
        rel = str(rec.get("path") or "")
        file_path = root / rel
        if not rel or not file_path.is_file():
            continue
        try:
            parsed = parse_file(file_path)
            body = "\n".join(page.text for page in parsed.pages)
            title = parsed.title or str(rec.get("title") or rel)
        except ParseError:
            continue
        entries.append(
            CorpusEntry(
                path=rel,
                title=title,
                snippet=body[:300],
                stem_name=re.sub(r"[^a-z0-9]", "", file_path.stem.lower()),
                path_tokens=_tokenize(rel),
                title_tokens=_tokenize(title),
                body_counts=Counter(_tokenize_list(body[:12000])),
                url=str(rec.get("url") or ""),
            )
        )
    return entries


def rank_corpus_for_scenario(
    scenario: dict[str, Any],
    corpus: list[CorpusEntry],
    *,
    top_k: int = 3,
    idf: dict[str, float] | None = None,
) -> list[str]:
    """Score corpus documents using IDF-weighted path, title, body, and K8s metadata terms."""
    question = str(scenario.get("question") or "")
    kinds = list(scenario.get("object_kinds") or [])
    errors = list(scenario.get("error_codes") or [])
    versions = [str(v).lower() for v in (scenario.get("k8s_versions") or [])]

    q_tokens = _tokenize(f"{question} {' '.join(errors)} {' '.join(versions)}")
    kind_tokens = _tokenize(" ".join(kinds))
    doc_count = max(1, len(corpus))
    if idf is None:
        df: Counter[str] = Counter()
        for doc in corpus:
            for tok in doc.path_tokens | doc.title_tokens | set(doc.body_counts.keys()):
                df[tok] += 1
        idf = {tok: math.log((doc_count + 1) / (df[tok] + 1)) + 1.0 for tok in df}

    scored: list[tuple[float, str]] = []
    raw_kind_slugs = [re.sub(r"[^a-z0-9]", "", str(k).lower()) for k in kinds if str(k) != "pod"]
    for doc in corpus:
        score = 0.0
        for tok in q_tokens | kind_tokens:
            w = idf.get(tok, 1.0)
            if tok in doc.path_tokens:
                score += 4.5 * w
            if tok in doc.title_tokens:
                score += 3.5 * w
            tf = doc.body_counts.get(tok, 0)
            if tf:
                score += (1.0 + math.log(1 + tf)) * w
        if raw_kind_slugs and any(k in doc.stem_name for k in raw_kind_slugs):
            score += 6.0
        if versions and any(v in doc.body_counts or v in doc.title_tokens for v in versions):
            score += 3.0
        scored.append((score, doc.path))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in scored[:top_k]]


def evaluate_scenarios(
    scenarios: list[dict[str, Any]],
    corpus: list[CorpusEntry],
) -> dict[str, Any]:
    """Run all benchmark scenarios and compute Top-1 and Top-2 citation readiness metrics."""
    doc_count = max(1, len(corpus))
    df: Counter[str] = Counter()
    for doc in corpus:
        for tok in doc.path_tokens | doc.title_tokens | set(doc.body_counts.keys()):
            df[tok] += 1
    idf = {tok: math.log((doc_count + 1) / (df[tok] + 1)) + 1.0 for tok in df}

    results: list[ScenarioResult] = []
    top1_hits = 0
    top2_hits = 0
    version_scenarios = 0
    version_hits = 0

    for sc in scenarios:
        expected = list(sc.get("expected_docs") or [])
        ranked = rank_corpus_for_scenario(sc, corpus, top_k=2, idf=idf)
        top1 = bool(ranked and ranked[0] in expected)
        top2 = any(candidate in expected for candidate in ranked[:2])
        if top1:
            top1_hits += 1
        if top2:
            top2_hits += 1

        versions = list(sc.get("k8s_versions") or [])
        version_aware = True
        if versions:
            version_scenarios += 1
            version_aware = top2
            if version_aware:
                version_hits += 1

        results.append(
            ScenarioResult(
                scenario_id=str(sc.get("id") or ""),
                question=str(sc.get("question") or ""),
                top_matches=ranked,
                expected_docs=expected,
                top1_hit=top1,
                top2_hit=top2,
                version_aware=version_aware,
                k8s_versions=versions,
                root_cause=str(sc.get("root_cause") or ""),
                recommendation=str(sc.get("recommendation") or ""),
            )
        )

    total = len(scenarios)
    return {
        "total_scenarios": total,
        "indexed_corpus_docs": len(corpus),
        "top1_hits": top1_hits,
        "top1_accuracy": round(top1_hits / total, 4) if total else 0.0,
        "top2_hits": top2_hits,
        "top2_accuracy": round(top2_hits / total, 4) if total else 0.0,
        "version_scenarios": version_scenarios,
        "version_top2_hits": version_hits,
        "results": results,
    }
