"""Unit tests for fixed and structure-aware document chunking."""

from __future__ import annotations

import hashlib

import pytest

from kubeguide.ingest.chunk import (
    MIN_TOKENS,
    PARENT_TOKENS,
    Piece,
    chunk_pages,
    heading_marks,
    split_blocks,
    to_blocks,
    tokens,
)


def test_tokens_estimate_has_minimum_of_one():
    assert tokens("") == 1
    assert tokens("a" * 400) == 100


def test_piece_tokens_and_sha256_properties():
    piece = Piece(ordinal=0, kind="text", text="hello world", page_no=1, page_end=1)
    assert piece.tokens == tokens("hello world")
    assert piece.sha256 == hashlib.sha256(b"hello world").hexdigest()


def test_unknown_strategy_raises_value_error():
    with pytest.raises(ValueError, match="unknown strategy"):
        chunk_pages([(1, "Hello Kubernetes", [])], strategy="magic")


def test_empty_pages_returns_empty_list_for_both_strategies():
    assert chunk_pages([], strategy="fixed") == []
    assert chunk_pages([], strategy="structure") == []


def test_fixed_overlap_validation():
    with pytest.raises(ValueError, match="overlap must be smaller"):
        chunk_pages([(1, "Hello", [])], strategy="fixed", max_tokens=50, overlap=50)


def test_fixed_strategy_windows_overlap_and_track_page_ranges():
    p1 = " ".join(["pod"] * 120)
    p2 = " ".join(["service"] * 120)
    pieces = chunk_pages(
        [(1, p1, ["Workloads"]), (2, p2, ["Networking"])],
        strategy="fixed",
        max_tokens=100,
        overlap=20,
    )
    assert len(pieces) >= 3
    assert all(piece.kind == "text" for piece in pieces)
    assert pieces[0].page_no == 1
    assert pieces[-1].page_end == 2
    assert all(piece.tokens <= 110 for piece in pieces)


def test_fixed_strategy_tracks_heading_section_paths():
    text = "# Networking\n\nServices route traffic.\n\n## Ingress\n\nIngress exposes HTTP routes."
    joined, page_starts, marks, paths = heading_marks([(1, text, [])])
    assert joined == text
    assert page_starts == [0]
    assert len(marks) == 3
    assert paths[-1] == ["Networking", "Ingress"]


def test_split_blocks_ignores_hash_comments_inside_code_blocks():
    text = (
        "# Deployment\n\n"
        "```bash\n"
        "# this comment inside code is NOT a heading\n"
        "kubectl apply -f deploy.yaml\n"
        "```\n\n"
        "After the code block."
    )
    parts, in_code = split_blocks(text)
    assert in_code is False
    kinds = [k for k, _ in parts]
    assert kinds == ["heading", "code", "text"]


def test_structure_keeps_code_blocks_whole_up_to_three_times_limit():
    code_lines = "\n".join(f"echo 'line {i:03d} kubectl get pods'" for i in range(45))
    text = f"# Troubleshoot\n\nRun this diagnostic script:\n\n```bash\n{code_lines}\n```"
    pieces = chunk_pages([(1, text, [])], strategy="structure", max_tokens=200)
    code_pieces = [p for p in pieces if p.kind == "code"]
    assert len(code_pieces) == 1
    assert code_pieces[0].text.startswith("```bash")
    assert code_pieces[0].text.endswith("```")
    assert 200 < code_pieces[0].tokens <= 600


def test_structure_keeps_tables_whole_and_repeats_header_when_huge():
    small_table = "| Flag | Default |\n|---|---|\n| `--replicas` | `1` |\n| `--port` | `80` |"
    pieces_small = chunk_pages([(1, small_table, ["CLI"])], strategy="structure", max_tokens=50)
    assert len(pieces_small) == 1
    assert pieces_small[0].kind == "table"
    assert "--replicas" in pieces_small[0].text and "--port" in pieces_small[0].text

    # Build a huge table > 3 * max_tokens to force clean row split with repeated Markdown header
    header = "| Pod Name | Status | Restarts | Node Name |\n| --- | --- | --- | --- |"
    rows = "\n".join(
        f"| payments-worker-{i:03d} | CrashLoopBackOff | {i} | chennai-node-{i % 5} |"
        for i in range(25)
    )
    huge_table = f"{header}\n{rows}"
    pieces_huge = chunk_pages([(2, huge_table, ["Events"])], strategy="structure", max_tokens=80)
    table_chunks = [p for p in pieces_huge if p.kind == "table"]
    assert len(table_chunks) >= 2
    assert all(c.text.startswith("| Pod Name | Status") for c in table_chunks)


def test_structure_splits_long_lists_on_item_boundaries():
    items = "\n".join(
        f"- Step {i}: check pod events and container exit status code" for i in range(16)
    )
    pieces = chunk_pages([(1, items, ["Runbook"])], strategy="structure", max_tokens=60)
    list_chunks = [p for p in pieces if p.kind == "list"]
    assert len(list_chunks) >= 2
    assert all("- Step " in c.text for c in list_chunks)


def test_structure_splits_long_paragraphs_on_sentence_boundaries():
    sentences = " ".join(
        f"Sentence number {i} explains how kubelet restarts failing containers." for i in range(15)
    )
    pieces = chunk_pages([(3, sentences, ["Lifecycle"])], strategy="structure", max_tokens=60)
    children = [p for p in pieces if p.kind != "parent"]
    assert len(children) >= 2
    assert all(c.text.endswith(".") for c in children[:-1])


def test_structure_merges_tiny_scrap_into_neighbour():
    intro = (
        "Pods are the smallest deployable units of computing that you can create in Kubernetes. "
        * 3
    )
    scrap = "See docs."
    text = f"# Pods\n\n{intro}\n\n{scrap}"
    assert tokens(scrap) < MIN_TOKENS
    pieces = chunk_pages([(1, text, [])], strategy="structure", max_tokens=200)
    assert len(pieces) == 1
    assert "See docs." in pieces[0].text


def test_structure_attaches_headings_and_updates_section_path():
    text = "# Concepts\n\n## Probes\n\nStartup probes wait for slow containers."
    blocks = to_blocks([(1, text, [])])
    assert len(blocks) == 1
    assert blocks[0].headings == ["Concepts", "Probes"]
    assert blocks[0].text.startswith("# Concepts\n\n## Probes")


def test_structure_creates_parent_chunk_for_multi_chunk_section_only():
    para_a = "First paragraph explaining CrashLoopBackOff container restart policy. " * 12
    para_b = "Second paragraph explaining ImagePullBackOff secret troubleshooting steps. " * 12
    text = f"## Debugging\n\n{para_a}\n\n{para_b}"
    assert tokens(para_a) + tokens(para_b) <= PARENT_TOKENS

    pieces = chunk_pages([(4, text, ["Tasks"])], strategy="structure", max_tokens=160)
    parents = [p for p in pieces if p.kind == "parent"]
    children = [p for p in pieces if p.kind != "parent"]
    assert len(parents) == 1
    assert len(children) >= 2
    assert all(c.parent == parents[0].ordinal for c in children)
    assert parents[0].headings == ["Tasks", "Debugging"]

    # Single-chunk section must not emit a redundant parent chunk
    single = chunk_pages(
        [(1, "## Short\n\nOne medium block.", ["Tasks"])], strategy="structure", max_tokens=200
    )
    assert [p.kind for p in single] == ["text"]
    assert single[0].parent is None


def test_structure_preserves_code_fence_across_page_break():
    p1 = "# Install\n\n```yaml\napiVersion: v1\nkind: Pod"
    p2 = "metadata:\n  name: demo\n```\n\n## Next\n\nPod manifest ready."
    b1, in_code = split_blocks(p1)
    assert in_code is True
    b2, in_code2 = split_blocks(p2, in_code=in_code)
    assert in_code2 is False
    assert [k for k, _ in b2] == ["code", "heading", "text"]

    pieces = chunk_pages([(1, p1, []), (2, p2, ["Install"])], strategy="structure", max_tokens=200)
    assert any(p.kind == "code" and "kind: Pod" in p.text and "metadata:" in p.text for p in pieces)
    assert any(p.kind == "text" and "Pod manifest ready." in p.text for p in pieces)
