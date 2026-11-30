"""Cut a document's pages into chunks: the pieces that get embedded, searched and cited.

Two strategies with the same output, so they can be compared on the same documents:
- fixed: windows of N tokens with an overlap, cut wherever the count says.
- structure: follow the document, one section at a time; blocks are packed up to N tokens,
  a table or code block is never cut in the middle (unless it exceeds 3 * max_tokens).

Sizes are in tokens, estimated as characters / 4 (the same rule as Day 6 and Day 9).
"""

from __future__ import annotations

import bisect
import hashlib
import re
from dataclasses import dataclass, field
from itertools import groupby

from kubeguide.ingest.parse import FENCE, HEADING, heading_title

CHARS = 4  # characters per token, on average, for English text
PARENT_TOKENS = 1200  # a parent holds neighbouring chunks of one section, up to this size
MIN_TOKENS = 40  # below this a chunk rarely means anything on its own
BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
Pages = list[tuple[int, str, list[str]]]  # (page_no, text, section path the page starts in)


def tokens(text: str) -> int:
    """Estimate token count using ~4 characters per token."""
    return max(1, len(text) // CHARS)


@dataclass
class Block:
    """One unit of a page that belongs together: a paragraph, a table, a list, or code."""

    kind: str  # text, table, list, code
    text: str
    page_no: int
    headings: list[str]


@dataclass
class Piece:
    """A chunk before it is stored. `parent` is the ordinal of its parent chunk."""

    ordinal: int
    kind: str  # text, table, list, code, parent
    text: str
    page_no: int
    page_end: int
    headings: list[str] = field(default_factory=list)
    parent: int | None = None

    @property
    def tokens(self) -> int:
        return tokens(self.text)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


# ---------- strategy 1: fixed windows with overlap ----------


def heading_marks(pages: Pages) -> tuple[str, list[int], list[int], list[list[str]]]:
    """Join pages into one text and track where each page and section heading starts."""
    parts: list[str] = []
    page_starts: list[int] = []
    marks: list[int] = [0]
    paths: list[list[str]] = [list(pages[0][2]) if pages else []]
    offset, in_code = 0, False
    for _, text, start_path in pages:
        page_starts.append(offset)
        path = list(start_path)
        for line in text.splitlines(keepends=True):
            if FENCE.match(line):
                in_code = not in_code
            elif not in_code and (match := HEADING.match(line.rstrip("\n"))):
                path = path[: len(match.group(1)) - 1] + [heading_title(match.group(2))]
                marks.append(offset)
                paths.append(list(path))
            offset += len(line)
        parts.append(text)
        offset += 2  # the "\n\n" separator put between two pages
    return "\n\n".join(parts), page_starts, marks, paths


def chunk_fixed(pages: Pages, max_tokens: int = 400, overlap: int = 60) -> list[Piece]:
    """Cut text into fixed-size token windows with overlap, snapping to word spaces."""
    if overlap >= max_tokens:
        raise ValueError("overlap must be smaller than the chunk size")
    if not pages:
        return []
    text, page_starts, marks, paths = heading_marks(pages)
    numbers = [page_no for page_no, _, _ in pages]
    size, step = max_tokens * CHARS, (max_tokens - overlap) * CHARS
    pieces: list[Piece] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):  # don't cut inside a word: look back to last space
            space = text.rfind(" ", start + size * 3 // 4, end)
            end = space if space > 0 else end
        body = text[start:end].strip()
        if body:
            first = numbers[bisect.bisect_right(page_starts, start) - 1]
            last = numbers[bisect.bisect_right(page_starts, max(start, end - 1)) - 1]
            path = paths[bisect.bisect_right(marks, start) - 1]
            pieces.append(Piece(len(pieces), "text", body, first, last, list(path)))
        if end >= len(text):
            break
        start = max(start + 1, end - (size - step))
        space = text.find(" ", start, start + 40)  # start next chunk on a word boundary
        start = space + 1 if 0 < space < end else start
    return pieces


# ---------- strategy 2: structure-aware chunks with small-to-big parents ----------


def split_blocks(text: str, in_code: bool = False) -> tuple[list[tuple[str, str]], bool]:
    """Split one page into (kind, text) blocks: heading, code, table, list, or text."""
    out: list[tuple[str, str]] = []
    kind, lines = "code" if in_code else "", []
    just_opened_fence = False

    def flush() -> None:
        nonlocal kind, lines, just_opened_fence
        if lines and "\n".join(lines).strip():
            out.append((kind, "\n".join(lines).strip("\n")))
        kind, lines, just_opened_fence = "", [], False

    for line in text.splitlines():
        if kind == "code":
            lines.append(line)
            if FENCE.match(line) and not just_opened_fence:
                flush()
            else:
                just_opened_fence = False
        elif FENCE.match(line):
            flush()
            kind, lines, just_opened_fence = "code", [line], True
        elif HEADING.match(line):
            flush()
            out.append(("heading", line.strip()))
        elif not line.strip():
            flush()
        else:
            is_table = line.lstrip().startswith("|")
            new = "table" if is_table else "list" if BULLET.match(line) else "text"
            if kind == "list" and new == "text":
                new = "list"  # keep wrapped continuation lines inside the list block
            if kind and new != kind:
                flush()
            kind = new
            lines.append(line)
    still_in_code = kind == "code"
    flush()
    return out, still_in_code


def to_blocks(pages: Pages) -> list[Block]:
    """Convert pages into blocks annotated with page number and section heading path."""
    blocks: list[Block] = []
    in_code = False
    for page_no, text, start_path in pages:
        path, waiting = list(start_path), []  # headings wait for the following content block
        pieces, in_code = split_blocks(text, in_code)
        for kind, piece in pieces:
            if kind == "heading":
                match = HEADING.match(piece)
                if match:
                    path = path[: len(match.group(1)) - 1] + [heading_title(match.group(2))]
                waiting.append(piece)
                continue
            body = "\n\n".join([*waiting, piece])
            blocks.append(Block(kind, body, page_no, list(path)))
            waiting = []
        if waiting:
            # Preserve trailing section headings on pages without subsequent body text.
            blocks.append(Block("text", "\n\n".join(waiting), page_no, list(path)))
    return blocks


def split_long(text: str, max_tokens: int) -> list[str]:
    """Split an oversized paragraph on sentence boundaries, hard-splitting mega-sentences."""
    limit, parts, current = max_tokens * CHARS, [], ""
    for sentence in SENTENCE_END.split(text):
        sentence = sentence.strip()
        if not sentence:
            continue
        while len(sentence) > limit:  # single sentence longer than a chunk
            cut = sentence.rfind(" ", limit // 2, limit)
            cut = cut if cut > 0 else limit
            if current:
                parts.append(current)
                current = ""
            parts.append(sentence[:cut].strip())
            sentence = sentence[cut:].strip()
        if current and len(current) + 1 + len(sentence) > limit:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    return parts + ([current] if current else [])


def split_rows(block: Block, max_tokens: int) -> list[str]:
    """Split a long list, table, or oversized code block on line boundaries."""
    lines = block.text.split("\n")
    is_table = block.kind == "table" and len(lines) > 2
    head = lines[:2] if is_table else []
    rows = lines[2:] if head else lines
    parts, current = [], list(head)
    for row in rows:
        if len(current) > len(head) and tokens("\n".join([*current, row])) > max_tokens:
            parts.append("\n".join(current))
            current = list(head)
        current.append(row)
    return parts + (["\n".join(current)] if len(current) > len(head) else [])


def merge_tiny(
    units: list[tuple[str, str, int, int]],
    max_tokens: int,
) -> list[tuple[str, str, int, int]]:
    """Merge units under MIN_TOKENS with their predecessor when combined size fits max_tokens."""
    merged: list[tuple[str, str, int, int]] = []
    for unit in units:
        small = merged and min(tokens(unit[1]), tokens(merged[-1][1])) < MIN_TOKENS
        if small and tokens(merged[-1][1]) + tokens(unit[1]) <= max_tokens:
            last = merged.pop()
            kind = last[0] if last[0] == unit[0] else "text"
            unit = (kind, f"{last[1]}\n\n{unit[1]}", last[2], unit[3])
        merged.append(unit)
    return merged


def section_units(blocks: list[Block], max_tokens: int) -> list[tuple[str, str, int, int]]:
    """Pack blocks within one section into (kind, text, first_page, last_page) units."""
    units: list[tuple[str, str, int, int]] = []
    run: list[Block] = []

    def flush() -> None:
        if run:
            kinds = {block.kind for block in run}
            kind = kinds.pop() if len(kinds) == 1 else "text"
            units.append((kind, "\n\n".join(b.text for b in run), run[0].page_no, run[-1].page_no))
            run.clear()

    for block in blocks:
        size = tokens(block.text)
        if size > max_tokens:
            flush()
            if block.kind == "text":
                parts = split_long(block.text, max_tokens)
            elif block.kind == "list" or size > max_tokens * 3:
                parts = split_rows(block, max_tokens)
            else:  # keep tables and code blocks up to 3 * max_tokens whole
                parts = [block.text]
            units += [(block.kind, part, block.page_no, block.page_no) for part in parts]
            continue
        if run and sum(tokens(b.text) for b in run) + size > max_tokens:
            flush()
        run.append(block)
    flush()
    return merge_tiny(units, max_tokens)


def chunk_structure(pages: Pages, max_tokens: int = 400, overlap: int = 0) -> list[Piece]:
    """Chunk by section headings and structural blocks, linking child chunks to section parents."""
    del overlap  # unused by structure strategy
    if not pages:
        return []
    pieces: list[Piece] = []
    for path, group in groupby(to_blocks(pages), key=lambda block: tuple(block.headings)):
        units = section_units(list(group), max_tokens)
        families: list[list[tuple[str, str, int, int]]] = []
        family: list[tuple[str, str, int, int]] = []
        size = 0
        for unit in units:
            if family and size + tokens(unit[1]) > PARENT_TOKENS:
                families.append(family)
                family, size = [], 0
            family.append(unit)
            size += tokens(unit[1])
        families += [family] if family else []
        for family in families:
            parent: int | None = None
            if len(family) > 1:  # omit redundant parent when family has a single child chunk
                parent = len(pieces)
                text = "\n\n".join(unit[1] for unit in family)
                pieces.append(
                    Piece(
                        parent,
                        "parent",
                        text,
                        family[0][2],
                        family[-1][3],
                        list(path),
                    )
                )
            for kind, text, first, last in family:
                pieces.append(Piece(len(pieces), kind, text, first, last, list(path), parent))
    return pieces


STRATEGIES = {"fixed": chunk_fixed, "structure": chunk_structure}


def chunk_pages(
    pages: Pages,
    strategy: str = "structure",
    max_tokens: int = 400,
    overlap: int = 60,
) -> list[Piece]:
    """Chunk a document's pages using the selected strategy ('structure' or 'fixed')."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy {strategy!r}: use one of {sorted(STRATEGIES)}")
    return STRATEGIES[strategy](pages, max_tokens, overlap)
