"""Unit tests for corpus integrity/coverage auditing and 30-scenario benchmark readiness."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from kubeguide.ingest.audit import audit_corpus_integrity, audit_parse_and_extraction_coverage
from kubeguide.llm.benchmark import evaluate_scenarios, load_local_corpus, load_scenarios


def test_audit_corpus_integrity_and_coverage_on_fixtures(tmp_path: Path):
    raw_dir = tmp_path / "data" / "raw" / "s1"
    raw_dir.mkdir(parents=True)
    lf_doc = raw_dir / "pod.md"
    lf_doc.write_bytes(b"# Pods\n\nPods run containers.\n")
    crlf_sha = hashlib.sha256(b"# Pods\r\n\r\nPods run containers.\r\n").hexdigest()

    empty_doc = raw_dir / "_index.md"
    empty_doc.write_text("---\ntitle: Index\n---\n", encoding="utf-8")
    empty_sha = hashlib.sha256(empty_doc.read_bytes()).hexdigest()

    extra_doc = raw_dir / "unmanifested.md"
    extra_doc.write_text("# Extra\nHello\n", encoding="utf-8")

    manifest = tmp_path / "data" / "manifest.jsonl"
    rows = [
        {
            "url": "https://github.com/org/repo/blob/HEAD/pod.md",
            "path": "data/raw/s1/pod.md",
            "source": "s1",
            "licence": "CC BY 4.0",
            "via": "git",
            "commit": "abc123",
            "sha256": crlf_sha,
        },
        {
            "url": "https://github.com/org/repo/blob/HEAD/_index.md",
            "path": "data/raw/s1/_index.md",
            "source": "s1",
            "licence": "CC BY 4.0",
            "via": "git",
            "commit": "abc123",
            "sha256": empty_sha,
        },
        {
            "url": "https://example.com/missing.md",
            "path": "data/raw/s1/missing.md",
            "source": "s2",
            "licence": "CC BY 4.0",
            "via": "http",
            "sha256": "f" * 64,
        },
    ]
    manifest.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    sources = tmp_path / "data" / "sources.csv"
    sources.write_text(
        "url,source,licence,title\nhttps://example.com/missing.md,s2,CC BY 4.0,Missing\n",
        encoding="utf-8",
    )

    integrity = audit_corpus_integrity(root=tmp_path)
    assert integrity.manifest_entries == 3
    assert integrity.crlf_only_mismatches == ["data/raw/s1/pod.md"]
    assert integrity.sha_mismatches == []
    assert integrity.missing_raw_files == ["data/raw/s1/missing.md"]
    assert integrity.unmanifested_files == ["data/raw/s1/unmanifested.md"]
    assert len(integrity.recovery_plan) == 1

    cov = audit_parse_and_extraction_coverage(
        root=tmp_path,
        db_docs=[
            {
                "doc_kind": "concept",
                "language": "en",
                "summary": "Pods.",
                "section": "concepts",
                "extract": {"prompt": "extract_v1"},
            }
        ],
    )
    assert cov.parsed_ok == 1
    assert cov.parse_failures_permanent == 1  # empty
    assert cov.parse_failures_recoverable == 1  # missing_file
    assert cov.metadata_completed == 1


def test_troubleshooting_benchmark_has_30_valid_scenarios_and_meets_target():
    scenarios_path = Path("eval/troubleshooting_scenarios.jsonl")
    manifest_path = Path("data/manifest.jsonl")
    if not manifest_path.exists():
        return

    manifest_paths = {
        json.loads(line)["path"]
        for line in manifest_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }
    scenarios = load_scenarios(scenarios_path)
    assert len(scenarios) == 30
    for sc in scenarios:
        assert sc["expected_docs"]
        assert sc["root_cause"]
        assert sc["recommendation"]
        for doc_path in sc["expected_docs"]:
            assert doc_path in manifest_paths

    # Verify raw docs exist locally before scoring full corpus
    if Path("data/raw/kubernetes-io").exists():
        corpus = load_local_corpus(manifest_path)
        summary = evaluate_scenarios(scenarios, corpus)
        assert summary["top2_accuracy"] >= 0.80


def test_evaluate_scenarios_on_synthetic_corpus_works_without_raw_files():
    from collections import Counter

    from kubeguide.llm.benchmark import CorpusEntry

    corpus = [
        CorpusEntry(
            path="data/raw/k8s-docs/pod-lifecycle.md",
            title="Pod Lifecycle",
            snippet="CrashLoopBackOff exit code 137 OOMKilled restart backoff.",
            stem_name="podlifecycle",
            path_tokens={"pod", "lifecycle"},
            title_tokens={"pod", "lifecycle"},
            body_counts=Counter({"crashloopbackoff": 3, "exit": 2, "137": 1, "oomkilled": 2}),
            url="https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
        ),
        CorpusEntry(
            path="data/raw/k8s-docs/ingress.md",
            title="Ingress v1",
            snippet="networking.k8s.io/v1beta1 removed in 1.22.",
            stem_name="ingress",
            path_tokens={"ingress"},
            title_tokens={"ingress", "v1"},
            body_counts=Counter({"ingress": 3, "1.22": 1, "v1beta1": 1, "pathtype": 1}),
            url="https://kubernetes.io/docs/concepts/services-networking/ingress/",
        ),
    ]
    scenarios = [
        {
            "id": "T1",
            "question": "Why does Pod hit CrashLoopBackOff exit 137?",
            "expected_docs": ["data/raw/k8s-docs/pod-lifecycle.md"],
            "k8s_versions": [],
            "object_kinds": ["pod"],
            "error_codes": ["crashloopbackoff"],
            "root_cause": "OOMKilled",
            "recommendation": "Increase memory limit",
        },
        {
            "id": "T2",
            "question": "How do I migrate v1beta1 Ingress for 1.22?",
            "expected_docs": ["data/raw/k8s-docs/ingress.md"],
            "k8s_versions": ["1.22"],
            "object_kinds": ["ingress"],
            "error_codes": [],
            "root_cause": "v1beta1 removed in 1.22",
            "recommendation": "Use networking.k8s.io/v1",
        },
    ]
    summary = evaluate_scenarios(scenarios, corpus)
    assert summary["top1_accuracy"] == 1.0
    assert summary["top2_accuracy"] == 1.0
    assert summary["version_top2_hits"] == 1
