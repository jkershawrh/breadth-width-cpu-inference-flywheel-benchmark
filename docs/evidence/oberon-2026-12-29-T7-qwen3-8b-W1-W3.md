# Evidence: Oberon T7 — qwen3-8b-cpu (C1 baseline)
**Date:** 2026-12-29T18:2x UTC
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0, RHOAI 3.4.0, single node 256c
**Namespace:** `oberon-cpu-flywheel`
**Runtime:** `vllm-cpu-qwen3-8b` (dedicated, `dd1042...`, 8c/32Gi req 16c/64Gi lim, `--max-model-len=8192`, `VLLM_CPU_KVCACHE_SPACE=20`)
**Model:** `Qwen/Qwen3-8B` via `pvc://qwen3-8b-weights` (16Gi, pull 6m3s)
**Method:** Nested flywheel T2b diagonal C1_baseline, 1 replica, sequential, Job `soak-qwen3-8b-w1w3` (10 req per workload, single concurrency, `httpx` to `http://qwen3-8b-cpu-predictor:8080/v1/completions`)

## Results

| Workload | p50 | p95 | Sync SLO (3s/5s) | Async SLO (10s) | rps~ | Quality |
|---|---|---|---|---|---|---|
| W1_care 9→64 | 14460ms | 18163ms | RED | **RED** (14.4s) | 0.07 | 1 (partial) |
| W3_rag 2048→64 | 16185ms | 21288ms | RED | **RED** (16s) | 0.06 | 1 |

Raw W1 12868-18163ms, W3 14213-21288ms. All 20 req 200 via completions. Prefix hit 81.4% but still slow.

## Interpretation

- **qwen3-8b (16Gi, 8B) is 2× slower than qwen3-06b 1.4s and even slower than qwen3-4b 9.8s — 10× slower than 0.6B.** Newer Qwen3 8B is not faster than older Qwen2.5 3B on this Xeon at C1 with `8192`/`20Gi` KV.
- Compared to granite-8b 6.3s, qwen3-8b is 2.3× slower (14.4s vs 6.3s) — model arch matters more than size on CPU.
- **For PH telco:** 8B Qwen3 is **RED at both Sync and Async 10s at C1** — needs C4 KV40 or quant to pass, or stick with 0.6B for care.

## Comparison T1→T7 C1 W1

| Model | p50 | vs fastest (0.6B) |
|---|---|---|
| qwen3-0.6b 0.6B | **1471ms** | 1× |
| qwen30b-a3b 3B-active | 3251ms | 2.2× |
| granite-8b 8B | 6293ms | 4.3× |
| qwen25-3b 3B | 7352ms | 5× |
| qwen3-4b 4B | 9859ms | 6.7× |
| qwen3-8b 8B | **14460ms** | 9.8× slower |
| qwen14b 14B | 27047ms | 18× |

0.6B remains NEW BEST — 8B Qwen3 is actually slower than 4B on this CPU.

## Next
Batch 2 remaining: `phi-3-mini` 8Gi — same W1/W3 at C1, then **T4b MoE small 2.7B/2.4B** (qwen15-moe, deepseek-lite) for W5 extract tier.

## Environment fields
- openshift_version: 5.0.0
- backend_model: Qwen/Qwen3-8B (8B, 16Gi)
- concurrency: 1
- request_fixture: workloads/care_billing.jsonl, workloads/rag_runbook.jsonl
