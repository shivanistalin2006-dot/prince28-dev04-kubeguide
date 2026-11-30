"""Unit tests for scripts/parse_corpus.py argument parsing."""

from pathlib import Path

from scripts.parse_corpus import build_arg_parser


def test_build_arg_parser_defaults() -> None:
    parser = build_arg_parser()
    args = parser.parse_args([])
    assert args.limit is None
    assert args.retry_failed is False
    assert args.force is False
    assert args.ocr is None
    assert args.pdf_parser == "pymupdf"
    assert args.show_failures is False
    assert args.manifest == Path("data/manifest.jsonl")


def test_build_arg_parser_custom_flags() -> None:
    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--limit",
            "50",
            "--retry-failed",
            "--force",
            "--ocr",
            "fra",
            "--pdf-parser",
            "pypdf",
            "--show-failures",
            "--manifest",
            "data/custom_manifest.jsonl",
        ]
    )
    assert args.limit == 50
    assert args.retry_failed is True
    assert args.force is True
    assert args.ocr == "fra"
    assert args.pdf_parser == "pypdf"
    assert args.show_failures is True
    assert args.manifest == Path("data/custom_manifest.jsonl")


def test_select_entries_to_process_deduplicates_and_respects_retry_flags() -> None:
    from scripts.parse_corpus import select_entries_to_process

    entries = [
        {"path": "a.md", "sha256": "1" * 64},
        {"path": "a.md", "sha256": "1" * 64},  # duplicate path
        {"path": "b.md", "sha256": "2" * 64},  # already parsed
        {"path": "c.md", "sha256": "3" * 64},  # failed before
        {"path": "d.md", "sha256": "4" * 64},  # new
        {"path": "d_copy.md", "sha256": "4" * 64},  # duplicate content hash
    ]

    selected, stats = select_entries_to_process(
        entries,
        already_parsed={"b.md"},
        failed_records={"c.md"},
    )
    assert [e["path"] for e in selected] == ["a.md", "d.md"]
    assert stats["already_parsed"] == 1
    assert stats["failed_before"] == 1
    assert stats["duplicates_skipped"] == 2

    retried, _ = select_entries_to_process(
        entries,
        already_parsed={"b.md"},
        failed_records={"c.md"},
        retry_failed=True,
    )
    assert "c.md" in [e["path"] for e in retried]
