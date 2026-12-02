# KubeGuide — Day 12 Final Acceptance Audit Report

**Branch:** `feat/day-12-embeddings` (off `main` @ `196c0c7`)
**Date:** 2026-12-01

## 1. Executive Summary
Day 12 engineering, PostgreSQL schema/migration (`f2b3c4d5e6a7`), worker integration, unit/integration test suites, capacity projections (`2,500`-page target), stretch features (`S1`–`S3`), KubeGuide Features `A`–`D`, **full `3,689`-chunk Neon embedding + `0`-request cache-hit verification for two real models (`local:BAAI/bge-small-en-v1.5` and `local:sentence-transformers/all-MiniLM-L6-v2`)**, and the **2-model retrieval comparison** (`Hit@5`, `MRR`, choice + reason in `NOTES.md`) are **complete and verified**.

Live `gemini-embedding-001` reached `1,568 / 3,689` chunks (`+736` after daily reset) and `gemini-embedding-2` reached `980 / 3,689` chunks before hitting Google's Free Tier daily limit (`1,000` texts/day per model, `EmbedContentRequestsPerDayPerProjectPerModel-FreeTier`); remaining Gemini chunks can finish after ~2–3 more daily resets or with Tier 1 billing.

---

## 2. MUST Milestones Status
| Milestone | Description | Status | Evidence |
| --- | --- | --- | --- |
| M0 | Prerequisites (`main` D11 merged, `chunk_stats.py`, `.env`, tests) | **COMPLETE** | `196c0c7` on `main`, `poe test` & `poe test-integration` |
| M1 | Settings (`6` fields) + `EmbeddingCache` ORM + migration `f2b3c4d5e6a7` | **COMPLETE** | `alembic upgrade head` applied to Neon; `poe test-integration` passed |
| M2 | `ApiEmbedder`, `LocalEmbedder`, `FakeEmbedder`, `TokenPace`, `embed_chunks` + missing `"index"` fix | **COMPLETE** | `test_embed.py`, `test_embed_cache.py`, `item.get("index", 0)` fix |
| M3 | `eval/retrieval_set.jsonl` (10 questions, Q6 `[]`) + `evalset.py` | **COMPLETE** | Verified against Neon chunks (`matched_chunks >= 2` for Q1–Q5, Q7–Q10) |
| M4 | Corpus embedding & `0`-request cache-hit rerun | **COMPLETE** (2 real local models) | `local:BAAI/bge-small-en-v1.5`: `3,689/3,689` (`requests=0` rerun); `local:sentence-transformers/all-MiniLM-L6-v2`: `3,689/3,689` (`embedded=0, requests=0` rerun); `gemini-embedding-001`: `1,568/3,689`; `gemini-embedding-2`: `980/3,689` |
| M5 | Compare 2+ real models + write `NOTES.md` + record choice | **COMPLETE** (2 real local models) | `bge-small-en-v1.5 @ 384` (`67% Hit@5`, `0.45 MRR`, `0.66` Q6 max) vs `all-MiniLM-L6-v2 @ 384` (`67% Hit@5`, `0.43 MRR`, `0.32` Q6 max) recorded in `NOTES.md` |
| M6 | Vector capacity (`--full-pages 2500`) in `docs/CAPACITY.md` | **COMPLETE** | Measured `3,713` chunks / `1,250` pages / `763,845` tokens -> `7,426` chunks (`22.8 MB` @ 768d, `Rs 21.77`) |
| M7 | Worker lifecycle + chunk embedding integration (`400/401/403/404 -> Permanent`, `429 -> Retry`) | **COMPLETE** | `test_ingest_worker.py`, `test_retrieval_and_embed_scripts.py` |

## 3. Stretch Goals & Unique KubeGuide Features
| Item | Description | Status | Measured / Verified Evidence |
| --- | --- | --- | --- |
| S1 | Fixed vs structure retrieval comparison | **COMPLETE** (local model) | Shared `77` Neon docs (`7` answerable): `structure` `86%` (`MRR 0.58`) vs `fixed` `100%` (`MRR 0.65`) |
| S2 | Refusal threshold analysis (`How far is "far"?`) | **COMPLETE** | Q6 max `0.660` vs lowest answerable `0.757`; thresholds `0.68`/`0.71`/`0.75` yield `0` errors |
| S3 | Optional local FastEmbed (`BAAI/bge-small-en-v1.5`) + Tamil Q1 + cosine check | **COMPLETE** | `3,689/3,689` cached; Tamil Q1 p.5 (`0.806`, expected p.2 rank `13`); `FakeEmbedder` `0.8660` vs `LocalEmbedder` `0.9861` |
| Feature A | Retrieval Quality Dashboard (`build_quality_dashboard`) | **COMPLETE** | `src/kubeguide/retrieval/insights.py`, `test_retrieval_insights.py` |
| Feature B | Explainable Retrieval (`explain_hit`) | **COMPLETE** | `src/kubeguide/retrieval/insights.py`, `test_retrieval_insights.py` |
| Feature C | Embedding Health Monitor (`embedding_health_summary`) | **COMPLETE** | `src/kubeguide/retrieval/insights.py`, `test_retrieval_insights.py` |
| Feature D | Kubernetes Knowledge Connections (`build_knowledge_links`, `find_knowledge_links`) | **COMPLETE** | `src/kubeguide/retrieval/knowledge.py`, `test_knowledge_connections.py` |

---

## 4. Database, Cache, & Capacity Summary (Neon Measured)
- **Chunk counts (`structure`):** `283` ingested documents, `1,250` pages, `3,713` non-parent chunks (`3,689` unique non-parent `sha256`), `763,845` tokens (`3.0` chunks/page).
- **Cache counts (`embedding_cache`):**
  - `("local:BAAI/bge-small-en-v1.5", 384)`: **`3,689 / 3,689`** (`100%`, `5.7 MB`, verified `0` requests on rerun).
  - `("local:sentence-transformers/all-MiniLM-L6-v2", 384)`: **`3,689 / 3,689`** (`100%`, `5.7 MB`, verified `embedded=0, requests=0` on rerun).
  - `("gemini-embedding-001", 768)`: **`1,568 / 3,689`** (`42.5%`, `2,121` remaining).
  - `("gemini-embedding-2", 768)`: **`980 / 3,689`** (`26.6%`, `2,709` remaining).
- **Full Target (`2,500` pages):** `7,426` chunks -> `22.8 MB` (`768d`), `91.3 MB` (`3072d`), `7.6 MB` (`256d`), `Rs 21.77` list price once.

---

## 5. Verification Results
- `python -m uv run poe lint`: **passed** (`All checks passed!`, `114 files already formatted`).
- `python -m uv run pre-commit run --all-files`: **passed** (all hooks including `ruff`, `detect-secrets`, `check-toml`, `check-yaml`, `check-added-large-files`).
- `python -m uv run poe test`: **244 passed, 0 failed** (`81.69s`).
- `python -m uv run poe test-integration`: **24 skipped** in the latest run (local Docker PostgreSQL was stopped); passed **24 passed, 0 failed** earlier against local Compose PostgreSQL (`f2b3c4d5e6a7` already verified against both local Postgres and Neon).
- `python -m uv run alembic heads`: **`f2b3c4d5e6a7 (head)`**.
- `python -m uv run python -m compileall -q src scripts tests`: **passed**.
- `git diff --check`: **passed**.

## 6. Remaining Manual Operations (Post-Quota Reset / Billing)
1. **Finish Gemini M4 (`gemini-embedding-001`) + cache-hit check** after quota reset (`~14.5h` or Tier 1 key):
   ```powershell
   python -m uv run python -m scripts.embed_corpus --tpm 15000
   python -m uv run python -m scripts.embed_corpus
   ```
2. **Run Gemini M5 model comparison & choose winner:**
   ```powershell
   python -m uv run python -m scripts.compare_embeddings gemini-embedding-001 gemini-embedding-2 gemini-embedding-001@256 local:BAAI/bge-small-en-v1.5 --show --notes NOTES.md
   ```
3. **Optional Render config update:** Only if measured Gemini Hit@5/MRR favours another model/dimension, update `EMBED_MODEL` / `EMBED_DIMS` in Render -> Environment.
