# Evidence: Oberon T4 Diagonal — qwen3-30b-a3b-base-cpu (C1 baseline, MoE 3B-active)
**Date:** 2026-12-24T02:00 UTC  
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0, RHOAI 3.4.0, single node 256c/527Gi  
**Namespace:** `oberon-cpu-flywheel`  
**Runtime:** `vllm-cpu-qwen30b` (dedicated, `dd1042...`, 48c/96Gi req 64c/192Gi lim, `--max-model-len=8192`, `VLLM_CPU_KVCACHE_SPACE=40` default)  
**Model:** `Qwen/Qwen3-30B-A3B-Base` (open-weights, 30B total, 3B active, 59Gi, 16 shards, pull 10m, load 559s) via `pvc://qwen3-30b-a3b-base-weights` (120Gi)  
**Method:** Nested flywheel diagonal C1_baseline, 1 replica, sequential, Job `soak-qwen30b-a3b-w3w4` (10 req per workload, single concurrency, `httpx` to `http://qwen30b-a3b-base-cpu-predictor:8080/v1/completions`)

## Results (measured — MoE sparsity test)

| Workload | p50 | p95 | p99 | Sync SLO (3s/5s) | Async SLO (10s) | rps~ | Quality |
|---|---|---|---|---|---|---|---|
| W3_rag 2048→64 | 3251ms | 6432ms | 6432ms | RED (first 6.4s) | **GREEN** | 0.31 | 2 (correct, grounded) |
| W4_multi 64→64×10turn | 3180ms | 4442ms | 4442ms | RED (multiturn) | **GREEN** | 0.31 | 1 (partial, truncated) |

Raw W3 744-6432ms (cold 6.4s → warm 2.7s), W4 2947-4442ms. All 20 req 200 via completions.

## Interpretation — MoE vs Dense

- **T4 MoE 3B-active is 8× faster than dense 14B (3.2s vs 27s p50) on same Xeon C1.** This is the inversion we hoped for — MoE sparsity *does* beat dense at C1 on CPU for these workloads.
- Compared to dense 3B (7.3s) and 8B (6.3s), T4 MoE is **2× faster** (3.2s vs 6.3s) at similar active params — the router overhead is less than dense compute.
- **For PH telco:** T4 MoE is **Async 10s GREEN at C1** (both W3/W4) — unlike dense 14B RED. For Sync 3s, still RED at C1 but *closest* to threshold — prime candidate for Flywheel B depth (C5 llm-d 4× + C6 int8).

## Comparison T1→T4 C1 W3

| Metric | T1 3B 7.3s | T2 8B 6.3s | T3 14B 27s | **T4 MoE 3B-active 3.2s** |
|---|---|---|---|---|
| W3 p50 | 8014ms | 6369ms | 28314ms | **3251ms** |

MoE 3B-active is the fastest at C1 — validates small MoE for CPU inference benchmark.

## Next
Flywheel B depth on T4 W3/W4 + T1 W1/T2 W3 (GREEN + outlier) at C4 KV40 → C5 llm-d → C6 quant.

## Environment fields
- openshift_version: 5.0.0
- backend_model: Qwen/Qwen3-30B-A3B-Base (30B total, 3B active, 59Gi)
- concurrency: 1
- request_fixture: workloads/rag_runbook.jsonl, workloads/multiturn_chat.jsonl
