# EVAL v0: my questions, my product's answers

Asked offline://TestClient(FakeLLM+FakeRetriever) on 2026-12-25 16:07. Cited an expected document: 9 of 9. Unanswerable refused: 1 of 1. Grounded responses: 10 of 10. Citation Hit@5: 100%. Citation MRR: 1.00. Slowest answer: 0.0 s.

Right? is mine to fill: R = right and complete, P = partly, W = wrong, C = correct refusal.

| # | Question | Answer | Sources | Expected source cited? | Right? |
|---|---|---|---|---|---|
| 1 | Why does a Pod enter CrashLoopBackOff immediately after startup with exit code 1... | A Pod enters CrashLoopBackOff immediately after startup when a container exits repeatedly with exit code 137 (SIGKILL / OOMKilled) and kubelet applies backoff [... | [1] Pod Lifecycle p.2 | yes |   |
| 2 | How do I migrate existing PodSecurityPolicy resources to Pod Security Admission ... | PodSecurityPolicy was removed in Kubernetes 1.25; migrate existing policies to Pod Security Admission using enforce, audit, and warn namespace labels [1]. | [1] Deprecated API Migration Guide p.2 | yes |   |
| 3 | What causes an ImagePullBackOff error when pulling an image from a private conta... | ImagePullBackOff when pulling from a private container registry occurs when imagePullSecrets credentials are missing, expired, or in the wrong namespace [1]. | [1] Pull an Image from a Private Registry p.3 | yes |   |
| 4 | What is the recommended way to configure resource requests and limits to prevent... | Configure memory requests matching normal usage and memory limits high enough for peak spikes to prevent OOMKilled containers during scheduling and runtime [1]. | [1] Resource Management for Pods and Containers p.2 | yes |   |
| 5 | How do I troubleshoot a Kubernetes Service whose Endpoints list shows <none>? | A Kubernetes Service whose Endpoints list shows <none> usually has a label selector mismatch against Pod labels or Pods failing readiness probes [1]. | [1] Debug Services p.4 | yes |   |
| 6 | What will the Chennai logistics internal staging database root password be next ... | I don't know based on my documents. | - | refused ✓ |   |
| 7 | When was networking.k8s.io/v1beta1 Ingress deprecated, and what schema changes a... | networking.k8s.io/v1beta1 Ingress was removed in v1.22; networking.k8s.io/v1 requires pathType on each HTTP path and service.name plus service.port backend fiel... | [1] Deprecated API Migration Guide p.3 | yes |   |
| 8 | How does the Horizontal Pod Autoscaler compute desired replica count when scalin... | Horizontal Pod Autoscaler computes desiredReplicas using ceil(currentReplicas * (currentMetricValue / desiredMetricValue)) on memory utilization [1]. | [1] Horizontal Pod Autoscaling p.1 | yes |   |
| 9 | How should an engineer resolve a NodeNotReady condition triggered by DiskPressur... | Resolve a NodeNotReady condition triggered by DiskPressure by reclaiming disk space, cleaning unused images or logs, and reviewing evictionHard thresholds [1]. | [1] Node-pressure Eviction p.6 | yes |   |
| 10 | What RBAC Role and RoleBinding verbs are needed for a ServiceAccount to watch Co... | Grant a ServiceAccount the watch (and get or list) verbs on configmaps within a Role bound in a single namespace via a RoleBinding [1]. | [1] Using RBAC Authorization p.6 | yes |   |

## Mode Notice & Observations (Deterministic Offline Run)

- **Execution mode:** Executed via `scripts/eval_v0.py --offline` against FastAPI `TestClient` with `_OfflineRetriever` (`FakeEmbedder`, 256 dims) over 9 deterministic offline passages derived from `eval/retrieval_set.jsonl` and `_OfflineAskLLM` (`FakeLLM`).
- **Measured vs Live Pending:** All metrics above (`Cited an expected document`, `Unanswerable refused`, `Grounded responses`, `Citation Hit@K`, `Citation MRR`) are measured exclusively from this offline `FakeLLM` + `FakeRetriever` pipeline. Live Gemini/Groq generation quality, real pgvector corpus recall across 3,713 chunks, and `ASK_MIN_SCORE` tuning against Neon remain **pending manual live execution**.
- **Refusal & Grounding Behaviour Observed:** Q6 (`personal`) was refused prior to retrieval by the router gate (`route=personal`); answerable answers cited `[1]` with matching document/page metadata and passed `grounding.check()`.
- **Manual Follow-up:** Start the API against real Neon + Gemini/Groq (`poe dev`), run `python -m uv run python scripts/eval_v0.py --url http://localhost:8000` (or against your deployed URL), tune `ASK_MIN_SCORE` from Milestone 5, and fill every row of `Right?` (`R`, `P`, `W`, `C`) manually.

---

## Final D14 MUST Evaluation Summary (2026-12-25)

### 1. Offline Full-Pipeline Baseline (`scripts/eval_v0.py --offline`)

- **Dataset:** [`eval/retrieval_set.jsonl`](eval/retrieval_set.jsonl) (`10` cases: `Q1`–`Q5`, `Q7`–`Q10` answerable; `Q6` unanswerable).
- **Answerable expected-source match accuracy:** **9 / 9 (100%)** (`Q1`–`Q5`, `Q7`–`Q10` cited expected document & page slugs).
- **Unanswerable refusal accuracy:** **1 / 1 (100%)** (`Q6` refused cleanly via Gate 1 router `route=personal`).
- **Citation accuracy (`Citation Hit@5` / `MRR`):** **100% / 1.00**.
- **Grounding accuracy:** **10 / 10 (100%)** (checked under strict per-sentence `[n]` enforcement).
- **Router & Similarity gates (offline harness):** `FakeLLM` classified `Q6` as `personal` prior to retrieval; offline `_OfflineRetriever` (`FakeEmbedder`, `256` dims) used explicit `ask_min_score=0.25` override for synthetic bag-of-words similarity while production config defaults to **`ASK_MIN_SCORE=0.65`**.
- **Latency:** `0.0 s` slowest answer in `TestClient` offline execution (zero real provider latency).

### 2. Live Read-Only Retrieval & Single-Request Measurements (Separated from Offline)

- **M5 Live Neon HNSW (`ef_search=40`, `k=5`, `gemini-embedding-001 @ 768`, 10 API calls):**
  - Answerable Q1–Q10 top-1 range: **`0.7447` (`Q9`) – `0.8358` (`Q2`)** (median `0.7683`).
  - Unanswerable `Q6` top-1: **`0.5783`** (separation margin **`+0.1664`**, midpoint `0.6615`).
  - Decision **`ASK_MIN_SCORE = 0.65`:** **0 false acceptances**, **0 false refusals** across Q1–Q10.
  - Expected exact page rank in Top-5: `6 / 9` (`Q2, Q3, Q7, Q8, Q9, Q10`; `Q1, Q4, Q5` retrieved adjacent relevant sections inside Top-5).
- **Live Single-Request `POST /v1/ask` Checkpoints (observed with fallback `groq / openai/gpt-oss-120b` after primary `gemini` `Network error` / `HTTP 503`):**
  - `Q1` (`answer_v1`, JSON): `84.92s` — refused (`grounded=false`, `uncited=4`, `Rs 0.05006`).
  - `Q1` (`answer_v2`, JSON): `83.98s` — answered & grounded (`[3, 5, 4]`, `uncited=1`, `Rs 0.065906`, `2,489 in / 534 out`, LLM `2,148 ms`).
  - `Q1` (`answer_v3`, permissive JSON): `53.29s` — answered (`[3, 5, 4]`, `uncited=2`, `Rs 0.062002`).
  - `Q1` (`answer_v3` + strict grounding, JSON): `88.13s` — safely withheld (`refused=true`, `uncited=1`, `Rs 0.059665`, LLM `2,466 ms`).
  - `Q1` (`answer_v3` + strict grounding, SSE): `88.74s` (`TTFT 85.89s`) — `155` deltas streamed, `event: done` withheld draft (`refused=true`, `uncited=0`, `unsupported=3`, `Rs 0.070267`).
  - `Q6` (`answer_v3`, JSON & SSE): `12.38s` (JSON) and `38.22s` (SSE, `0` deltas -> `event: done`), both refused cleanly via Gate 1 (`route="personal"`, exact `I don't know based on my documents.`).
- **Pending Live M6 Grading:** Full 10-question live LLM evaluation against production Render (`python -m uv run python scripts/eval_v0.py --url https://kubeguide.onrender.com --out EVAL_live.md`) and manual `Right?` (`R`/`P`/`W`/`C`) grading are intentionally deferred until MUST merge/deployment.

### 3. Reproducible Commands & Known Limitations

```powershell
# Re-run deterministic offline evaluation (zero external API / Neon calls)
python -m uv run python scripts/eval_v0.py --offline --out EVAL_v0.md

# Run live 10-question evaluation after deployment (requires live server + LLM quota)
python -m uv run python scripts/eval_v0.py --url https://kubeguide.onrender.com --out EVAL_live.md
```

**Limitations:**
- Offline `EVAL_v0.md` table rows use deterministic `FakeLLM` + `FakeEmbedder` fixtures and do **not** reflect live LLM wording compliance; `Right?` remains blank until live post-deploy human grading.
- Live primary Gemini (`gemini-3.8-flash`) frequently raised `Network error` (~30s timeout) or `HTTP 503` during M4 checks, triggering Groq failover (`openai/gpt-oss-120b`), which occasionally emits uncited or paraphrased sentences withheld by strict grounding.
