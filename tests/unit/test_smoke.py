"""Unit tests for scripts/smoke.py retry and deadline resilience."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import sys
import urllib.error
from typing import Any

import pytest

from scripts import smoke


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(url: str, code: int, body: dict[str, Any] | str) -> urllib.error.HTTPError:
    payload = (body if isinstance(body, str) else json.dumps(body)).encode("utf-8")
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=f"HTTP {code}",
        hdrs=email.message.Message(),
        fp=io.BytesIO(payload),
    )


def _install_fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    clock = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(smoke.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(smoke.time, "sleep", fake_sleep)
    return sleeps


def test_smoke_recovers_after_connection_error(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    attempts: list[str] = []

    def fake_urlopen(req, timeout=15):
        attempts.append(req.full_url)
        if req.full_url.endswith("/health"):
            if len(attempts) <= 2:
                raise urllib.error.URLError("connection refused")
            return _FakeResponse(200, {"status": "ok", "version": "abc123"})
        if req.full_url.endswith("/ready"):
            return _FakeResponse(200, {"status": "ready", "checks": {"database": True}})
        return _FakeResponse(200, {"items": [], "total": 0})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    smoke.run_smoke(
        "https://kubeguide.onrender.com",
        expect_version="abc123",
        timeout=30,
        interval=5,
    )

    out = capsys.readouterr().out
    assert "waiting: /health -> transient connection error" in out
    assert "ok /health -> 200, version abc123" in out
    assert "Smoke test passed" in out
    assert sleeps == [5, 5]


def test_smoke_recovers_after_request_timeout(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    health_calls = 0

    def fake_urlopen(req, timeout=15):
        nonlocal health_calls
        if req.full_url.endswith("/health"):
            health_calls += 1
            if health_calls == 1:
                raise TimeoutError("timed out")
            return _FakeResponse(200, {"status": "ok", "version": "sha1"})
        if req.full_url.endswith("/ready"):
            return _FakeResponse(200, {"status": "ready", "checks": {"database": True}})
        return _FakeResponse(200, {"items": []})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    smoke.run_smoke("https://kubeguide.onrender.com", timeout=30, interval=5)

    out = capsys.readouterr().out
    assert "waiting: /health -> transient connection error: TimeoutError: timed out" in out
    assert "ok /health -> 200, version sha1" in out
    assert "Smoke test passed" in out
    assert sleeps == [5]


def test_smoke_recovers_after_http_503(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    health_calls = 0

    def fake_urlopen(req, timeout=15):
        nonlocal health_calls
        if req.full_url.endswith("/health"):
            health_calls += 1
            if health_calls == 1:
                raise _http_error(req.full_url, 503, {"status": "booting"})
            return _FakeResponse(200, {"status": "ok", "version": "deadbeef"})
        if req.full_url.endswith("/ready"):
            return _FakeResponse(200, {"status": "ready", "checks": {"database": True}})
        return _FakeResponse(200, {"items": []})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    smoke.run_smoke(
        "https://kubeguide.onrender.com",
        expect_version="deadbeef",
        timeout=30,
        interval=5,
    )

    out = capsys.readouterr().out
    assert "waiting: /health -> transient HTTP 503" in out
    assert "Smoke test passed" in out
    assert sleeps == [5]


def test_smoke_fails_on_persistent_connection_failure_until_deadline(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    seen_urls: list[str] = []

    def fake_urlopen(req, timeout=15):
        seen_urls.append(req.full_url)
        raise urllib.error.URLError("network unreachable")

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(SystemExit) as exc:
        smoke.run_smoke(
            "https://kubeguide.onrender.com",
            expect_version="v1",
            timeout=12,
            interval=5,
        )

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "FAIL /health -> timed out after 12s (transient connection error:" in out
    assert sleeps == [5, 5, 2]
    assert all(url.endswith("/health") for url in seen_urls)


def test_smoke_fails_on_incorrect_version_until_deadline(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    seen_urls: list[str] = []

    def fake_urlopen(req, timeout=15):
        seen_urls.append(req.full_url)
        return _FakeResponse(200, {"status": "ok", "version": "old-sha"})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(SystemExit) as exc:
        smoke.run_smoke(
            "https://kubeguide.onrender.com",
            expect_version="new-sha",
            timeout=10,
            interval=5,
        )

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "waiting: /health -> 200 version old-sha, expected new-sha" in out
    assert "FAIL /health -> timed out after 10s (200 version old-sha, expected new-sha)" in out
    assert sleeps == [5, 5]
    assert all(url.endswith("/health") for url in seen_urls)


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_smoke_does_not_retry_permanent_http_4xx(monkeypatch, capsys, status_code):
    sleeps = _install_fake_clock(monkeypatch)
    calls = 0

    def fake_urlopen(req, timeout=15):
        nonlocal calls
        calls += 1
        if req.full_url.endswith("/health"):
            return _FakeResponse(200, {"status": "ok", "version": "v1"})
        if req.full_url.endswith("/ready"):
            return _FakeResponse(200, {"status": "ready", "checks": {"database": True}})
        raise _http_error(req.full_url, status_code, {"detail": "permanent error"})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(SystemExit) as exc:
        smoke.run_smoke(
            "https://kubeguide.onrender.com",
            expect_version="v1",
            timeout=30,
            interval=5,
        )

    assert exc.value.code == 1
    assert calls == 3
    assert sleeps == []
    out = capsys.readouterr().out
    assert f"FAIL /v1/documents?limit=1 -> permanent HTTP {status_code}" in out


def test_smoke_retries_ready_and_documents_on_transient_errors(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    counts = {"health": 0, "ready": 0, "docs": 0}

    def fake_urlopen(req, timeout=15):
        if req.full_url.endswith("/health"):
            counts["health"] += 1
            return _FakeResponse(200, {"status": "ok", "version": "v2"})
        if req.full_url.endswith("/ready"):
            counts["ready"] += 1
            if counts["ready"] == 1:
                raise _http_error(req.full_url, 502, "bad gateway")
            if counts["ready"] == 2:
                raise _http_error(req.full_url, 503, {"status": "unavailable"})
            return _FakeResponse(200, {"status": "ready", "checks": {"database": True}})
        counts["docs"] += 1
        if counts["docs"] == 1:
            raise http.client.RemoteDisconnected("peer closed connection")
        if counts["docs"] == 2:
            raise _http_error(req.full_url, 504, "gateway timeout")
        return _FakeResponse(200, {"items": [{"id": "doc-1"}]})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    smoke.run_smoke("https://kubeguide.onrender.com/", expect_version="v2", timeout=60, interval=5)

    out = capsys.readouterr().out
    assert counts == {"health": 1, "ready": 3, "docs": 3}
    assert sleeps == [5, 5, 5, 5]
    assert "waiting: /ready -> transient HTTP 502" in out
    assert "waiting: /ready -> transient HTTP 503" in out
    assert "waiting: /v1/documents?limit=1 -> transient connection error: RemoteDisconnected" in out
    assert "waiting: /v1/documents?limit=1 -> transient HTTP 504" in out
    assert "Smoke test passed" in out


def test_smoke_enforces_shared_deadline_across_endpoints(monkeypatch, capsys):
    sleeps = _install_fake_clock(monkeypatch)
    counts = {"health": 0, "ready": 0}

    def fake_urlopen(req, timeout=15):
        if req.full_url.endswith("/health"):
            counts["health"] += 1
            if counts["health"] <= 2:
                return _FakeResponse(200, {"status": "ok", "version": "old"})
            return _FakeResponse(200, {"status": "ok", "version": "target"})
        counts["ready"] += 1
        raise _http_error(req.full_url, 503, {"status": "unavailable"})

    monkeypatch.setattr(smoke.urllib.request, "urlopen", fake_urlopen)

    with pytest.raises(SystemExit) as exc:
        smoke.run_smoke(
            "https://kubeguide.onrender.com",
            expect_version="target",
            timeout=12,
            interval=5,
        )

    assert exc.value.code == 1
    assert counts == {"health": 3, "ready": 2}
    assert sleeps == [5, 5, 2]
    assert sum(sleeps) == 12
    out = capsys.readouterr().out
    assert "FAIL /ready -> timed out after 12s (transient HTTP 503" in out


def test_smoke_main_cli_preserves_arguments(monkeypatch):
    recorded: dict[str, Any] = {}

    def fake_run_smoke(url: str, *, expect_version: str | None = None, timeout: float = 300.0):
        recorded["url"] = url
        recorded["expect_version"] = expect_version
        recorded["timeout"] = timeout

    monkeypatch.setattr(smoke, "run_smoke", fake_run_smoke)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "smoke.py",
            "https://kubeguide.onrender.com",
            "--expect-version",
            "sha-xyz",
            "--timeout",
            "180",
        ],
    )

    smoke.main()

    assert recorded == {
        "url": "https://kubeguide.onrender.com",
        "expect_version": "sha-xyz",
        "timeout": 180,
    }
