"""Smoke test script for verifying deployed service health, version and database."""

import argparse
import http.client
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

TRANSIENT_HTTP_STATUSES = frozenset({502, 503, 504})
DEFAULT_REQUEST_TIMEOUT = 15.0
DEFAULT_RETRY_INTERVAL = 5.0


def _parse_json_body(raw_bytes: bytes) -> dict[str, Any]:
    data = raw_bytes.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        return {"raw": data}
    return parsed if isinstance(parsed, dict) else {"raw": parsed}


def check_endpoint(
    url: str,
    description: str,
    timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> tuple[int, dict[str, Any]]:
    """Perform HTTP GET request and return (status_code, body); status 0 marks transport errors."""
    req = urllib.request.Request(url, headers={"User-Agent": "SmokeTest/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _parse_json_body(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, _parse_json_body(e.read())
    except (TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError) as e:
        return 0, {"error": f"{type(e).__name__}: {e}"}


def _is_transient_status(status: int) -> bool:
    return status == 0 or status in TRANSIENT_HTTP_STATUSES


def _describe_transient(status: int, body: dict[str, Any]) -> str:
    if status == 0:
        return f"transient connection error: {body.get('error', 'unknown')}"
    return f"transient HTTP {status}: {body}"


def _poll_until_ok(
    url: str,
    description: str,
    evaluate: Callable[[int, dict[str, Any]], tuple[bool, bool, str]],
    *,
    deadline: float,
    timeout: float,
    interval: float,
    request_timeout: float,
) -> dict[str, Any]:
    """Poll an endpoint until `evaluate` succeeds, fails permanently, or `deadline` expires."""
    while True:
        remaining = deadline - time.monotonic()
        req_timeout = min(request_timeout, max(1.0, remaining))
        status, body = check_endpoint(url, description, timeout=req_timeout)
        ok, retryable, detail = evaluate(status, body)
        if ok:
            print(detail)
            return body
        if not retryable:
            print(f"FAIL {description} -> {detail}")
            sys.exit(1)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"FAIL {description} -> timed out after {timeout:g}s ({detail})")
            sys.exit(1)

        print(f"waiting: {description} -> {detail}")
        time.sleep(min(interval, remaining))


def _evaluate_response(
    status: int,
    body: dict[str, Any],
    on_200: Callable[[dict[str, Any]], tuple[bool, bool, str]],
) -> tuple[bool, bool, str]:
    if status == 200:
        return on_200(body)
    if _is_transient_status(status):
        return False, True, _describe_transient(status, body)
    return False, False, f"permanent HTTP {status}: {body}"


def _evaluate_health(
    expect_version: str | None,
) -> Callable[[int, dict[str, Any]], tuple[bool, bool, str]]:
    def _on_200(body: dict[str, Any]) -> tuple[bool, bool, str]:
        ver = str(body.get("version", ""))
        if expect_version and ver != expect_version:
            seen = ver or "unknown"
            return False, True, f"200 version {seen}, expected {expect_version}"
        return True, False, f"ok /health -> 200, version {ver or 'unknown'}"

    return lambda status, body: _evaluate_response(status, body, _on_200)


def _evaluate_ready(status: int, body: dict[str, Any]) -> tuple[bool, bool, str]:
    def _on_200(parsed: dict[str, Any]) -> tuple[bool, bool, str]:
        if parsed.get("checks", {}).get("database", False):
            return True, False, f"ok /ready -> 200 {parsed}"
        return False, False, f"permanent readiness error (200): {parsed}"

    return _evaluate_response(status, body, _on_200)


def _evaluate_documents(status: int, body: dict[str, Any]) -> tuple[bool, bool, str]:
    return _evaluate_response(
        status,
        body,
        lambda _parsed: (True, False, "ok /v1/documents?limit=1 -> 200"),
    )


def run_smoke(
    url: str,
    *,
    expect_version: str | None = None,
    timeout: float = 300.0,
    interval: float = DEFAULT_RETRY_INTERVAL,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
) -> None:
    """Verify /health, /ready, and /v1/documents?limit=1 within a shared deadline."""
    base_url = url.rstrip("/")
    deadline = time.monotonic() + timeout

    _poll_until_ok(
        f"{base_url}/health",
        "/health",
        _evaluate_health(expect_version),
        deadline=deadline,
        timeout=timeout,
        interval=interval,
        request_timeout=request_timeout,
    )
    _poll_until_ok(
        f"{base_url}/ready",
        "/ready",
        _evaluate_ready,
        deadline=deadline,
        timeout=timeout,
        interval=interval,
        request_timeout=request_timeout,
    )
    _poll_until_ok(
        f"{base_url}/v1/documents?limit=1",
        "/v1/documents?limit=1",
        _evaluate_documents,
        deadline=deadline,
        timeout=timeout,
        interval=interval,
        request_timeout=request_timeout,
    )
    print("Smoke test passed")


def main() -> None:
    parser = argparse.ArgumentParser(description="Smoke test a deployed KubeGuide service.")
    parser.add_argument(
        "url",
        help="Base URL of the deployed application (e.g. https://kubeguide.onrender.com)",
    )
    parser.add_argument("--expect-version", help="Expected git commit SHA in /health")
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Maximum seconds to wait for version rollout",
    )
    args = parser.parse_args()
    run_smoke(args.url, expect_version=args.expect_version, timeout=args.timeout)


if __name__ == "__main__":
    main()
