# Evidence: Oberon T6 — qwen3-4b-cpu (C1 baseline)
**Date:** 2026-12-29T04:xx UTC
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0, RHOAI 3.4.0, single node 256c
**Namespace:** `oberon-cpu-flywheel`
**Runtime:** `vllm-cpu-qwen3-4b` (dedicated, `dd1042...`, 8c/32Gi req 16c/48Gi lim, `--max-model-len=8192`, `VLLM_CPU_KVCACHE_SPACE=10`)
**Model:** `Qwen/Qwen3-4B` via `pvc://qwen3-4b-weights` (8Gi, pull 2m45s)
**Method:** Nested flywheel T1b diagonal C1_baseline, 1 replica, sequential, Job `soak-qwen3-4b-w1w3` (10 req per workload, single concurrency, `httpx` to `http://qwen3-4b-cpu-predictor:8080/v1/completions`)

## Results

| Workload | p50 | p95 | Sync SLO (3s/5s) | Async SLO (10s) | rps~ | Quality |
|---|---|---|---|---|---|---|
| W1_care 9→64 | 9859ms | 13696ms | RED | **GREEN** (9.8s) | 0.10 | 1 (partial, truncated but correct) |
| W3_rag 2048→64 | 10384ms | 18924ms | RED | **RED** (10.3s, just over) | 0.10 | 1 |

Raw W1 8589-13696ms, W3 9088-18924ms. All 20 req 200 via completions. First cold 13.6s/18.9s.

## Interpretation

- **qwen3-4b (8Gi, 4B) is slower than qwen3-0.6b 1.4s — 7× slower p50 (9.8s vs 1.4s).** The 0.6B→4B jump on this Xeon is not linear — 0.6B remains the sweet spot for care/RAG at C1 on CPU.
- Compared to qwen25-3b 7.3s, qwen3-4b is 35% slower (9.8s vs 7.3s) — newer Qwen3 4B is not faster than older Qwen2.5 3B on this CPU at C1 with same `8192`/`10Gi` KV.
- **For PH telco:** 4B is **Async 10s GREEN** on W1 (9.8s just under), **RED** on W3 long prompt (10.3s) — needs C4 KV40 or quant to pass RAG.

## Comparison T1→T6 C1 W1

| Model | p50 | vs fastest (0.6B) |
|---|---|---|
| qwen3-0.6b 0.6B | **1471ms** | 1× |
| qwen30b-a3b 3B-active | 3251ms | 2.2× slower |
| granite-8b 8B | 6293ms | 4.3× |
| qwen25-3b 3B | 7352ms | 5× |
| qwen3-4b 4B | **9859ms** | 6.7× slower |
| qwen14b 14B | 27047ms | 18× |

0.6B remains NEW BEST — 4B does not beat it.

## Next
Batch 2 remaining: `qwen3-8b` 16Gi, `phi-3-mini` 8Gi — same W1/W3 at C1, then **T1b 4B may be quality outlier if W3 improves at C4**.

## Environment fields
- openshift_version: 5.0.0
- backend_model: Qwen/Qwen3-4B (4B, 8Gi)
- concurrency: 1
- request_fixture: workloads/care_billing.jsonl, workloads/rag_runbook.jsonl
