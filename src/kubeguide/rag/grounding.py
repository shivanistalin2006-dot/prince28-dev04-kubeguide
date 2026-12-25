"""Does the answer stay inside its sources? A cheap check that runs on every answer.

For each sentence: which source numbers does it cite, do those sources exist, and do most of
the sentence's important words appear in at least one of them? No model is called: this is word
overlap, so it catches invented citations and drifting sentences, not every subtle error.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

REFUSAL = "I don't know based on my documents."
CITE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")
LIST_PREFIX = re.compile(r"(?m)^\s*(?:\d+[.)]|[-*+])\s+")
STOP = set(
    re.findall(
        r"\S+",
        """a an the is are was were be been being do does did how what when where why who which
        i you he she it we they my your our their me him her us them this that these those
        in on for with and or but not no it's its can could should would will shall may might
        from by as at about into than then so if also only just very more most such each
        has have had use using used get gets got one two any all each other some""",
    )
)


def words(text: str) -> set[str]:
    """Lowercase content words, with a light stem (parameters -> parameter)."""
    found: set[str] = set()
    for word in re.findall(r"[a-z0-9_]+", text.lower()):
        if word in STOP or len(word) < 3:
            continue
        found.add(word[:-1] if word.endswith("s") and len(word) > 4 else word)
    return found


def is_refusal(answer: str) -> bool:
    """Return True when `answer` matches KubeGuide's explicit refusal phrasing."""
    lowered = answer.lower()
    return "i don't know" in lowered or "i do not know" in lowered


@dataclass
class Claim:
    """Grounding verdict for one sentence in a generated answer."""

    sentence: str
    cited: list[int]
    supported: bool
    support: float  # share of the sentence's words found in its best cited source


@dataclass
class Report:
    """Sentence-level grounding report across a full answer."""

    claims: list[Claim] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)  # cited numbers that are not in sources
    refused: bool = False

    @property
    def cited(self) -> list[int]:
        """Every valid source number the answer uses, in first-use order."""
        seen: list[int] = []
        for claim in self.claims:
            seen += [n for n in claim.cited if n not in seen and n not in self.unknown]
        return seen

    @property
    def grounded(self) -> bool:
        """A refusal is grounded. Otherwise every non-empty claim must cite a supported source."""
        if self.refused:
            return True
        return (
            bool(self.claims)
            and not self.unknown
            and all(claim.cited and claim.supported for claim in self.claims)
        )

    def summary(self) -> dict[str, Any]:
        """Return compact JSON-safe summary suitable for API responses."""
        return {
            "grounded": self.grounded,
            "sentences": len(self.claims),
            "uncited": sum(not claim.cited for claim in self.claims),
            "unsupported": [c.sentence[:120] for c in self.claims if c.cited and not c.supported],
            "unknown_sources": self.unknown,
        }


def check(answer: str, sources: dict[int, str], threshold: float = 0.5) -> Report:
    """Split `answer` into sentences and test every citation against the sources it names."""
    report = Report(refused=is_refusal(answer))
    if report.refused:
        return report

    source_words = {number: words(text) for number, text in sources.items()}
    cleaned = LIST_PREFIX.sub("", answer.strip())
    for sentence in (s.strip() for s in SENTENCE.split(cleaned)):
        if not sentence:
            continue
        cited = [int(n) for group in CITE.findall(sentence) for n in re.split(r"\s*,\s*", group)]
        report.unknown += [n for n in cited if n not in sources and n not in report.unknown]
        mine = words(CITE.sub(" ", sentence))
        if not cited or not mine:
            report.claims.append(Claim(sentence, cited, False, 0.0))
            continue
        support = max(
            (len(mine & source_words[n]) / len(mine) for n in cited if n in source_words),
            default=0.0,
        )
        report.claims.append(Claim(sentence, cited, support >= threshold, round(support, 2)))
    return report
