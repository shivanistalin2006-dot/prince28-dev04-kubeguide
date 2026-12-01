"""Offline unit tests for chunk observability, metadata validation, and reliability."""

from __future__ import annotations

import hashlib
import logging
from logging.config import fileConfig
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from arq import Retry
from sqlalchemy.exc import IntegrityError, OperationalError

from kubeguide.config import Settings
from kubeguide.db.chunks import (
    ChunkMetadataError,
    ChunkRepository,
    ChunkRunMetrics,
    chunk_metadata,
    classify_chunk_error,
    validate_chunk_metadata,
    validate_chunk_pieces,
)
from kubeguide.db.models import Chunk, Document, IngestItem
from kubeguide.ingest.chunk import Piece, chunk_pages
from kubeguide.workers import ingest as worker_ingest
from scripts.chunk_corpus import process_chunk_batch


class FakeChunkSession:
    """In-memory async session stub for testing ChunkRepository without a live database."""

    def __init__(self, *, fail_on_commit: Exception | None = None) -> None:
        self.added: list[object] = []
        self.executed: list[object] = []
        self.commits = 0
        self.fail_on_commit = fail_on_commit
        self._next_id = 100

    async def execute(self, stmt):
        self.executed.append(stmt)
        return SimpleNamespace(all=list)

    def add_all(self, items) -> None:
        self.added.extend(items)

    async def flush(self) -> None:
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = self._next_id
                self._next_id += 1

    async def commit(self) -> None:
        if self.fail_on_commit is not None:
            raise self.fail_on_commit
        self.commits += 1


def _sample_doc(
    *,
    doc_id: int = 11,
    k8s_versions: list[str] | None = None,
    external_id: str | None = "data/raw/pod-lifecycle.html",
    source_url: str | None = "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/",
    metadata_: dict | None = None,
) -> Document:
    meta = dict(metadata_ or {"doc_kind": "concept", "object_kinds": ["pod"], "parser": "html"})
    if k8s_versions is not None:
        meta["k8s_versions"] = k8s_versions
    return Document(
        id=doc_id,
        external_id=external_id or "doc.md",
        title="Pod Lifecycle",
        source_url=source_url,
        licence="CC BY 4.0",
        doc_type="html",
        sha256="a" * 64,
        metadata_=meta,
    )


# ---------- Phase 5: Version-aware metadata & provenance validation ----------


def test_chunk_metadata_preserves_identity_and_k8s_versions_without_inventing():
    doc_with_ver = _sample_doc(k8s_versions=["1.29", "1.30"])
    meta = chunk_metadata(doc_with_ver)
    assert meta["external_id"] == "data/raw/pod-lifecycle.html"
    assert meta["source_url"] == "https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/"
    assert meta["doc_type"] == "html"
    assert meta["k8s_versions"] == ["1.29", "1.30"]
    assert "parser" not in meta
    validate_chunk_metadata(doc_with_ver, meta)

    doc_without_ver = _sample_doc(metadata_={"doc_kind": "concept"})
    meta_no_ver = chunk_metadata(doc_without_ver)
    assert "k8s_versions" not in meta_no_ver
    validate_chunk_metadata(doc_without_ver, meta_no_ver)


def test_validate_chunk_metadata_and_pieces_catch_corruption():
    doc = _sample_doc(k8s_versions=["1.30"])
    good_meta = chunk_metadata(doc)

    with pytest.raises(ChunkMetadataError, match="k8s_versions"):
        validate_chunk_metadata(doc, {**good_meta, "k8s_versions": []})
    with pytest.raises(ChunkMetadataError, match="invented"):
        validate_chunk_metadata(
            _sample_doc(metadata_={"doc_kind": "concept"}),
            {**good_meta, "k8s_versions": ["1.99"]},
        )
    with pytest.raises(ChunkMetadataError, match="external_id"):
        validate_chunk_metadata(doc, {k: v for k, v in good_meta.items() if k != "external_id"})

    parent = Piece(0, "parent", "Section parent text.", 1, 2, ["Concepts", "Pods"])
    child = Piece(1, "text", "Child text.", 1, 2, ["Concepts", "Pods"], parent=0)
    validate_chunk_pieces([parent, child], "structure")

    with pytest.raises(ValueError, match="unknown strategy"):
        validate_chunk_pieces([child], "semantic")
    with pytest.raises(ChunkMetadataError, match="missing/non-parent"):
        validate_chunk_pieces([Piece(0, "text", "Bad link.", 1, 1, [], parent=99)], "structure")
    with pytest.raises(ChunkMetadataError, match="empty text"):
        validate_chunk_pieces([Piece(0, "text", "   ", 1, 1, [])], "fixed")
    with pytest.raises(ChunkMetadataError, match="invalid page range"):
        validate_chunk_pieces([Piece(0, "text", "Body", 3, 1, [])], "fixed")


# ---------- Phase 4 & 6: Observability & reliability tests ----------


@pytest.mark.asyncio
async def test_replace_parent_child_idempotency_and_structured_logging(caplog):
    session = FakeChunkSession()
    repo = ChunkRepository(session)
    doc = _sample_doc(k8s_versions=["1.30"])
    pages = [(1, "# Pods\n\n" + ("Pod restart sentence. " * 25), [])]
    pieces = chunk_pages(pages, "structure", max_tokens=80)

    with caplog.at_level(logging.INFO, logger="kubeguide.chunks"):
        c1 = await repo.replace(doc, "structure", pieces)
        session.added.clear()
        c2 = await repo.replace(doc, "structure", pieces)

    assert c1 == c2
    stored_rows = [row for row in session.added if isinstance(row, Chunk)]
    parent_ids = {row.id for row in stored_rows if row.kind == "parent"}
    assert parent_ids
    assert all(row.parent_id in parent_ids for row in stored_rows if row.kind != "parent")
    assert all(row.metadata_["k8s_versions"] == ["1.30"] for row in stored_rows)
    assert any(
        "chunk_replace strategy=structure document_id=11" in rec.message for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_process_skips_duplicate_and_empty_documents_with_observability(
    monkeypatch, tmp_path, caplog
):
    doc_file = tmp_path / "dup.md"
    doc_file.write_text("# Probes\n\nLiveness probe checks container health.", encoding="utf-8")
    sha = hashlib.sha256(doc_file.read_bytes()).hexdigest()
    rec = {"path": str(doc_file), "sha256": sha, "source": "k8s-docs", "licence": "CC BY 4.0"}
    fake_doc = _sample_doc(doc_id=42, k8s_versions=None, metadata_={"doc_kind": "task"})

    class FakeRepo:
        def __init__(self, _session):
            pass

        async def exists(self, _doc_id, _strategy):
            return True

        async def pages(self, _doc_id):
            raise AssertionError("should not fetch pages when already chunked")

    monkeypatch.setattr(worker_ingest, "ChunkRepository", FakeRepo)
    monkeypatch.setattr(worker_ingest, "document_text", lambda *_a, **_kw: None)

    class FakeSession:
        async def scalar(self, _stmt):
            return fake_doc

    settings = Settings(
        app_env="ci",
        database_url=(
            "postgresql://user:super_secret_pw@db.example.com:5432/app"  # pragma: allowlist secret
        ),
        _env_file=None,
    )
    item = IngestItem(id=5, job_id="job1", record=rec, status="running", attempts=1)
    ctx = {"settings": settings, "http": httpx.AsyncClient()}
    try:
        with caplog.at_level(logging.INFO, logger="kubeguide.worker"):
            status, _ = await worker_ingest.process(ctx, FakeSession(), item)
    finally:
        await ctx["http"].aclose()

    assert status == "skipped"
    assert any("reason=already_chunked" in r.message for r in caplog.records)
    assert all("super_secret_pw" not in r.message for r in caplog.records)

    # Empty document content yields zero chunks cleanly
    assert chunk_pages([], "structure") == []
    assert chunk_pages([(1, "   \n\t ", [])], "structure") == []
    assert chunk_pages([(1, "   \n\t ", [])], "fixed") == []


def test_very_long_document_and_strategy_consistency():
    big_section = "## Scheduling\n\n" + (
        "Scheduler filters nodes by taint tolerations and resource requests. " * 180
    )
    big_table = "| Key | Value |\n| --- | --- |\n" + "\n".join(
        f"| label-{i} | val-{i} |" for i in range(90)
    )
    pages = [(1, big_section, []), (2, big_table, ["Scheduling"])]

    struct_pieces = chunk_pages(pages, "structure", max_tokens=200)
    fixed_pieces = chunk_pages(pages, "fixed", max_tokens=200, overlap=40)

    assert all(p.kind != "parent" for p in fixed_pieces)
    assert any(p.kind == "parent" for p in struct_pieces)
    validate_chunk_pieces(struct_pieces, "structure")
    validate_chunk_pieces(fixed_pieces, "fixed")
    assert [p.ordinal for p in struct_pieces] == list(range(len(struct_pieces)))
    assert [p.ordinal for p in fixed_pieces] == list(range(len(fixed_pieces)))
    with pytest.raises(ValueError, match="overlap"):
        chunk_pages(pages, "fixed", max_tokens=100, overlap=100)


@pytest.mark.asyncio
async def test_chunk_batch_handles_empty_missing_metadata_and_persistence_failures(caplog):
    empty_doc = _sample_doc(doc_id=1, metadata_=None)
    missing_meta_doc = _sample_doc(doc_id=2, metadata_=None)
    failing_doc = _sample_doc(doc_id=3, metadata_=None)

    class BatchRepo:
        async def todo(self, _strategy, *, rebuild=False):
            return [empty_doc, missing_meta_doc, failing_doc]

        async def pages(self, doc_id: int):
            if doc_id == 1:
                return []
            return [(1, "# Networking\n\nService ClusterIP routes packets.", [])]

        async def replace(self, doc: Document, strategy: str, pieces: list[Piece]) -> int:
            if doc.id == 3:
                raise IntegrityError("stmt", {}, Exception("uq_chunks_document_strategy_ordinal"))
            validate_chunk_pieces(pieces, strategy)
            meta = chunk_metadata(doc)
            validate_chunk_metadata(doc, meta)
            return sum(p.kind != "parent" for p in pieces)

    with caplog.at_level(logging.INFO, logger="kubeguide.chunks"):
        metrics: ChunkRunMetrics = await process_chunk_batch(BatchRepo(), strategy="structure")

    assert metrics.processed == 1
    assert metrics.skipped_empty == 1
    assert metrics.failed == 1
    assert metrics.error_categories == {"integrity_error": 1}
    assert metrics.chunks_created >= 1
    assert any("chunk_corpus_summary" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ingest_document_retries_and_gives_up_on_chunk_persistence_failure(
    monkeypatch, tmp_path, caplog
):
    doc_file = tmp_path / "retry.md"
    doc_file.write_text("# Retry\n\nTransient chunk DB outage test.", encoding="utf-8")
    sha = hashlib.sha256(doc_file.read_bytes()).hexdigest()
    fake_doc = _sample_doc(doc_id=9, metadata_={"doc_kind": "task"})
    item = IngestItem(
        id=77,
        job_id="job-retry",
        record={"path": str(doc_file), "sha256": sha, "source": "s", "licence": "CC BY 4.0"},
        status="queued",
        attempts=0,
    )

    class FakeChunkRepo:
        def __init__(self, _session):
            pass

        async def exists(self, _doc_id, _strategy):
            return False

        async def pages(self, _doc_id):
            return [(1, "# Retry\n\nTransient chunk DB outage test.", [])]

        async def replace(self, *_args):
            raise OperationalError("stmt", {}, Exception("connection reset"))

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def get(self, _model, _id):
            return item

        async def scalar(self, _stmt):
            return fake_doc

        async def commit(self):
            return None

        async def rollback(self):
            return None

    monkeypatch.setattr(worker_ingest, "ChunkRepository", FakeChunkRepo)
    settings = Settings(
        app_env="ci", database_url="postgresql://u:p@localhost:5432/db", _env_file=None
    )  # pragma: allowlist secret
    settings.ingest_max_tries = 2
    ctx = {
        "settings": settings,
        "sessionmaker": lambda: FakeSession(),
        "http": httpx.AsyncClient(),
    }

    try:
        with caplog.at_level(logging.WARNING, logger="kubeguide.worker"):
            with pytest.raises(Retry):
                await worker_ingest.ingest_document(ctx, 77)
            assert item.status == "queued"
            assert item.attempts == 1
            assert "OperationalError" in item.error

            final = await worker_ingest.ingest_document(ctx, 77)
            assert final == "failed"
            assert item.status == "failed"
            assert "gave up after 2 tries" in item.error
    finally:
        await ctx["http"].aclose()

    assert classify_chunk_error(ChunkMetadataError("x")) == "invalid_metadata"
    assert classify_chunk_error(ValueError("unknown strategy")) == "invalid_strategy"
    assert any("category=persistence_error" in rec.message for rec in caplog.records)


def test_alembic_env_keeps_kubeguide_loggers_enabled():
    chunk_logger = logging.getLogger("kubeguide.chunks")
    worker_logger = logging.getLogger("kubeguide.worker")
    env_text = Path("migrations/env.py").read_text(encoding="utf-8")
    assert "disable_existing_loggers=False" in env_text

    fileConfig("alembic.ini", disable_existing_loggers=False)
    assert chunk_logger.disabled is False
    assert worker_logger.disabled is False
