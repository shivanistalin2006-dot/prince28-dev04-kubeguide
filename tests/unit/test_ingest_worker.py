"""Unit tests for the background worker planning, pacing, downloading, and retry logic."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import httpx
import pytest
from arq.constants import in_progress_key_prefix, job_key_prefix, result_key_prefix

from kubeguide.config import Settings
from kubeguide.workers.ingest import (
    Pace,
    Permanent,
    crlf_sha256_of,
    get_file,
    plan,
    process,
    raw_url,
)
from kubeguide.workers.main import (
    WorkerSettings,
    create_embedded_worker,
    requeue_unfinished,
    shutdown,
    startup,
)
from kubeguide.workers.queue import JobQueue, QueueUnavailableError, make_redis_settings


def test_plan_filters_downloaded_source_duplicates_and_limit():
    records = [
        {"url": "u1", "source": "s1", "sha256": "a" * 64, "status": "failed"},
        {"url": "u2", "source": "s2", "sha256": "b" * 64, "status": "downloaded"},
        {"url": "u3", "source": "s1", "sha256": "c" * 64, "status": "downloaded"},
        {"url": "u4", "source": "s1", "sha256": "c" * 64, "status": "downloaded"},  # dup hash
        {"url": "u5", "source": "s1", "sha256": "d" * 64, "status": "downloaded"},  # done
        {"url": "u6", "source": "s1", "sha256": "e" * 64, "status": "downloaded"},
        {"url": "u7", "source": "s1", "sha256": "f" * 64, "status": "downloaded"},
    ]
    todo = plan(records, {"d" * 64}, source="s1", limit=2)
    assert [r["url"] for r in todo] == ["u3", "u6"]


def test_raw_url_pins_github_git_commit():
    rec = {
        "url": "https://github.com/kubernetes/website/blob/HEAD/content/en/docs/pods.md",
        "via": "git",
        "commit": "deadbeef1234",  # pragma: allowlist secret
    }
    assert (
        raw_url(rec)
        == "https://raw.githubusercontent.com/kubernetes/website/deadbeef1234/content/en/docs/pods.md"
    )
    http_rec = {"url": "https://kubernetes.io/docs/pods/", "via": "http"}
    assert raw_url(http_rec) == "https://kubernetes.io/docs/pods/"


@pytest.mark.asyncio
async def test_pace_enforces_shared_interval():
    now = 100.0
    slept: list[float] = []

    def clock() -> float:
        return now

    async def fake_sleep(delay: float) -> None:
        nonlocal now
        slept.append(delay)
        now += delay

    pace = Pace(12.0, clock=clock, sleep=fake_sleep)  # 5.0s gap
    await pace.wait()
    await pace.wait()
    await pace.wait()

    assert slept == [5.0, 5.0]


@pytest.mark.asyncio
async def test_get_file_uses_local_disk_when_present(tmp_path):
    target = tmp_path / "doc.md"
    target.write_text("# Pod\nHello", encoding="utf-8")
    rec = {"path": str(target), "url": "https://example.com/doc.md", "source": "s1"}

    async with httpx.AsyncClient() as client:
        out = await get_file(rec, tmp_path / "dl", client)
    assert out == target


@pytest.mark.asyncio
async def test_get_file_manual_missing_from_disk_is_permanent(tmp_path):
    rec = {
        "path": str(tmp_path / "missing.pdf"),
        "url": "https://example.com/missing.pdf",
        "source": "manual-src",
        "via": "manual",
    }
    async with httpx.AsyncClient() as client:
        with pytest.raises(Permanent, match="downloaded by hand"):
            await get_file(rec, tmp_path / "dl", client)


@pytest.mark.asyncio
async def test_get_file_downloads_from_exact_git_commit(tmp_path):
    body = b"# Pods\nKubernetes Pods"
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, content=body, headers={"Content-Type": "text/markdown"})

    async def no_sleep(_: float) -> None:
        return None

    rec = {
        "path": str(tmp_path / "not_here.md"),
        "url": "https://github.com/kubernetes/website/blob/HEAD/content/en/docs/pods.md",
        "via": "git",
        "commit": "bc2d2df8e3c4",  # pragma: allowlist secret
        "source": "k8s-docs",
        "licence": "CC BY 4.0",
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        downloaded = await get_file(rec, tmp_path / "dl", client, sleep=no_sleep)

    assert downloaded.read_bytes() == body
    assert (
        "https://raw.githubusercontent.com/kubernetes/website/bc2d2df8e3c4/content/en/docs/pods.md"
        in seen_urls
    )


@pytest.mark.asyncio
async def test_get_file_distinguishes_permanent_404_and_retryable_503(tmp_path):
    def make_transport(status_code: int) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /\n")
            return httpx.Response(status_code, text="error")

        return httpx.MockTransport(handler)

    async def no_sleep(_: float) -> None:
        return None

    rec = {
        "path": str(tmp_path / "missing.md"),
        "url": "https://example.com/missing.md",
        "via": "http",
        "source": "example",
        "licence": "CC BY 4.0",
    }

    async with httpx.AsyncClient(transport=make_transport(404)) as client_404:
        with pytest.raises(Permanent, match="download failed"):
            await get_file(rec, tmp_path / "dl1", client_404, sleep=no_sleep)

    async with httpx.AsyncClient(transport=make_transport(503)) as client_503:
        with pytest.raises(RuntimeError, match="download failed"):
            await get_file(rec, tmp_path / "dl2", client_503, sleep=no_sleep)


class _FakeArqRedis:
    """Minimal in-memory ARQ Redis stub reproducing enqueue_job key blocking semantics."""

    def __init__(self, initial_keys: set[str] | None = None) -> None:
        self.keys: set[str] = set(initial_keys or ())
        self.enqueued: list[tuple[str, int, str]] = []

    async def exists(self, *names: str) -> int:
        return sum(1 for name in names if name in self.keys)

    async def delete(self, *names: str) -> int:
        removed = 0
        for name in names:
            if name in self.keys:
                self.keys.remove(name)
                removed += 1
        return removed

    async def enqueue_job(
        self,
        function: str,
        item_id: int,
        *,
        _job_id: str,
    ) -> str | None:
        job_key = job_key_prefix + _job_id
        result_key = result_key_prefix + _job_id
        if job_key in self.keys or result_key in self.keys:
            return None
        self.keys.add(job_key)
        self.enqueued.append((function, item_id, _job_id))
        return _job_id


def test_worker_settings_disables_stale_result_retention():
    assert WorkerSettings.keep_result == 0
    s = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        _env_file=None,
    )
    worker = create_embedded_worker(s)
    assert worker.keep_result_s == 0
    assert worker.keep_result_forever is False
    assert worker.redis_settings is not None
    assert worker.redis_settings.conn_retries > 0
    assert worker.redis_settings.conn_retry_delay > 0
    assert worker.redis_settings.conn_timeout == 2

    fast_settings = make_redis_settings(s.redis_url, fast_fail=True)
    assert fast_settings.conn_retries == 0
    assert fast_settings.conn_timeout == 2


@pytest.mark.asyncio
async def test_requeue_unfinished_clears_only_stale_result_key():
    redis = _FakeArqRedis(
        initial_keys={
            f"{result_key_prefix}ingest:38",  # stale result blocking recovery
            f"{result_key_prefix}ingest:99",  # unrelated job result
            f"{job_key_prefix}ingest:40",  # genuinely still queued
            f"{result_key_prefix}ingest:41",  # active in-progress item
            f"{in_progress_key_prefix}ingest:41",
        }
    )

    requeued = await requeue_unfinished(redis, [38, 40, 41, 42])

    assert requeued == 2
    assert redis.enqueued == [
        ("ingest_document", 38, "ingest:38"),
        ("ingest_document", 42, "ingest:42"),
    ]
    assert f"{result_key_prefix}ingest:38" not in redis.keys
    assert f"{job_key_prefix}ingest:38" in redis.keys
    # Unrelated, queued, and in-progress keys remain untouched
    assert f"{result_key_prefix}ingest:99" in redis.keys
    assert f"{job_key_prefix}ingest:40" in redis.keys
    assert f"{result_key_prefix}ingest:41" in redis.keys
    assert f"{in_progress_key_prefix}ingest:41" in redis.keys


@pytest.mark.asyncio
async def test_startup_requeues_unfinished_item_with_stale_result(monkeypatch):
    class _FakeEngine:
        def __init__(self) -> None:
            self.disposed = False

        async def dispose(self) -> None:
            self.disposed = True

    class _FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

    class _FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

        async def unfinished_items(self, timeout_seconds: int) -> list[int]:
            assert timeout_seconds == 60
            return [38]

    fake_engine = _FakeEngine()
    monkeypatch.setattr("kubeguide.workers.main.make_engine", lambda s: fake_engine)
    monkeypatch.setattr("kubeguide.workers.main.make_sessionmaker", lambda e: _FakeSession)
    monkeypatch.setattr("kubeguide.workers.main.IngestRepository", _FakeRepo)

    redis = _FakeArqRedis(initial_keys={f"{result_key_prefix}ingest:38"})
    settings = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        ingest_job_timeout=60,
        _env_file=None,
    )
    ctx = {"settings": settings, "embedded": True, "redis": redis}

    await startup(ctx)
    try:
        assert redis.enqueued == [("ingest_document", 38, "ingest:38")]
        assert f"{result_key_prefix}ingest:38" not in redis.keys
    finally:
        await shutdown(ctx)

    assert fake_engine.disposed is True


@pytest.mark.asyncio
async def test_job_queue_resets_stale_pool_on_ping_and_put_failures(monkeypatch):
    class _FakePool:
        def __init__(self, *, fail_ping: bool = False, fail_put: bool = False) -> None:
            self.fail_ping = fail_ping
            self.fail_put = fail_put
            self.closed = False
            self.enqueued: list[tuple[str, int, str]] = []

        async def ping(self) -> bool:
            if self.fail_ping:
                raise ConnectionError("Error 111 connecting to redis:6379")
            return True

        async def enqueue_job(self, func: str, item_id: int, *, _job_id: str) -> str:
            if self.fail_put:
                raise ConnectionError("Error 111 connecting to redis:6379")
            self.enqueued.append((func, item_id, _job_id))
            return _job_id

        async def aclose(self) -> None:
            self.closed = True

    pools = [
        _FakePool(fail_ping=True),
        _FakePool(fail_put=True),
        _FakePool(),
    ]
    created: list[_FakePool] = []

    async def fake_create_pool(rs):
        pool = pools.pop(0)
        created.append(pool)
        return pool

    monkeypatch.setattr("kubeguide.workers.queue.create_pool", fake_create_pool)

    queue = JobQueue("redis://localhost:6379")

    with pytest.raises(QueueUnavailableError):
        await queue.ping()
    assert created[0].closed is True
    assert queue._pool is None

    with pytest.raises(QueueUnavailableError):
        await queue.put([101])
    assert created[1].closed is True
    assert queue._pool is None

    assert await queue.ping() is True
    await queue.put([101, 102])
    assert created[2].enqueued == [
        ("ingest_document", 101, "ingest:101"),
        ("ingest_document", 102, "ingest:102"),
    ]
    await queue.close()
    assert created[2].closed is True
    assert queue._pool is None


async def _run_process(
    monkeypatch,
    *,
    record: dict,
    downloaded_bytes: bytes | None = None,
    existing_doc=None,
) -> tuple[tuple[str, int], list[str], list[str]]:
    seen_query_shas: list[str] = []
    stored_shas: list[str] = []

    class _FakeSession:
        async def scalar(self, stmt):
            params = stmt.compile().params
            for val in params.values():
                if isinstance(val, str) and len(val) == 64:
                    seen_query_shas.append(val)
            return existing_doc

    async def fake_store_parsed_doc(session, parsed, *, sha256, **kwargs):
        stored_shas.append(sha256)
        return SimpleNamespace(id=1, sha256=sha256, metadata_={"pages": len(parsed.pages)})

    monkeypatch.setattr("kubeguide.workers.ingest.store_parsed_doc", fake_store_parsed_doc)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        assert downloaded_bytes is not None
        return httpx.Response(
            200,
            content=downloaded_bytes,
            headers={"Content-Type": "text/markdown"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ctx = {"http": client, "pace": Pace(0), "extract": None}
        item = SimpleNamespace(record=record)
        outcome = await process(ctx, _FakeSession(), item)
    return outcome, seen_query_shas, stored_shas


@pytest.mark.asyncio
async def test_process_git_lf_download_matches_crlf_manifest_hash(monkeypatch, tmp_path):
    lf_bytes = b"# Kubectl Next\n\nLearn more about kubectl.\n"
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
    expected_crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()
    assert hashlib.sha256(lf_bytes).hexdigest() != expected_crlf_sha

    rec = {
        "path": str(tmp_path / "missing_on_render.md"),
        "url": "https://github.com/kubernetes/website/blob/HEAD/content/en/docs/next.md",
        "via": "git",
        "commit": "111111111111",
        "source": "k8s-docs",
        "licence": "CC BY 4.0",
        "sha256": expected_crlf_sha,
    }
    outcome, queried, stored = await _run_process(
        monkeypatch, record=rec, downloaded_bytes=lf_bytes
    )
    assert outcome == ("done", 1)
    assert queried == [expected_crlf_sha]
    assert stored == [expected_crlf_sha]


@pytest.mark.asyncio
async def test_process_git_crlf_file_still_matches(monkeypatch, tmp_path):
    crlf_bytes = b"# Kubectl Next\r\n\r\nLearn more about kubectl.\r\n"
    expected_crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()
    local_file = tmp_path / "next.md"
    local_file.write_bytes(crlf_bytes)
    assert crlf_sha256_of(local_file) == expected_crlf_sha

    rec = {
        "path": str(local_file),
        "url": "https://github.com/kubernetes/website/blob/HEAD/content/en/docs/next.md",
        "via": "git",
        "commit": "111111111111",
        "source": "k8s-docs",
        "licence": "CC BY 4.0",
        "sha256": expected_crlf_sha,
    }
    outcome, queried, stored = await _run_process(monkeypatch, record=rec)
    assert outcome == ("done", 1)
    assert queried == [expected_crlf_sha]
    assert stored == [expected_crlf_sha]


@pytest.mark.asyncio
async def test_process_git_rejects_genuine_content_mismatch(monkeypatch, tmp_path):
    crlf_bytes = b"# Kubectl Next\r\n\r\nLearn more about kubectl.\r\n"
    expected_crlf_sha = hashlib.sha256(crlf_bytes).hexdigest()
    tampered_lf_bytes = b"# Kubectl Next\n\nTampered content!\n"

    rec = {
        "path": str(tmp_path / "missing_on_render.md"),
        "url": "https://github.com/kubernetes/website/blob/HEAD/content/en/docs/next.md",
        "via": "git",
        "commit": "111111111111",
        "source": "k8s-docs",
        "licence": "CC BY 4.0",
        "sha256": expected_crlf_sha,
    }
    with pytest.raises(Permanent, match="sha256 mismatch"):
        await _run_process(monkeypatch, record=rec, downloaded_bytes=tampered_lf_bytes)


@pytest.mark.asyncio
async def test_process_http_source_preserves_raw_sha_without_crlf_normalization(
    monkeypatch, tmp_path
):
    lf_bytes = b"# Kubectl Next\n\nLearn more about kubectl.\n"
    lf_sha = hashlib.sha256(lf_bytes).hexdigest()
    crlf_sha = hashlib.sha256(lf_bytes.replace(b"\n", b"\r\n")).hexdigest()
    assert lf_sha != crlf_sha

    rec = {
        "path": str(tmp_path / "missing.md"),
        "url": "https://example.com/docs/next.md",
        "via": "http",
        "source": "kubernetes-io",
        "licence": "CC BY 4.0",
        "sha256": crlf_sha,
    }
    outcome, queried, stored = await _run_process(
        monkeypatch, record=rec, downloaded_bytes=lf_bytes
    )
    assert outcome == ("done", 1)
    assert queried == [lf_sha]
    assert stored == [lf_sha]


def test_fetch_repo_passes_core_autocrlf_false(monkeypatch, tmp_path):
    from scripts import fetch as fetch_script

    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout="111111111111\n")

    monkeypatch.setattr(fetch_script, "RAW", tmp_path / "raw")
    monkeypatch.setattr(fetch_script, "MANIFEST", tmp_path / "manifest.jsonl")
    monkeypatch.setattr(fetch_script.subprocess, "run", fake_run)

    args = SimpleNamespace(
        repo="kubernetes/website",
        source="k8s-docs",
        licence="CC BY 4.0",
        path=["content/en/docs"],
        ext=["md"],
        ref="",
    )
    (tmp_path / "raw" / "k8s-docs" / "content" / "en" / "docs").mkdir(parents=True)
    rc = fetch_script.cmd_repo(args)

    assert rc == 0
    assert calls[0][0:3] == ["git", "-c", "core.longpaths=true"]
    assert "core.autocrlf=false" in calls[0]
    assert "clone" in calls[0]
    clone_idx = calls[0].index("clone")
    assert "core.autocrlf=false" in calls[0][clone_idx:]


@pytest.mark.asyncio
async def test_ingest_document_partial_failure_and_retry_exhaustion(monkeypatch):
    from arq import Retry

    from kubeguide.workers import ingest as worker_ingest

    items_db = {
        1: SimpleNamespace(
            id=1, status="queued", attempts=0, pages=0, error="", record={"path": "ok.md"}
        ),
        2: SimpleNamespace(
            id=2, status="queued", attempts=0, pages=0, error="", record={"path": "perm.md"}
        ),
        3: SimpleNamespace(
            id=3, status="queued", attempts=0, pages=0, error="", record={"path": "temp.md"}
        ),
        4: SimpleNamespace(
            id=4, status="queued", attempts=2, pages=0, error="", record={"path": "exhaust.md"}
        ),
    }

    class FakeSession:
        async def get(self, _model, item_id):
            return items_db.get(item_id)

        async def commit(self):
            return None

        async def rollback(self):
            return None

    class FakeSessionCtx:
        async def __aenter__(self):
            return FakeSession()

        async def __aexit__(self, *args):
            return None

    async def fake_process(_ctx, _session, item):
        p = item.record["path"]
        if p == "ok.md":
            return ("done", 3)
        if p == "perm.md":
            raise Permanent("parse: empty")
        raise RuntimeError("transient network blip")

    monkeypatch.setattr(worker_ingest, "process", fake_process)
    ctx = {
        "settings": SimpleNamespace(ingest_max_tries=3),
        "sessionmaker": lambda: FakeSessionCtx(),
    }

    # Item 1 succeeds cleanly even alongside failures in the same batch.
    assert await worker_ingest.ingest_document(ctx, 1) == "done"
    assert items_db[1].status == "done"
    assert items_db[1].pages == 3

    # Item 2 records permanent dead-letter failure without ARQ retry.
    assert await worker_ingest.ingest_document(ctx, 2) == "failed"
    assert items_db[2].status == "failed"
    assert "parse: empty" in items_db[2].error

    # Item 3 re-queues and raises ARQ Retry before max_tries is exhausted.
    with pytest.raises(Retry):
        await worker_ingest.ingest_document(ctx, 3)
    assert items_db[3].status == "queued"
    assert items_db[3].attempts == 1
    assert "try 1 failed" in items_db[3].error

    # Item 4 exhausts max_tries (3/3) and transitions cleanly to failed dead-letter.
    assert await worker_ingest.ingest_document(ctx, 4) == "failed"
    assert items_db[4].status == "failed"
    assert "gave up after 3 tries" in items_db[4].error
