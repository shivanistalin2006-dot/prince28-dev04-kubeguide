"""Unit tests for offline chunk quality evaluation and strategy comparison."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from kubeguide.ingest.chunk_eval import (
    compare_chunk_strategies,
    evaluate_strategy_on_corpus,
    format_chunk_eval_markdown,
    is_clean_sentence_boundary,
    load_local_parsed_corpus,
)
from scripts.eval_chunks import build_arg_parser


def _sample_docs():
    p1 = (
        "# Pod Lifecycle\n\n"
        "A Pod stays in CrashLoopBackOff when the container exits repeatedly. "
        "Inspect previous container logs with kubectl logs --previous "
        "to diagnose startup crashes.\n\n"
        "```bash\nkubectl describe pod demo\n```\n\n"
        "## Resource Limits\n\n"
        "Always configure memory requests and limits so containers avoid OOMKilled exit code 137. "
        "Set realistic startup probe thresholds for slow JVM or Go services. " * 8
    )
    p2 = (
        "## Verification\n\n"
        "| Check | Command | Expected |\n"
        "| --- | --- | --- |\n"
        "| Events | kubectl get events | Normal |\n"
        "| Logs | kubectl logs demo | Ready |\n\n"
        "Verify the endpoints list is populated before routing traffic."
    )
    return [
        ("docs/pod.md", [(1, p1, []), (2, p2, ["Pod Lifecycle"])]),
        ("docs/dup.md", [(1, p1, []), (2, p2, ["Pod Lifecycle"])]),
    ]


def test_is_clean_sentence_boundary_flags_mid_sentence_fragments():
    assert is_clean_sentence_boundary("A complete sentence ends cleanly.", "text") == (
        True,
        False,
        False,
    )
    assert is_clean_sentence_boundary("continues mid sentence cleanly.", "text") == (
        False,
        True,
        False,
    )
    assert is_clean_sentence_boundary("Starts cleanly without ending punctuation", "text") == (
        False,
        False,
        True,
    )
    assert is_clean_sentence_boundary("partial code\n", "code") == (True, False, False)


def test_evaluate_strategy_computes_deterministic_metrics_and_parent_integrity():
    docs = _sample_docs()
    s1 = evaluate_strategy_on_corpus(docs, "structure", max_tokens=120)
    s2 = evaluate_strategy_on_corpus(docs, "structure", max_tokens=120)
    assert s1 == s2
    assert s1.documents == 2
    assert s1.total_chunks > 0
    assert s1.parent_chunks > 0
    assert s1.invalid_parent_links == 0
    assert s1.empty_chunks == 0
    assert s1.duplicate_chunks > 0
    assert s1.min_tokens <= s1.median_tokens <= s1.max_tokens
    assert s1.input_pages == 4
    assert s1.covered_pages == 4
    assert s1.page_coverage == 1.0


def test_compare_chunk_strategies_structure_vs_fixed_and_markdown_report():
    docs = _sample_docs()
    report = compare_chunk_strategies(docs, max_tokens=120, overlap=20, skipped_documents=1)
    assert set(report["by_strategy"]) == {"structure", "fixed"}
    struct = report["by_strategy"]["structure"]
    fixed = report["by_strategy"]["fixed"]

    assert struct["parent_chunks"] > 0
    assert fixed["parent_chunks"] == 0
    assert struct["sentence_boundary_rate"] >= fixed["sentence_boundary_rate"]
    assert struct["page_coverage"] == 1.0
    assert fixed["page_coverage"] == 1.0

    md = format_chunk_eval_markdown(report)
    assert "| Strategy |" not in md  # uses Metric x Strategy layout
    assert "`structure`" in md
    assert "`fixed`" in md
    assert "Sentence" in md or "sentence" in md
    assert "Page coverage" in md


def test_load_local_parsed_corpus_and_cli_execution(tmp_path):
    good = tmp_path / "good.md"
    good.write_text("# Health Checks\n\nReadiness probes gate Service endpoints.", encoding="utf-8")
    empty = tmp_path / "empty.md"
    empty.write_text("---\ntitle: index\n---\n", encoding="utf-8")
    missing = tmp_path / "missing.md"

    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        "\n".join(
            [
                json.dumps({"path": str(good), "url": "https://example.com/good.md"}),
                json.dumps({"path": str(empty), "url": "https://example.com/empty.md"}),
                json.dumps({"path": str(missing), "url": "https://example.com/missing.md"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    docs, skipped = load_local_parsed_corpus(manifest)
    assert len(docs) == 1
    assert skipped == 2

    args = build_arg_parser().parse_args(["--manifest", str(manifest), "--format", "json"])
    assert args.format == "json"

    out_file = tmp_path / "report.json"
    script_path = Path("scripts/eval_chunks.py").resolve()
    clean_env = {k: v for k, v in os.environ.items() if k != "APP_ENV"}
    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--manifest",
            str(manifest),
            "--format",
            "json",
            "--out",
            str(out_file),
        ],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["by_strategy"]["structure"]["documents"] == 1
    assert payload["by_strategy"]["structure"]["skipped_documents"] == 2
    assert out_file.is_file()
