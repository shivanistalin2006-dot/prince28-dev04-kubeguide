"""Unit tests for retrieval evaluation, embedding CLIs, and worker embedding integration."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kubeguide.ingest.embed import EmbeddingError, FakeEmbedder
from kubeguide.retrieval.evalset import Case, first_hit, load_cases, matches_expectation, summarise
from kubeguide.workers import ingest as worker_ingest
from kubeguide.workers.ingest import Permanent
from scripts import compare_embeddings, embed_corpus, vector_capacity


def test_retrieval_set_jsonl_is_complete() -> None:
    """The checked-in retrieval_set.jsonl has 10 cases, 9 answerable, 1 unanswerable, 0 TODOs."""
    path = Path("eval/retrieval_set.jsonl")
    raw = path.read_text(encoding="utf-8")
    assert "TODO" not in raw

    cases = load_cases(path)
    assert len(cases) == 10
    assert sum(1 for case in cases if case.answerable) == 9
    unanswerable = [case for case in cases if not case.answerable]
    assert len(unanswerable) == 1
    assert unanswerable[0].expect == []


def test_first_hit_and_summarise() -> None:
    """first_hit finds 1-based rank of first matching hit; summarise computes hit@k and MRR."""
    c1 = Case(q="oom?", expect=[{"doc": "concepts/oom.md", "page": 1}])
    c2 = Case(q="pod?", expect=[{"doc": "concepts/pod.md", "page": 3}])
    c_unans = Case(q="missing?", expect=[])

    assert matches_expectation(
        {"path": "concepts/oom.md", "page_no": 1, "page_end": 1},
        {"doc": "concepts/oom.md", "page": 1},
    )
    assert not matches_expectation(
        {"path": "concepts/oom.md", "page_no": 2, "page_end": 2},
        {"doc": "concepts/oom.md", "page": 1},
    )

    hits_q1 = [
        {"path": "other.md", "page_no": 1, "page_end": 1},
        {"path": "concepts/oom.md", "page_no": 1, "page_end": 1},
    ]
    hits_q2 = [{"path": "other.md", "page_no": 1, "page_end": 1}]
    assert first_hit(c1, hits_q1) == 2
    assert first_hit(c2, hits_q2) is None
    assert first_hit(c_unans, hits_q1) is None

    summary = summarise([first_hit(c1, hits_q1), first_hit(c2, hits_q2)], 5)
    assert summary == {"hit": 0.5, "mrr": 0.25}


def test_compare_embeddings_report_and_write_notes(tmp_path: Path) -> None:
    """compare_embeddings builds markdown report, updates NOTES.md, and parses CLI args."""
    cases = [
        Case(q="CrashLoopBackOff", expect=[{"doc": "crash.md", "page": 1}]),
        Case(q="Unanswerable", expect=[]),
    ]
    rows = [
        {
            "label": "fake:16",
            "hit": 1.0,
            "mrr": 1.0,
            "chunks": 2,
            "mb": 0.1,
            "ms": 1.2,
            "best_yes": 0.9,
            "best_no": 0.2,
            "ranks": [1, None],
        },
    ]
    block = compare_embeddings.report(rows, k=5, cases=cases)
    assert "fake:16" in block
    assert "100%" in block

    notes = tmp_path / "NOTES.md"
    notes.write_text(
        "# Notes\n\n<!-- embeddings:start -->\nold\n<!-- embeddings:end -->\n",
        encoding="utf-8",
    )
    compare_embeddings.write_notes(notes, block)
    updated = notes.read_text(encoding="utf-8")
    assert "fake:16" in updated
    assert "old" not in updated

    parser = compare_embeddings.build_arg_parser()
    args = parser.parse_args(["fake:16", "--k", "3", "--show"])
    assert args.k == 3
    assert args.show is True


def test_vector_capacity_helpers_and_write(tmp_path: Path) -> None:
    """vector_capacity computes MB, formats markdown block, and replaces markers."""
    assert vector_capacity.megabytes(1000, 1536) == pytest.approx(6.144)
    block = vector_capacity.block(
        now={"pages": 400, "files": 100, "chunks": 1200, "tokens": 240000},
        unit="pages",
        full=2500,
        dims=1536,
        usd_inr=85.0,
    )
    assert "2,500 pages" in block
    assert "7,500" in block

    cap = tmp_path / "CAPACITY.md"
    cap.write_text("# Capacity\n", encoding="utf-8")
    vector_capacity.write(cap, block)
    assert "<!-- vectors:start -->" in cap.read_text(encoding="utf-8")

    parser = vector_capacity.build_arg_parser()
    args_pages = parser.parse_args(["--full-pages", "2000"])
    assert args_pages.full_pages == 2000
    args_files = parser.parse_args(["--full-files", "500"])
    assert args_files.full_files == 500


def test_embed_corpus_arg_parser() -> None:
    """embed_corpus CLI parser accepts expected flags."""
    parser = embed_corpus.build_arg_parser()
    args = parser.parse_args(
        [
            "--model",
            "fake",
            "--dims",
            "64",
            "--strategy",
            "fixed",
            "--limit",
            "10",
            "--tpm",
            "50000",
            "--reindex",
        ]
    )
    assert args.model == "fake"
    assert args.dims == 64
    assert args.strategy == "fixed"
    assert args.limit == 10
    assert args.tpm == 50000
    assert args.reindex is True


def _fake_session_factory(doc: MagicMock) -> MagicMock:
    session = AsyncMock()
    session.begin.return_value.__aenter__ = AsyncMock(return_value=None)
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    session.scalar = AsyncMock(return_value=doc)

    ctx_mgr = AsyncMock()
    ctx_mgr.__aenter__ = AsyncMock(return_value=session)
    ctx_mgr.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=ctx_mgr)


@pytest.mark.asyncio
async def test_worker_process_embeds_and_maps_errors(tmp_path: Path) -> None:
    """workers.ingest.process calls embed_chunks when ctx['embedder'] is set and maps 401 vs 429."""
    doc_file = tmp_path / "doc.md"
    content = b"# Pod\n\nPod text.\n"
    doc_file.write_bytes(content)
    sha = hashlib.sha256(content).hexdigest()

    fake_doc = MagicMock(id=7, sha256=sha, metadata_={"pages": 1})
    fake_settings = MagicMock(chunk_strategy="structure", embed_batch=16)

    chunk_repo_cls = MagicMock()
    chunk_repo_cls.return_value.exists = AsyncMock(return_value=True)
    chunk_repo_cls.return_value.has_strategy = AsyncMock(return_value=True)
    chunk_repo_cls.return_value.replace_for_document = AsyncMock(return_value=(1, 0))

    ctx_base = {
        "embedder": FakeEmbedder(dims=8),
        "embed_pace": None,
        "settings": fake_settings,
        "http": MagicMock(),
    }
    session = AsyncMock()
    session.begin.return_value.__aenter__ = AsyncMock(return_value=None)
    session.begin.return_value.__aexit__ = AsyncMock(return_value=False)
    session.scalar = AsyncMock(return_value=fake_doc)
    item = MagicMock(id="item-1", record={"path": "doc.md", "sha256": sha})

    with (
        patch.object(worker_ingest, "get_file", AsyncMock(return_value=doc_file)),
        patch.object(worker_ingest, "ChunkRepository", chunk_repo_cls),
        patch.object(
            worker_ingest,
            "embed_chunks",
            AsyncMock(return_value={"embedded": 1, "cached": 0, "skipped": 0}),
        ) as mock_embed,
        patch.object(
            worker_ingest,
            "index_embeddings",
            AsyncMock(return_value=1),
        ) as mock_index,
    ):
        status, pages = await worker_ingest.process(
            ctx_base,
            session,
            item,
        )
        assert status == "done"
        assert pages == 1
        mock_embed.assert_awaited_once()
        mock_index.assert_awaited_once()

    with (
        patch.object(worker_ingest, "get_file", AsyncMock(return_value=doc_file)),
        patch.object(worker_ingest, "ChunkRepository", chunk_repo_cls),
        patch.object(
            worker_ingest,
            "embed_chunks",
            AsyncMock(side_effect=EmbeddingError("unauthorized", status=401)),
        ),
        pytest.raises(Permanent, match="embed:"),
    ):
        await worker_ingest.process(
            ctx_base,
            session,
            item,
        )

    with (
        patch.object(worker_ingest, "get_file", AsyncMock(return_value=doc_file)),
        patch.object(worker_ingest, "ChunkRepository", chunk_repo_cls),
        patch.object(
            worker_ingest,
            "embed_chunks",
            AsyncMock(side_effect=EmbeddingError("rate limit", status=429)),
        ),
        pytest.raises(EmbeddingError, match="rate limit"),
    ):
        await worker_ingest.process(
            ctx_base,
            session,
            item,
        )
