"""Load `eval/retrieval_set.jsonl` and score ranked retrieval results with hit@k and MRR."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Case:
    """One retrieval evaluation question paired with expected document/page targets."""

    q: str
    expect: list[dict[str, Any]]

    @property
    def answerable(self) -> bool:
        return bool(self.expect)


def load_cases(path: Path = Path("eval/retrieval_set.jsonl")) -> list[Case]:
    """Load retrieval cases from JSONL, skipping unfilled lines containing `TODO`."""
    cases: list[Case] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or "TODO" in stripped:
            continue
        raw = json.loads(stripped)
        cases.append(Case(q=str(raw["q"]), expect=list(raw.get("expect") or [])))
    return cases


def matches_expectation(row: dict[str, Any], expected: dict[str, Any]) -> bool:
    """Return True when `row` matches document needle and optional page range."""
    needle = str(expected.get("doc") or "").strip().lower()
    if not needle:
        return False
    haystack = " ".join(str(row.get(field) or "") for field in ("document", "url", "path")).lower()
    if needle not in haystack:
        return False

    target_page = expected.get("page")
    if target_page is not None:
        page_no = int(row.get("page_no") or 0)
        page_end = int(row.get("page_end") or page_no)
        if not (page_no <= int(target_page) <= page_end):
            return False
    return True


def first_hit(case: Case, results: list[dict[str, Any]]) -> int | None:
    """Return 1-based rank of the first matching chunk in `results`, or None."""
    if not case.answerable:
        return None
    for idx, row in enumerate(results, start=1):
        if any(matches_expectation(row, exp) for exp in case.expect):
            return idx
    return None


def summarise(ranks: list[int | None], k: int = 5) -> dict[str, float]:
    """Compute hit@k and Mean Reciprocal Rank (MRR) over answerable question ranks."""
    if not ranks:
        return {"hit": 0.0, "mrr": 0.0}
    hits = sum(1 for rank in ranks if rank is not None and rank <= k)
    reciprocals = sum((1.0 / rank) for rank in ranks if rank is not None)
    return {
        "hit": hits / len(ranks),
        "mrr": reciprocals / len(ranks),
    }
