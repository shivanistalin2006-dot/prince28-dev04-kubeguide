# KubeGuide

[![CI](https://github.com/shivanistalin2006-dot/prince28-dev04-kubeguide/actions/workflows/ci.yml/badge.svg)](https://github.com/shivanistalin2006-dot/prince28-dev04-kubeguide/actions/workflows/ci.yml)
[![Live](https://img.shields.io/website?url=https%3A%2F%2Fkubeguide.onrender.com%2Fhealth&label=live)](https://kubeguide.onrender.com/docs)
[![Uptime (30 days)](https://img.shields.io/uptimerobot/ratio/m804757931-c4d447810b7c94d8d78915f7)](https://kubeguide.onrender.com/health)

**Live:** https://kubeguide.onrender.com · [API docs](https://kubeguide.onrender.com/docs) · [health](https://kubeguide.onrender.com/health)

A Kubernetes assistant for on-call engineers that explains errors, objects and kubectl output from the official docs for the cluster's version.

**Status:** Week 1 complete · live at https://kubeguide.onrender.com.

### Live Endpoints
- **Base URL / Docs Redirect:** `https://kubeguide.onrender.com/` (auto-redirects to interactive Swagger UI)
- **Interactive OpenAPI Documentation:** `https://kubeguide.onrender.com/docs`
- **Liveness probe:** `https://kubeguide.onrender.com/health` (returns JSON status, app, env, and git_sha)
- **Readiness probe:** `https://kubeguide.onrender.com/ready` (verifies live database connectivity)
- **Documents API:** `https://kubeguide.onrender.com/v1/documents`
- **Grounded Q&A API:** `POST https://kubeguide.onrender.com/v1/ask` (cited Kubernetes answers with router, `ASK_MIN_SCORE=0.65`, strict grounding refusals, JSON + SSE streaming)
- **Chat API:** `https://kubeguide.onrender.com/v1/chat` (streaming SSE and JSON responses)
- **LLM Status:** `https://kubeguide.onrender.com/v1/llm/status` (primary/fallback circuit breaker status)
- **Usage & Bill:** `https://kubeguide.onrender.com/v1/usage` (daily calls, token usage, and INR cost)
- **Ingestion Queue & Dead-Letter:** `POST /v1/ingest` (`X-Admin-Token` required), `GET /v1/ingest/summary`, `GET /v1/ingest/dead-letter`, `GET /v1/ingest/{job_id}`

### Documentation & Guides
- [Architecture & Design](docs/ARCHITECTURE.md): System components, dataflow, and reliability model.
- [SRE Incident Runbook](docs/RUNBOOK.md): Fast diagnostic workflows for CrashLoopBackOff, ImagePullBackOff, and OOMKilled.
- [API Reference Guide](docs/API_GUIDE.md): Endpoints, response schemas, and curl examples.
- [Contributing Guide](docs/CONTRIBUTING.md): Local development, test execution, and code style.
- [Dataset Report](DATASET.md): Corpus sources, licensing, and manifest summary.
- [Capacity Plan](docs/CAPACITY.md): Token counts and database headroom projections.


## Who it's for
Site reliability engineer at a Chennai logistics startup who is on call for three Kubernetes clusters.

## The problem
On-call engineers troubleshoot recurring issues such as CrashLoopBackOff and ImagePullBackOff during production incidents. Official documentation is extensive, making it difficult to locate root causes quickly under pressure. In addition, breaking API changes between Kubernetes versions can cause unexpected failures. Effective debugging requires aligning exact cluster versions with relevant documentation and kubectl diagnostic outputs.

## Data sources
kubernetes/website docs (concepts, tasks, reference), release notes and deprecated API migration guide for the last 4 minor versions.
- https://github.com/kubernetes/website
- https://kubernetes.io/docs/reference/using-api/deprecation-guide/
- Terms: Kubernetes docs CC BY 4.0.

## Hardest problem (my interview story)
Version skew and troubleshooting: answers must respect the cluster version and removed APIs, and troubleshooting needs both the user's kubectl output and the right docs, step by step.

## Signature feature
Error decoder: paste 'kubectl describe' output or an event and get a cause tree with doc links.

## Target metric
Right root cause in the top 2 for 80%+ of 30 broken-cluster scenarios.

## Run it locally
```bash
uv sync
cp .env.example .env  # Windows: copy .env.example .env
uv run alembic upgrade head
uv run python scripts/load_db.py
uv run uvicorn kubeguide.api.main:create_app --factory --reload
```
Then open http://localhost:8000/docs

## Checks
```bash
uv run pytest
uv run ruff check .
```

## Run locally in one command

You need Docker Desktop running. From a fresh clone:

```bash
docker compose up --build
```

This starts Postgres (with pgvector), Redis, runs the migrations and loads the sample data once, then starts the API.

- API docs: http://localhost:8000/docs
- Liveness: http://localhost:8000/health
- Readiness (checks the database): http://localhost:8000/ready

Stop with `Ctrl+C`, then `docker compose down`. Add `-v` to also delete the database volume.

## Develop and test

| Task | Mac / Linux | Windows |
|---|---|---|
| Run the API with reload | `make dev` | `uv run poe dev` |
| Unit tests (no network) | `make test` | `uv run poe test` |
| Integration tests (needs `docker compose up`) | `make test-integration` | `uv run poe test-integration` |
| Coverage report | `make cov` | `uv run poe cov` |
| Lint and format check | `make lint` | `uv run poe lint` |
| Corpus integrity & coverage audit | — | `uv run python scripts/corpus_audit.py` |
| 30-scenario local citation benchmark | — | `uv run python scripts/eval_scenarios.py` |
| Offline chunk quality comparison | — | `uv run python scripts/eval_chunks.py` |

### D11 Chunking, Evaluation & Production Prerequisites
- **Chunking strategies ([`chunk.py`](src/kubeguide/ingest/chunk.py)):** Supports `structure` (default, heading-aware with small-to-big parents up to `1,200` tokens and intact tables/code blocks up to `3 * max_tokens`) and `fixed` (`400`-token overlapping windows).
- **Offline quality evaluation ([`chunk_eval.py`](src/kubeguide/ingest/chunk_eval.py), `scripts/eval_chunks.py`):** Deterministically evaluates chunk sizes, parent-child links, empty/duplicate chunks, sentence-boundary preservation (`74.9%` `structure` vs `5.1%` `fixed` on `404` local parseable docs), and page coverage (`100.0%`) without LLM or database calls.
- **Metadata validation & observability ([`chunks.py`](src/kubeguide/db/chunks.py), [`ingest.py`](src/kubeguide/workers/ingest.py)):** Preserves available `external_id`, `source_url`, `doc_type`, and `k8s_versions` without inventing missing versions; logs chunk counts, duration (`duration_ms`), idempotent skips, and categorized errors without secrets.
- **Production operations (manual against Neon & Render):** Apply `python -m uv run alembic upgrade head`, run `scripts/chunk_corpus.py --strategy structure` and `--strategy fixed`, refresh live metrics via `scripts/chunk_stats.py`, and smoke-test live ingestion with `scripts/ingest.py --limit 1 --url https://kubeguide.onrender.com`.
