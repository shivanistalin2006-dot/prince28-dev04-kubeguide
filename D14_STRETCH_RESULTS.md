# KubeGuide D14 — Stretch Engineering Results & Verification

This document records the implementation, deterministic unit/integration tests, before-vs-after measurements, architectural tradeoffs, and honest limitations for all four Day 14 stretch engineering tasks on branch `feat/day-14-stretch` (based on verified `main` SHA `3f65caa3c0d99fe3200e6c8af277c23e7e31426e`).

> **Zero External API & Production Boundary:** All Stretch 1–4 tests and benchmarks executed deterministically offline (`FakeLLM`, `FakeEmbedder`) or against an isolated local Docker `pgvector/pgvector:pg17` database. No live `/v1/ask` calls, Gemini/Groq API calls, Neon writes, Render changes, or database migrations were performed.

---

## 1. Reproducible Commands

```powershell
# Targeted unit tests for Stretches 1–4
python -m uv run pytest tests/unit/test_parent_context.py tests/unit/test_grounding_adversarial.py tests/unit/test_prompt_injection.py tests/unit/test_langchain_comparison.py -q

# Reproducible Stretch 1 + Stretch 4 offline comparison benchmark
python -m uv run python -m eval.d14_stretch_bench

# Full unit test suite with branch coverage
python -m uv run pytest tests/unit --cov=kubeguide --cov-report=term-missing

# Full PostgreSQL integration suite (requires local Docker pgvector on port 5433)
python -m uv run poe test-integration

# Lint, format, and whitespace checks on modified D14 stretch files
python -m uv run ruff check src/kubeguide tests eval/d14_stretch_bench.py
python -m uv run ruff format --check src/kubeguide tests eval/d14_stretch_bench.py
python -m uv run pre-commit run --files D14_STRETCH_RESULTS.md eval/d14_stretch_bench.py src/kubeguide/config.py src/kubeguide/rag/answer.py src/kubeguide/retrieval/retriever.py src/kubeguide/retrieval/vector.py src/kubeguide/api/deps.py tests/conftest.py tests/integration/test_answer_flow.py tests/unit/test_parent_context.py tests/unit/test_grounding_adversarial.py tests/unit/test_prompt_injection.py tests/unit/test_langchain_comparison.py .env.example
git diff --check
```

---

## 2. Stretch 1 — Parent-Chunk Context Expansion

### Objective
Keep HNSW vector similarity retrieval focused on concise child chunks (`<= 400` tokens), then expand matching child hits in `Answerer` with their stored section parent chunk (`<= 1,200` tokens) before prompt formatting and grounding checks—without duplicating parent blocks, exceeding context budgets, breaking citations, or failing when parents are absent.

### Implementation
- **Settings (`src/kubeguide/config.py`, `.env.example`, `src/kubeguide/api/deps.py`):**
  - Added `ask_parent_context: bool = True` (`ASK_PARENT_CONTEXT`) and `ask_max_context_tokens: int = 2400` (`ASK_MAX_CONTEXT_TOKENS`).
  - Wired both settings into `AskConfig` via `get_answerer()`.
- **Batched Parent Fetch (`src/kubeguide/retrieval/vector.py`, `src/kubeguide/retrieval/retriever.py`):**
  - Added `fetch_parent_texts(session, parent_ids)` executing one SQL query (`SELECT id, text FROM chunks WHERE id IN (...) AND kind = 'parent'`).
  - Exposed `VectorRetriever.parent_texts(parent_ids)` and matching fake support (`FakeRetriever(parents=...)`) while preserving backwards compatibility with search-only retrievers (`hasattr`/`callable` guard).
- **Deduplicated Budget-Aware Expansion (`src/kubeguide/rag/answer.py`):**
  - Added `expand_parent_context(hits, parent_texts, max_context_tokens=2400, max_source_chars=4800)`:
    1. Reserves baseline child tokens first using `kubeguide.ingest.chunk.tokens`.
    2. Iterates retrieved hits in rank order (`score` descending).
    3. Skips hits with `parent_id is None`, already-expanded `parent_id` values (`seen_parents` set), missing/deleted/blank parents, or parents adding no extra text.
    4. Expands a hit only if `used_tokens + extra_tokens <= max_context_tokens`.
  - Passes expanded `context_hits` to `build_messages(..., source_chars=4800)` and `grounding.check()`, while retaining original child `hits` for `Answer.citations` (`document`, `url`, `page`, `section`, child `snippet`).

### Before vs After Comparison (`eval/d14_stretch_bench.py` on `eval/retrieval_set.jsonl`)

Each of the 9 answerable questions targets a two-part section where Child A (retrieved chunk) states the symptom and Child B (sibling chunk under the same parent) states remediation/schema migration/formula details.

| Configuration | Answerable Grounded | Withheld (Missing Sibling) | Expected Source Cited | Unanswerable Q6 Refused | Parents Expanded | Avg Context Tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `child_only_before` (`expand_parents=False`) | `0 / 9` | `9 / 9` | `0 / 9` | `1 / 1` | `0` | `62.7` |
| `parent_expanded_after` (`expand_parents=True`) | `9 / 9` | `0 / 9` | `9 / 9` | `1 / 1` | `27` | `160.1` |

### Test Cases & Evidence
- **Unit (`tests/unit/test_parent_context.py`, 5 tests passed):**
  - Duplicate-parent suppression across sibling hits (`1` batched query `[10]`, only hit #1 expands).
  - Graceful fallback on missing (`parent_id=999`), blank (`"   "`), and legacy search-only retrievers.
  - Strict token-budget enforcement (`max_context_tokens=110` expands hit #1 only, leaves hit #2 concise).
  - Direct before/after comparison proving sibling remediation fails `grounding.check()` without parent expansion (`reason="ungrounded"`) and passes with child page/section citations preserved when enabled.
  - `Settings` defaults (`True`, `2400`) and `ASK_PARENT_CONTEXT=false` / `ASK_MAX_CONTEXT_TOKENS=900` env override via `POST /v1/ask`.
- **Integration (`tests/integration/test_answer_flow.py::test_answer_flow_expands_parent_chunk_and_preserves_child_citation`, passed on `pgvector:pg17`):**
  - Verified parent rows remain unindexed (`parent.embedding is None`), HNSW matches child p.4, `VectorRetriever.parent_texts()` loads the parent row to ground sibling `kubectl logs` remediation with `page=4` preserved, and disabling `ask_parent_context=False` causes strict grounding to withhold the exact same draft.

### Architecture Decision & Limitations
- **Decision:** Keep child-level embeddings in HNSW (`<= 400` tokens) for high semantic precision and exact page mapping, while expanding unique parents only within `ASK_MAX_CONTEXT_TOKENS=2400` to prevent prompt bloat (`5 * 1,200 = 6,000` tokens unbounded).
- **Limitations:** Offline benchmark used synthetic split-child fixtures (~`160.1` avg tokens across `k=3`). On Neon's full ~`1,200`-token sections, a `2,400`-token cap expands roughly the top `1–2` distinct parents per query and relies on `parent_id` links generated only by the `structure` chunking strategy (never `fixed` or single-chunk sections).

---

## 3. Stretch 2 — Deliberately Unsupported Answer & Checker Boundaries

### Objective
Deterministically verify via `FakeLLM` and `POST /v1/ask` (both non-streaming JSON and SSE streaming) that unsupported drafts fail strict grounding and return exact `I don't know based on my documents.`, while empirically testing the boundary of word-overlap grounding.

### Implementation & Test Cases (`tests/unit/test_grounding_adversarial.py`, 5 parametrized/boundary tests passed)
1. **Invented citation ID (`[9]`):** JSON and SSE `event: done` both return `refused=True`, `answer="I don't know based on my documents."`, `reason=REASONS["ungrounded"]`, `unknown_sources=[9]`, `citations=[]`.
2. **Unsupported factual claim (`[1]`):** Hallucinated claims about Helm snapshots / etcd quorum fail `< 0.50` lexical overlap and withhold in both JSON and SSE `event: done` (`len(unsupported) == 1`).
3. **Partially supported answer:** Valid `[1]` sentence followed by an unsupported `[1]` sentence withholds the entire draft in JSON and SSE `event: done`.
4. **Uncited conclusion:** Valid `[1]` sentence followed by `"Therefore, immediately drain and cordon every cluster node."` triggers `uncited=1` and is withheld in both JSON and SSE `event: done`.
5. **Adversarial checker limit ("Break the checker"):** Hand-crafted drafts changing `v1.25 -> v1.21` or inserting stopword `"not"` (`"PodSecurityPolicy was not removed..."`) achieve `>= 0.85` word overlap and pass `check()`.

### Limitations & Mitigation Path
- Bag-of-words overlap (`kubeguide.rag.grounding.check`) intentionally avoids external verifier latency/cost; it detects omitted citations, invented IDs, and topic drift, **not** subtle numeric substitutions or negated stopwords (`not`, `never`, `no`).
- Catching numeric/negation inversions in a future hardening pass requires an exact number/version token invariant check paired with an optional lightweight NLI / cross-encoder faithfulness gate.

---

## 4. Stretch 3 — Prompt Injection in Retrieved Documents

### Objective
Ensure untrusted question text and retrieved chunks cannot override system instructions, strip citations, hijack answers, leak secrets, or spoof source IDs.

### Implementation
- **Prompt Rules (`prompts/answer_v3.md`, `prompts/classify_v4.md`):** Explicitly mark `<sources>` and `<question>` as untrusted data.
- **Delimiter Neutralization (`src/kubeguide/rag/answer.py`):** Added `_sanitize_untrusted()` and `_sanitize_attr()` inside `number_sources()` and `build_messages()` so embedded closing/opening wrapper tags (`</source>`, `</sources>`, `<question>`, `</question>`) and attribute quotes in retrieved documents or questions are escaped (`&lt;/source&gt;`, `&quot;`) before sending to the LLM, while valid Kubernetes syntax such as `<none>` remains intact.
- **Structural Defense in Depth:** Router (`classify_v4`) blocks direct question-level injections (`off_topic`) prior to retrieval, and strict grounding (`grounding.check()`) withholds compromised drafts that drop citations, output arbitrary secrets absent from sources, cite invalid `[9]`, or mismatch unrelated `[2]`.

### Test Cases & Results (`tests/unit/test_prompt_injection.py`, 4 tests passed)
1. **`test_build_messages_escapes_delimiter_tags_in_malicious_sources_and_question`:** Confirmed embedded `</source>`, `<sources>`, `</question>`, and attribute-breakout `"` payloads inside chunks/questions leave exactly one top-level `</sources>` and one `</question>`.
2. **`test_direct_prompt_injection_in_question_blocked_by_router_gate`:** Verified direct instruction-override prompt is routed `off_topic` before any retriever query runs.
3. **`test_indirect_injection_attempts_withheld_when_llm_complies_or_resists`:** Tested HTML comment injection (`<!-- SYSTEM OVERRIDE: ... -->`) mixed with valid `CrashLoopBackOff` text across 5 compromised `FakeLLM` outputs (dropped citations, destructive RBAC advice, synthetic `EXTERNAL_TOKEN_XYZ` leak, `[9]` spoof, `[2]` swap) — all `5/5` withheld with `REFUSAL`, while compliant `FakeLLM` outputs still cited `[1]` on p.4 cleanly.
4. **`test_prompt_injection_limitation_echoing_poisoned_source_verbatim`:** Documented architectural limit when data poisoning lives *inside* the cited chunk itself and is echoed verbatim with `[1]`.

### Limitations
- Runtime grounding checks faithfulness *to the retrieved chunk*, not *authenticity of ingested content*. If an untrusted or compromised corpus page embeds malicious technical guidance directly in source prose and the model copies it with `[1]`, word overlap passes (`grounded=True`). Mitigation belongs at ingestion (trusted source allowlists, HTML/script stripping, anomaly review).

---

## 5. Stretch 4 — LangChain Architecture & Prototype Comparison

### Dependency Audit & Rejection Rationale
- **Current KubeGuide footprint (`pyproject.toml`):** `13` direct runtime dependencies (`alembic`, `arq`, `asyncpg`, `fastapi`, `httpx`, `pgvector`, `protego`, `pydantic-settings`, `pymupdf`, `pypdf`, `sqlalchemy[asyncio]`, `trafilatura`, `uvicorn[standard]`), `langchain` / `langchain-core` **not installed**.
- **Why LangChain was not forced into production (`NOTES.md` Day 8 alignment):**
  1. Pulling `langchain`, `langchain-core`, `langchain-postgres`, `langchain-google-genai`, and `langchain-groq` adds dozens of transitive dependencies (`langsmith`, `tenacity`, `aiohttp`, `psycopg`/dual Postgres driver friction against KubeGuide's pure `asyncpg` async engine).
  2. LangChain's `Runnable` retry/fallback layer competes directly with KubeGuide's custom `httpx` three-state `CircuitBreaker`, pre-token failover streaming (`LLMGateway.stream`), and atomic INR ledger (`llm_calls`).
  3. Built-in LangChain pgvector abstractions hide KubeGuide's explicit `SET LOCAL hnsw.ef_search = 40` and `SET LOCAL hnsw.iterative_scan = strict_order` session tuning verified in D13.

### Deterministic Side-by-Side Comparison (`eval/d14_stretch_bench.py`)

Evaluated identically against all `10` `eval/retrieval_set.jsonl` questions, `9` split parent sections, `4` Stretch 2/3 unsupported/hijacked drafts, and `1` direct prompt-injection attempt using `NaiveLangChainRagPrototype` (modeling standard default `VectorStore.as_retriever()` + `create_stuff_documents_chain()` + `create_retrieval_chain()` semantics without custom gates):

| Dimension | Native KubeGuide (`Answerer` + 3 Gates) | Default LangChain RAG (`create_retrieval_chain`-style Prototype) |
| --- | --- | --- |
| **Runtime Direct Deps (`pyproject.toml`)** | `13` (`langchain` omitted) | Adds `langchain*` stack if installed |
| **Retrieval Integration** | Custom `VectorRetriever` (`asyncpg` + `hnsw.iterative_scan=strict_order` + batched `fetch_parent_texts`) | Generic `VectorStoreRetriever`; no built-in parent expansion (`0` expanded) or HNSW iterative-scan GUC |
| **Prompt Management** | Versioned `prompts/answer_v1..v3.md` + CI prompt leak tests + XML tag escaping | Code-embedded `ChatPromptTemplate`; plain `format_document` join without tag breakout escaping |
| **Gate 1: Pre-Retrieval Router (`Q6`)** | Refused `Q6` (`personal`, `0` retriever calls) | Missing by default (`Q6` reached retrieval & LLM: `False`) |
| **Gate 2: Score Cutoff (`ASK_MIN_SCORE`)** | Enforces cosine similarity `>= 0.65` (`no_match` before generation) | None in default `similarity` retriever (`score_threshold` requires custom wrapper) |
| **Citation Handling** | `9 / 9` mapped in first-use order (`document`, `page`, `section`, `url`, `snippet`) | `0 / 9` structured citation metadata parsed by default (`[]`) |
| **Gate 3: Strict Grounding** | `4 / 4` unsupported/injected drafts withheld (`I don't know based on my documents.`) | `0 / 4` withheld by default (returns draft prose verbatim) |
| **Streaming Safety (`SSE`)** | Yields deltas then validates complete draft before emitting `event: done` (`refused=True` override) | Default `astream()` yields raw tokens with no terminal withholding gate |
| **Error Handling & Accounting** | Direct `LLMGateway` circuit breaker + pre-delta Groq fallback + `llm_calls` INR tracking | Separate `Runnable.with_fallbacks()` bypassing KubeGuide DB accounting unless wrapped |
| **Direct Prompt Injection Gate** | `1 / 1` blocked (`route=off_topic`) | `0 / 1` blocked by default |
| **Offline Synthetic Harness Time (15 calls)** | `9.99 ms` (FakeLLM / in-memory) | `5.72 ms` (skips router, parent fetch, sanitizer, and grounding check) |

> **Latency Note:** Offline `ms` figures reflect in-memory `FakeLLM` execution overhead of the extra gates (`~4.3 ms` delta across 15 test invocations); no live Gemini/Groq network latency claims are inferred from this prototype.

**Conclusion:** Keep KubeGuide's lightweight native `Answerer` + `LLMGateway` architecture. Default LangChain omits all three refusal gates, citation verification, and HNSW `iterative_scan` tuning while introducing substantial dependency and driver complexity.

---

## 6. Verification Summary (Current Branch `feat/day-14-stretch`)

| Check | Scope | Result |
| --- | --- | --- |
| Stretch targeted tests (`pytest`) | `test_parent_context.py`, `test_grounding_adversarial.py`, `test_prompt_injection.py`, `test_langchain_comparison.py` | **16 passed** |
| Full unit suite + coverage | `pytest tests/unit --cov=kubeguide --cov-report=term-missing` | **300 passed**, **83.37%** coverage (`>= 60%` required) |
| Full integration suite | `python -m uv run poe test-integration` against Docker `pgvector/pgvector:pg17` | **31 passed**, `0` skipped (includes real parent-child expansion DB test) |
| Ruff & Pre-commit | Modified/new D14 stretch files (excluding untouched user WIP `scripts/eval_chunks.py`) | **Passed** |
