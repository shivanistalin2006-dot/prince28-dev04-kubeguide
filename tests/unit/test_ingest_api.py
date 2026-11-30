"""Unit tests for POST /v1/ingest, GET /v1/ingest/{job_id}, and GET /v1/ingest/dead-letter."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from kubeguide.api.deps import get_ingest_repo, get_manifest, get_queue
from kubeguide.api.main import create_app
from kubeguide.config import Settings
from tests.unit.conftest import FakeIngestRepo, FakeQueue


def test_ingest_post_requires_admin_token(client: TestClient):
    r_missing = client.post("/v1/ingest", json={"limit": 5})
    assert r_missing.status_code == 401

    r_wrong = client.post(
        "/v1/ingest",
        json={"limit": 5},
        headers={"X-Admin-Token": "wrong-token"},
    )
    assert r_wrong.status_code == 401


def test_ingest_post_returns_403_when_admin_token_unconfigured():
    s = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        admin_token="",
        _env_file=None,
    )
    app = create_app(s)
    app.dependency_overrides[get_ingest_repo] = lambda: FakeIngestRepo()
    app.dependency_overrides[get_queue] = lambda: FakeQueue()
    app.dependency_overrides[get_manifest] = lambda: []
    with TestClient(app) as c:
        r = c.post("/v1/ingest", json={"limit": 5}, headers={"X-Admin-Token": "anything"})
        assert r.status_code == 403


def test_ingest_post_accepts_202_and_progress_returns_counts(
    client: TestClient,
    fake_ingest_repo: FakeIngestRepo,
    fake_queue: FakeQueue,
):
    r = client.post(
        "/v1/ingest",
        json={"limit": 10},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert r.status_code == 202
    body = r.json()
    assert body["queued"] == 2
    assert body["job_id"]
    assert body["status_url"] == f"/v1/ingest/{body['job_id']}"
    assert len(fake_queue.enqueued) == 2

    # Progress endpoint must not require X-Admin-Token
    prog = client.get(body["status_url"])
    assert prog.status_code == 200
    pbody = prog.json()
    assert pbody["job_id"] == body["job_id"]
    assert pbody["queued"] == 2
    assert pbody["running"] == 0
    assert pbody["done"] == 0
    assert pbody["failed"] == 0
    assert pbody["finished"] is False


def test_ingest_post_nothing_to_do_returns_200(
    client: TestClient,
    fake_ingest_repo: FakeIngestRepo,
    fake_queue: FakeQueue,
):
    fake_ingest_repo.known.update({"a" * 64, "b" * 64})
    r = client.post(
        "/v1/ingest",
        json={"limit": 10},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert r.status_code == 200
    assert r.json()["job_id"] is None
    assert r.json()["queued"] == 0
    assert fake_queue.enqueued == []


def test_ingest_post_redis_unavailable_returns_503(
    client: TestClient,
    fake_ingest_repo: FakeIngestRepo,
    fake_queue: FakeQueue,
):
    fake_queue.fail = True
    r = client.post(
        "/v1/ingest",
        json={"limit": 10},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert r.status_code == 503
    assert "Redis" in r.json()["detail"]
    # Job must be cleaned up when Redis enqueue fails
    assert fake_ingest_repo.jobs == {}


def test_ingest_progress_unknown_job_is_404(client: TestClient):
    r = client.get("/v1/ingest/nonexistent-job-id")
    assert r.status_code == 404
    assert r.headers["content-type"] == "application/problem+json"


def test_ingest_dead_letter_returns_failed_items_and_retry_failed_queues(
    client: TestClient,
    fake_ingest_repo: FakeIngestRepo,
    fake_queue: FakeQueue,
):
    fake_ingest_repo.dead.append(
        {
            "item_id": 99,
            "job_id": "job-1",
            "status": "failed",
            "attempts": 3,
            "error": "parse: no_text_layer",
            "path": "data/raw/x/scan.pdf",
            "url": "https://example.com/scan.pdf",
            "source": "x",
            "sha256": "c" * 64,
            "record": {
                "path": "data/raw/x/scan.pdf",
                "url": "https://example.com/scan.pdf",
                "source": "x",
                "sha256": "c" * 64,
                "status": "downloaded",
            },
        }
    )

    # Dead-letter GET does not require admin token
    dl = client.get("/v1/ingest/dead-letter")
    assert dl.status_code == 200
    assert dl.json()["count"] == 1
    assert dl.json()["items"][0]["error"] == "parse: no_text_layer"

    # retry_failed queues dead-letter items
    r = client.post(
        "/v1/ingest",
        json={"limit": 10, "retry_failed": True},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert r.status_code == 202
    assert r.json()["queued"] == 1
    assert len(fake_queue.enqueued) == 1


def test_ingest_source_filter(client: TestClient):
    r = client.post(
        "/v1/ingest",
        json={"limit": 10, "source": "kubernetes-io"},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert r.status_code == 202
    assert r.json()["queued"] == 1


def test_worker_in_api_flag_controls_embedded_worker(monkeypatch):
    started = {"called": False}

    class DummyWorker:
        async def async_run(self):
            started["called"] = True

        async def close(self):
            return None

    monkeypatch.setattr("kubeguide.api.main.create_embedded_worker", lambda s: DummyWorker())

    s_off = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        worker_in_api=False,
        _env_file=None,
    )
    with TestClient(create_app(s_off)):
        pass
    assert started["called"] is False

    s_on = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        worker_in_api=True,
        _env_file=None,
    )
    with TestClient(create_app(s_on)):
        pass
    assert started["called"] is True


def test_embedded_worker_recovers_after_temporary_redis_failure(monkeypatch):
    workers_created: list[object] = []

    class FlakyWorker:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.closed = False
            self.ran = False

        async def async_run(self):
            self.ran = True
            if self.idx < 3:
                raise ConnectionError(f"Error 111 attempt {self.idx}")

        async def close(self):
            self.closed = True

    def factory(_settings):
        w = FlakyWorker(len(workers_created) + 1)
        workers_created.append(w)
        return w

    monkeypatch.setattr("kubeguide.api.main.create_embedded_worker", factory)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_BASE_DELAY", 0.005)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_MAX_DELAY", 0.02)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_MAX_RETRIES", 5)

    s_on = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        worker_in_api=True,
        _env_file=None,
    )
    with TestClient(create_app(s_on)):
        deadline = time.monotonic() + 2.0
        while len(workers_created) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)

    assert len(workers_created) == 3
    assert all(w.ran and w.closed for w in workers_created)


def test_embedded_worker_shuts_down_cleanly_during_retry_backoff(monkeypatch):
    events = {"attempts": 0, "closed": 0}

    class FailingWorker:
        async def async_run(self):
            events["attempts"] += 1
            raise ConnectionError("Error 111 connecting to redis:6379")

        async def close(self):
            events["closed"] += 1

    monkeypatch.setattr("kubeguide.api.main.create_embedded_worker", lambda _s: FailingWorker())
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_BASE_DELAY", 10.0)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_MAX_DELAY", 10.0)

    s_on = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        worker_in_api=True,
        _env_file=None,
    )
    t0 = time.monotonic()
    with TestClient(create_app(s_on)):
        deadline = time.monotonic() + 1.0
        while events["attempts"] < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
    elapsed = time.monotonic() - t0

    assert events["attempts"] == 1
    assert events["closed"] == 1
    assert elapsed < 2.0


def test_embedded_worker_stops_after_bounded_retries(monkeypatch):
    attempts = {"count": 0, "closed": 0}

    class AlwaysFailingWorker:
        async def async_run(self):
            attempts["count"] += 1
            raise ConnectionError("Error 111 permanent")

        async def close(self):
            attempts["closed"] += 1

    monkeypatch.setattr(
        "kubeguide.api.main.create_embedded_worker", lambda _s: AlwaysFailingWorker()
    )
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_BASE_DELAY", 0.002)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_MAX_DELAY", 0.005)
    monkeypatch.setattr("kubeguide.api.main.EMBEDDED_WORKER_MAX_RETRIES", 2)

    s_on = Settings(
        app_env="ci",
        database_url="postgresql://localhost:5432/unused",
        worker_in_api=True,
        _env_file=None,
    )
    with TestClient(create_app(s_on)):
        deadline = time.monotonic() + 2.0
        while attempts["count"] < 3 and time.monotonic() < deadline:
            time.sleep(0.01)

    assert attempts["count"] == 3
    assert attempts["closed"] == 3


def test_ingest_summary_endpoint_returns_observability_counts(
    client: TestClient,
    fake_ingest_repo: FakeIngestRepo,
):
    client.post(
        "/v1/ingest",
        json={"limit": 2},
        headers={"X-Admin-Token": "test-admin-token"},
    )
    fake_ingest_repo.dead.append({"item_id": 99, "error": "parse: empty"})

    res = client.get("/v1/ingest/summary")
    assert res.status_code == 200
    body = res.json()
    assert body["jobs"] == 1
    assert body["items"]["queued"] == 2
    assert body["parse_failures"] == 1
    assert body["dead_letter_items"] == 1
