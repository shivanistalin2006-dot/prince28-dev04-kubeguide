"""Unit tests for ChunkRepository helpers, chunk scripts formatting, and worker chunking."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from kubeguide.config import Settings
from kubeguide.db.chunks import chunk_metadata, percentile
from kubeguide.llm.doc_meta import DocMeta
from kubeguide.llm.gateway import FakeLLM, LLMGateway
from kubeguide.workers import ingest as worker_ingest
from scripts.chunk_corpus import build_arg_parser as build_corpus_parser
from scripts.chunk_stats import CHUNKS_END, CHUNKS_START, format_stats_markdown, write_notes_block


def test_chunk_metadata_filters_skip_keys_and_empties():
    doc = SimpleNamespace(
        doc_type="text",
        metadata_={
            "extract": {"prompt": "extract_v1"},
            "parser": "plain",
            "pages": 3,
            "tables": 1,
            "chars": 1200,
            "summary": "Ignore long summary here.",
            "doc_kind": "task",
            "k8s_versions": ["1.30"],
            "error_codes": [],
            "year": None,
            "object_kinds": ["pod"],
            "language": "",
        },
    )
    meta = chunk_metadata(doc)
    assert meta == {
        "doc_kind": "task",
        "k8s_versions": ["1.30"],
        "object_kinds": ["pod"],
        "doc_type": "text",
    }


def test_percentile_handles_empty_and_sorted_values():
    assert percentile([], 0.5) == 0
    vals = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert percentile(vals, 0.10) == 20
    assert percentile(vals, 0.50) == 60
    assert percentile(vals, 0.90) == 100


def test_chunk_scripts_cli_and_markdown_table(tmp_path):
    args = build_corpus_parser().parse_args(["--strategy", "fixed", "--limit", "5", "--rebuild"])
    assert args.strategy == "fixed"
    assert args.limit == 5
    assert args.rebuild is True

    rows = [
        {
            "strategy": "structure",
            "documents": 404,
            "chunks": 2100,
            "parents": 310,
            "median": 180,
            "p10": 60,
            "p90": 370,
            "max": 850,
            "tiny": 12,
            "over": 25,
            "duplicates": 4,
            "biggest": "Deployment (3%)",
            "histogram": [10, 20, 30, 40, 50, 60, 70, 5],
        }
    ]
    md = format_stats_markdown(rows, limit_tokens=400)
    assert "| `structure` | 404 | 2,100 | 310 |" in md
    assert "| Range | 0-49 | 50-99 |" in md

    notes = tmp_path / "NOTES.md"
    notes.write_text(f"# Notes\n\n{CHUNKS_START}\nold\n{CHUNKS_END}\n", encoding="utf-8")
    assert write_notes_block(md, notes_path=notes) is True
    updated = notes.read_text(encoding="utf-8")
    assert "Deployment (3%)" in updated
    assert "old" not in updated


@pytest.mark.asyncio
async def test_worker_process_chunks_even_when_extract_fails(monkeypatch, tmp_path):
    doc_file = tmp_path / "pod.md"
    doc_file.write_text("# Pod Failure\n\nCheck container exit code 137.", encoding="utf-8")
    import hashlib

    sha = hashlib.sha256(doc_file.read_bytes()).hexdigest()
    rec = {
        "path": str(doc_file),
        "sha256": sha,
        "source": "s1",
        "via": "http",
        "licence": "CC BY 4.0",
    }

    fake_doc = SimpleNamespace(
        id=7,
        doc_type="text",
        metadata_={"pages": 1, "parser": "plain"},
    )
    chunk_calls: list[tuple[str, int]] = []

    class FakeSession:
        async def scalar(self, _stmt):
            return fake_doc

        async def commit(self):
            return None

    class FakeChunkRepo:
        def __init__(self, _session):
            pass

        async def exists(self, _doc_id, _strategy):
            return False

        async def pages(self, _doc_id):
            return [(1, "# Pod Failure\n\nCheck container exit code 137.", [])]

        async def replace(self, _doc, strategy, pieces):
            chunk_calls.append((strategy, len(pieces)))
            return len(pieces)

        async def refresh_metadata(self, _doc):
            raise AssertionError("should not refresh when extract fails")

    async def fake_doc_text(_s, _doc_id, **_kw):
        return "Pod Failure text"

    async def fake_save(_s, doc, result, version):
        doc.metadata_["extract"] = {"prompt": version, "error": result.errors[-1]}

    monkeypatch.setattr(worker_ingest, "ChunkRepository", FakeChunkRepo)
    monkeypatch.setattr(worker_ingest, "document_text", fake_doc_text)
    monkeypatch.setattr(worker_ingest, "save", fake_save)

    settings = Settings(
        app_env="ci", database_url="postgresql://localhost:5432/unused", _env_file=None
    )
    gw = LLMGateway(primary=FakeLLM(responses=["bad", "bad", "bad"]), fallback=FakeLLM())
    ctx = {
        "settings": settings,
        "http": httpx.AsyncClient(),
        "pace": worker_ingest.Pace(0),
        "gateway": gw,
        "extract": {"version": "extract_v1", "prompt": "Extract", "schema": DocMeta, "chars": 6000},
    }
    try:
        with pytest.raises(worker_ingest.Permanent, match="extract:"):
            await worker_ingest.process(ctx, FakeSession(), SimpleNamespace(record=rec))
    finally:
        await ctx["http"].aclose()

    assert chunk_calls == [("structure", 1)]
