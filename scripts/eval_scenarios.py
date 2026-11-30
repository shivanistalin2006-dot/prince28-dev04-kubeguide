"""Evaluate 30-scenario Kubernetes troubleshooting citation readiness offline.

Usage:
    uv run python scripts/eval_scenarios.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from kubeguide.llm.benchmark import evaluate_scenarios, load_local_corpus, load_scenarios


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 30-scenario local citation benchmark.")
    parser.add_argument(
        "--scenarios",
        type=Path,
        default=Path("eval/troubleshooting_scenarios.jsonl"),
    )
    parser.add_argument("--manifest", type=Path, default=Path("data/manifest.jsonl"))
    args = parser.parse_args()

    scenarios = load_scenarios(args.scenarios)
    corpus = load_local_corpus(args.manifest)
    summary = evaluate_scenarios(scenarios, corpus)

    print(
        f"scenarios={summary['total_scenarios']} corpus_docs={summary['indexed_corpus_docs']} "
        f"top1={summary['top1_hits']}/{summary['total_scenarios']} "
        f"({summary['top1_accuracy'] * 100:.1f}%) "
        f"top2={summary['top2_hits']}/{summary['total_scenarios']} "
        f"({summary['top2_accuracy'] * 100:.1f}%)"
    )
    missed = [r for r in summary["results"] if not r.top2_hit]
    for r in missed:
        print(f"  MISS {r.scenario_id}: got={r.top_matches} expected={r.expected_docs}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
