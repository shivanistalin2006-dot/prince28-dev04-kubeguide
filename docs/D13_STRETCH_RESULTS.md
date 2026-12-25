# KubeGuide D13 — Advanced Retrieval Engineering Stretch Results

This report documents the reproducible engineering experiments performed for Day 13 (`pgvector 0.8.7`, HNSW cosine search on `chunks.embedding`) against KubeGuide's indexed corpus in Neon PostgreSQL (`3,713` non-parent `structure` chunks across `283` distinct chunked documents and `1,250` chunked pages; `763,845` tokens).

> **Zero-API Execution Boundary:** No Gemini embedding API calls, no database schema changes, no Alembic migrations, and no writes to `embedding_cache` or `chunks` were made during these experiments. Query vectors came either from stored `chunks.embedding` rows (Stretches 1–2) or from local CPU `LocalEmbedder` models scored against cached `embedding_cache` vectors (Stretch 3).

---

## 1. Reproducible Commands

```powershell
# Stretch 1: HNSW ef_search = 1, 10, 40, 100, 400 vs exact scan
python -m uv run python -u eval/index_bench.py --ef 1 10 40 100 400 --queries 50 --k 10 --seed 13 --notes NOTES.md

# Stretch 2: Metadata filter selectivity (~1%, ~5%, ~10%, ~30%, ~40%)
python -m uv run python -u -m eval.stretch_bench --section filters --queries 10 --k 10 --ef 40

# Stretch 3: No-keyword semantic troubleshooting evaluation (cached 384-d local models)
python -m uv run python -u -m eval.stretch_bench --section semantic --semantic-k 5

# Stretch 4: Float32 vs Halfvec storage and capacity projections
python -m uv run python -u -m eval.stretch_bench --section halfvec --target-pages 2500 --target-files 500
```

---

## 2. Stretch 1 — HNSW `ef_search` Performance Experiment

### Methodology
- **Fixed parameters:** `50` query vectors sampled deterministically (`seed = 13`) from the `3,713` indexed `structure` vectors (`strategy = 'structure'`), `k = 10`.
- **Ground truth:** `SET LOCAL enable_indexscan = off; SET LOCAL enable_bitmapscan = off;` forcing an exact sequential cosine scan (`<=>`) per query.
- **Configurations tested:** `hnsw.ef_search` in `{1, 10, 40, 100, 400}` over HNSW index `ix_chunks_embedding_hnsw` (`vector_cosine_ops`, `m = 16`, `ef_construction = 64`).

### Measured Results (`3,713` vectors, `50` queries, `k = 10`)

| Search | recall@10 | p95 ms (client WAN) | median ms (client WAN) |
| --- | ---: | ---: | ---: |
| Exact (no index) | 100% | 302.0 | 268.0 |
| HNSW, `ef_search = 1` | 10% | 284.6 | 266.5 |
| HNSW, `ef_search = 10` | 100% | 299.7 | 258.7 |
| HNSW, `ef_search = 40` | 100% | 279.2 | 258.4 |
| HNSW, `ef_search = 100` | 100% | 307.8 | 262.2 |
| HNSW, `ef_search = 400` | 100% | 291.0 | 265.0 |

> **Client WAN vs Server Execution Time:** End-to-end client timings include ~`255 ms` of TLS/network RTT per transaction to Neon, masking sub-millisecond server-side index scaling.

### Query Planner (`EXPLAIN ANALYZE`) Proof & Small-Corpus Behavior

**HNSW (`ef_search = 40`, cold buffer read vs warm shared buffers):**
```
Limit  (cost=873.56..917.07 rows=10 width=12) (actual time=109.419..114.263 rows=10.00 loops=1)
  Buffers: shared hit=160 read=242 dirtied=9
  ->  Index Scan using ix_chunks_embedding_hnsw on chunks  (cost=873.56..12263.50 rows=2618 width=12) (actual time=109.417..114.258 rows=10.00 loops=1)
        Order By: (embedding <=> '[...]'::vector)
        Filter: ((embedding IS NOT NULL) AND ((strategy)::text = 'structure'::text))
        Index Searches: 1
        Buffers: shared hit=160 read=242 dirtied=9
Planning Time: 2.061 ms
Execution Time: 114.338 ms   (0.219 ms when warm in shared buffers; 0.151 ms at ef_search = 1 returning 1 row)
```

**Exact Scan (`enable_indexscan = off, enable_bitmapscan = off`):**
```
Limit  (cost=1313.22..1313.24 rows=10 width=12) (actual time=916.801..916.804 rows=10.00 loops=1)
  Buffers: shared hit=10469 read=1867
  ->  Sort  (cost=1313.22..1319.76 rows=2618 width=12) (actual time=916.800..916.801 rows=10.00 loops=1)
        Sort Key: ((embedding <=> '[...]'::vector))
        Sort Method: top-N heapsort  Memory: 25kB
        ->  Seq Scan on chunks  (cost=0.00..1256.64 rows=2618 width=12) (actual time=0.032..915.209 rows=3713.00 loops=1)
              Filter: ((embedding IS NOT NULL) AND ((strategy)::text = 'structure'::text))
              Rows Removed by Filter: 1237
Execution Time: 916.831 ms
```

**Key Findings:**
1. **`ef_search = 1` failure mode:** `ef_search = 1` limits the HNSW candidate queue size to 1 (`rows=1.00 loops=1` returned for `LIMIT 10`), collapsing `recall@10` to `10%`.
2. **Optimal trade-off (`ef_search = 40`):** `ef_search` values `10, 40, 100, 400` all achieved `100%` recall@10 on `3,713` vectors, and `ef_search = 40` gave the lowest measured p95 (`279.2 ms`) and median (`258.4 ms`) latency while leaving `4x` headroom over `ef = 10` for filtered graph walks and corpus growth.
3. **Why small corpora prefer `Seq Scan`:** When `chunks` has only a few dozen or hundred rows (e.g., unit/integration tests or early ingestion batches), PostgreSQL's cost estimator finds sequential heap scan + top-N heapsort (`cost=0..1256`) cheaper than traversing HNSW upper layers (`cost=873..12263`), switching to `ix_chunks_embedding_hnsw` automatically once heap size grows (on `3,713` rows, HNSW touches `402` shared buffers vs `12,336` for `Seq Scan`).

---

## 3. Stretch 2 — Metadata Filter Performance and Recall

### Methodology & Real Metadata Selectivity Tiers
All filters use KubeGuide's exact `with_filters` JSONB containment predicates (`metadata @> ...`) with `10` queries (`seed = 13`, `k = 10`, `ef_search = 40`) comparing:
- **Exact filtered scan:** `enable_indexscan = off, enable_bitmapscan = off` (ground truth)
- **HNSW (`iterative_scan = off`):** default pre-pgvector-0.8 post-filtering without scan continuation
- **HNSW (`iterative_scan = strict_order`):** production setting in `src/kubeguide/retrieval/vector.py` (`pgvector >= 0.8`)

> **Corpus metadata note:** Only `1,500 / 3,713` (`40.4%`) chunks (`117 / 283` = `41.3%` docs) carry Day 9 LLM-enriched metadata (`doc_kind="concept"`, `topics`, `object_kinds`), while `doc_type="text"` matches `95.8%`. Therefore `doc_kind="concept"` (`40.4%` chunks / `41.3%` docs) and `object_kinds="pod"` (`32.4%` chunks / `30.0%` docs) are the true corpus tiers closest to `50%` and `25%`, alongside `object_kinds="node"` (`9.9%` docs), `topics="security"` (`4.9%` docs), and edge filter `error_codes="oomkilled"` (`0.4%` docs / `1.1%` chunks).

### Measured Results (`10` queries, `k = 10`, `ef_search = 40`)

| Filter | Docs (%) | Chunks (%) | Exact p95/med ms | HNSW `off` recall@k (min ret, short) | HNSW `strict_order` recall@k (min ret, short) | `strict_order` p95/med ms | Server Plan & Exec Time (`strict_order`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| `~1%` (`error_codes=oomkilled`) | 1/283 (0.4%) | 39/3713 (1.1%) | 615.7 / 301.8 | 100.0% (min=10/10, short=0) | 100.0% (min=10/10, short=0) | 366.0 / 306.9 | GIN Bitmap Index Scan (`0.292 ms`) |
| `~5%` (`topics=security`) | 14/283 (4.9%) | 200/3713 (5.4%) | 358.8 / 306.0 | 100.0% (min=10/10, short=0) | 100.0% (min=10/10, short=0) | 407.0 / 306.2 | GIN Bitmap Index Scan (`0.998 ms`) |
| `~10%` (`object_kinds=node`) | 28/283 (9.9%) | 307/3713 (8.3%) | 2356.2 / 308.0 | 100.0% (min=10/10, short=0) | 100.0% (min=10/10, short=0) | 315.9 / 305.7 | GIN Bitmap Index Scan (`1.463 ms`) |
| `~30%` (`object_kinds=pod`) | 85/283 (30.0%) | 1204/3713 (32.4%) | 322.5 / 306.7 | **73.0%** (min=0/10, **short=5**) | **100.0%** (min=10/10, short=0) | 502.7 / 310.2 | HNSW Index Scan (`0.654 ms` vs `0.428 ms` off) |
| `~40%` (`doc_kind=concept`) | 117/283 (41.3%) | 1500/3713 (40.4%) | 314.2 / 301.5 | **78.0%** (min=1/10, **short=4**) | **100.0%** (min=10/10, short=0) | 345.0 / 305.9 | HNSW Index Scan (`0.733 ms` vs `0.458 ms` off) |

### Analysis: Truncation & Impact of Iterative Scanning
1. **GIN Bitmap Index Scan overrides HNSW at high selectivity (`<= 10%`):** For `error_codes=oomkilled` (`39` rows), `topics=security` (`200` rows), and `object_kinds=node` (`307` rows), PostgreSQL's optimizer automatically switches to **`Bitmap Index Scan` on `ix_chunks_metadata_gin`** + `top-N heapsort` instead of HNSW, delivering exact filtered top-10 results in `0.29–1.46 ms` on-server.
2. **Post-filter starvation happens at moderate selectivity (`~30–40%`):** Once matching cardinality crosses ~30%, the planner selects **`Index Scan using ix_chunks_embedding_hnsw`**. Without `iterative_scan`, HNSW stops after `ef_search = 40` graph candidates and discards non-matching rows (`Rows Removed by Filter: 31`), returning fewer than `k = 10` results in **5/10** queries for `object_kinds=pod` (minimum **`0/10`**, avg `7.3/10`, recall `73.0%`) and **4/10** queries for `doc_kind=concept` (minimum **`1/10`**, avg `7.8/10`, recall `78.0%`).
3. **Why `hnsw.iterative_scan = strict_order` solves it cleanly:** With `strict_order` enabled, pgvector `0.8.7` automatically continues expanding HNSW batches while preserving strict cosine ordering. Every query across all 5 filter tiers returned **`10/10` results (`short=0`) and `100.0%` recall**, adding only `~0.23–0.28 ms` on-server (`773` vs `461` shared buffers).

---

## 4. Stretch 3 — Semantic Search Without Keyword Overlap

### Methodology & No-Gemini Scope
Ten realistic troubleshooting questions were authored in [`eval/semantic_no_keyword.jsonl`](../eval/semantic_no_keyword.jsonl) avoiding exact Kubernetes API names and error strings (e.g., omitting `CrashLoopBackOff`, `OOMKilled`, `Endpoints`, `DiskPressure`, `RBAC`, `HorizontalPodAutoscaler`, `ImagePullBackOff`, `Deployment`, `deprecated`) and anchored to verified corpus document paths.

Under the zero-external-API boundary, evaluation ran against Neon's **`3,713` cached non-parent chunk rows** (`embedding_cache` populated for both local CPU models at `384` dims) using the same normalized cosine similarity (`1 - cosine_distance`) as `/v1/search`.

> **Manual Gemini Check (Optional / Separate Approval):** Running the same 10 scenarios through live `VectorRetriever` (`gemini-embedding-001 @ 768`, 10 API calls) requires explicit user approval before calling Gemini.

### Measured Results (`10` no-keyword questions, `k = 5`, `3,713` chunk vectors)

| # | Scenario / Concept | Expected Doc Needle | Rationale Summary | `bge-small-en-v1.5 @ 384` Rank / Hit@5 / Top-1 | `all-MiniLM-L6-v2 @ 384` Rank / Hit@5 / Top-1 |
| ---: | --- | --- | --- | --- | --- |
| 1 | Container boot loop with widening restart delays | `pod-lifecycle` | Exponential restart backoff (`pod-lifecycle`, p.4) | 8 / MISS (`0.7944`, `debug-pods` p.1) | **2 / PASS** (`0.6685`, `images.md` p.4) |
| 2 | Cluster VIP times out, no attached backends | `debug-service` | Selector/EndpointSlice debugging (`debug-service`, p.2–5) | **5 / PASS** (`0.7118`, `dual-stack.md` p.4) | `-` / MISS (`0.4966`, `ip-masq-agent.md` p.1) |
| 3 | Kernel kills process exceeding RAM ceiling | `manage-resources-containers` | Kernel OOM limit enforcement | **1 / PASS** (`0.7153`, `manage-resources-containers` p.1) | **1 / PASS** (`0.6419`, `manage-resources-containers` p.1) |
| 4 | Workloads stall unplaced due to CPU/RAM exhaustion | `debug-pods` | Cluster compute starvation (`debug-pods`, p.1) | **1 / PASS** (`0.6539`, `debug-pods` p.1) | **5 / PASS** (`0.4183`, `workloadbuilder.md` p.2) |
| 5 | Rolling update blocked on desired instance count | `deployment` | Selector/rollout budget reconciliation | **1 / PASS** (`0.7480`, `deployment` p.16) | **1 / PASS** (`0.4070`, `deployment.md` p.6) |
| 6 | Artifact fetch blocked on private software vault | `pull-image-private-registry` | Private registry auth failure | `-` / MISS (`0.7040`, `multi-tenancy.md` p.7) | `-` / MISS (`0.4514`, `api-eviction.md` p.2) |
| 7 | Node agent terminates pods on ephemeral disk cap | `node-pressure-eviction` | Ephemeral storage reclamation (`nodefs`) | 6 / MISS (`0.6909`, `management.md` p.3) | 7 / MISS (`0.5115`, `reserve-compute-resources.md` p.1) |
| 8 | Automation identity receives 403 reading namespace config | `rbac` | Role/RoleBinding authorization scope | **2 / PASS** (`0.7326`, `configure-access-multiple-clusters.md` p.2) | **1 / PASS** (`0.5857`, `rbac` p.2) |
| 9 | Legacy YAML rejected after control-plane upgrade | `deprecation-guide` | Removed API group migration | **2 / PASS** (`0.7733`, `job.md` p.23) | `-` / MISS (`0.5172`, `cluster-upgrade.md` p.2) |
| 10 | Elastic controller scales pool from live telemetry | `horizontal-pod-autoscale` | Metric-based autoscaling controller | `-` / MISS (`0.6530`, `job.md` p.22) | `-` / MISS (`0.4543`, `running-cloud-controller.md` p.2) |

- **`local:BAAI/bge-small-en-v1.5 @ 384`:** **Hit@5 = 60.0% (6/10)**, **MRR = 0.449**, `32.3 ms/query`.
- **`local:sentence-transformers/all-MiniLM-L6-v2 @ 384`:** **Hit@5 = 50.0% (5/10)**, **MRR = 0.384**, `12.0 ms/query`.

### Honest Failure Analysis
1. **Heavy metaphor paraphrase misses (Q6, Q10):** Replacing domain terms (`container image`, `registry`, `Secret`) with unrelated paraphrases (`"packaged container artifact"`, `"external software vault"`) broke semantic overlap for both 384-d bi-encoders (`multi-tenancy.md`, `job.md`). Q10 (`"widen the pool"`) missed without any mention of `"scale"`, `"autoscaling"`, or `"metrics"`.
2. **Near-miss rank 6–8 cases (Q1, Q7):** `bge-small` placed `node-pressure-eviction` at rank 6 and `pod-lifecycle` at rank 8 (putting `debug-pods` p.1 at rank 1 for Q1, which is also genuinely troubleshooting-relevant). Comparing 768-d `gemini-embedding-001` or adding query expansion / hybrid BM25 (`D15`) directly addresses these vocabulary-gap failures.

---

## 5. Stretch 4 — `halfvec` Storage & Capacity Analysis

### Measured Baseline (`chunks` & `ix_chunks_embedding_hnsw` in Neon)
- **Measured corpus:** `3,713` indexed chunks, `1,250` chunked pages (`2.97` ~ `3.0` chunks/page), `283` distinct chunked files (`13.12` chunks/file), `763,845` tokens.
- **Actual PostgreSQL relation sizes (live `pg_*_relation_size`):**
  - `chunks` table heap (`pg_relation_size`): `9.81 MB` (`9,805,824` bytes)
  - HNSW index (`ix_chunks_embedding_hnsw`): `15.12 MB` (`15,122,432` bytes)
  - Total `chunks` relation (`pg_total_relation_size`, including TOAST vectors & GIN/btree indexes): `43.16 MB` (`43,163,648` bytes)

### Float32 (`vector(768)`) vs Float16 (`halfvec(768)`) Comparison

| Scale | Chunks | Per-vector (`vector` vs `halfvec`) | `vector(768)` float32 | `halfvec(768)` float16 | Saved (MB) | Saved (%) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Current Neon corpus (`1,250` pages / `283` files) | 3,713 | `3,072 B` vs `1,536 B` | 11.41 MB | 5.70 MB | 5.70 MB | 50.0% |
| Projected target (`2,500` pages) | 7,426 | `3,072 B` vs `1,536 B` | 22.81 MB | 11.41 MB | 11.41 MB | 50.0% |
| Projected target (`500` files) | 6,560 | `3,072 B` vs `1,536 B` | 20.15 MB | 10.08 MB | 10.08 MB | 50.0% |

*(Values marked `Current` use live Neon row counts; `2,500 pages` and `500 files` are linear projections scaling from measured chunk density.)*

### Engineering Trade-Offs (Analysis Only — Production Schema Unchanged)
1. **Payload & HNSW memory impact:** Storing `halfvec(768)` saves `50.0%` raw vector bytes (`2` bytes per coordinate vs `4` bytes) and halves HNSW graph vector payload resident in `shared_buffers` (~`15.1 MB -> ~7.6 MB` at current size, ~`30 MB -> ~15 MB` projected at `2,500` pages), keeping HNSW builds inside modest `maintenance_work_mem` limits.
2. **Recall & precision trade-offs:** `float16` retains 1 sign bit, 5 exponent bits, and 10 mantissa bits (~`3` decimal digits of precision vs ~`7` in `float32`). On normalized dense embeddings, cosine similarity rankings typically preserve `>99%` recall@10, though tie-ordering on near-identical scores can vary slightly.
3. **Index compatibility & migration path:** Supported natively in Neon's **`pgvector 0.8.7`** via `halfvec(768)` and `halfvec_cosine_ops` (`CAST(e.vector AS halfvec)`). Switching requires adding or altering the column plus rebuilding `ix_chunks_embedding_hnsw` using `CREATE INDEX ... USING hnsw (embedding halfvec_cosine_ops)`.
4. **Decision:** Keep `vector(768)` on Day 13 because total table + index footprint (`43.16 MB`) uses `<9%` of Neon Free Tier (`512 MB`), and revisit `halfvec(768)` if corpus grows past ~`50k–100k` chunks (`>150–300 MB`).
