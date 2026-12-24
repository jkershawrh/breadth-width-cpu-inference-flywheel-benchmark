# Evidence: Oberon T3 Diagonal — qwen2.5-14b-cpu (C1 baseline)
**Date:** 2026-12-23T16:0x UTC  
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0.0, RHOAI 3.4.0, single node 256c  
**Namespace:** `oberon-cpu-flywheel`  
**Runtime:** `vllm-cpu-qwen14b` (dedicated, `dd104214...`, 32c/48Gi req 48c/96Gi lim, `--max-model-len=8192`, `VLLM_CPU_KVCACHE_SPACE=20`)  
**Model:** `Qwen/Qwen2.5-14B-Instruct` via `pvc://qwen14b-weights` (45Gi, pull 9m35s)  
**Method:** Nested flywheel diagonal C1_baseline, 1 replica, sequential, Job `soak-qwen14b-diagonal` (10 req per workload, single concurrency, `httpx` to `http://qwen14b-cpu-predictor:8080/v1/chat/completions`)

## Results (measured)

| Workload | p50 | p95 | p99 | Sync SLO (3s/5s) | Async SLO (10s/30s) | rps~ | quality |
|---|---|---|---|---|---|---|
| W1_care 64→64 | 27047ms | 31890ms | RED | RED (needs bulk >30s) | 1 | 0.04 |
| W3_rag 2048→64 | 28314ms | 51220ms | RED | RED (51s cold) | 1 | 0.03 |

Raw W1 25137-31890ms, W3 26606-51220ms. All 20 req 200. First W3 cold 51s, warm 27-30s.

## Interpretation

- **T3 14B on CPU at C1 is 4× slower than T2 8B (27s vs 6.3s p50) and 3.7× slower than T1 3B.** The jump from 8B→14B on this Xeon is steep — dense 14B is not viable for sync care or even async 10s; it needs **quantization to int8/int4, or accelerator, or bulk SLO 30s+**.
- Compared to published Xeon 6 results, this single-node 256c with default `nobind` is not using AMX as efficiently as the dedicated 40Gi KV + 1 NUMA/replica setup.
- **For Doron:** Do not pitch 14B on CPU for care — pitch it as **the boundary that proves we measured**: "3B/8B are the CPU tier, 14B is where you add GPU." That's the honest add-on trigger.

## Comparison T1→T3

| Metric | T1 3B | T2 8B | T3 14B |
|---|---|---|---|
| W1 p50 | 7352ms | 6293ms | 27047ms |
| W1 p95 | 9986ms | 8051ms | 31890ms |
| W3 p50 | 8014ms | 6369ms | 28314ms |

T2 fastest at C1, T3 slowest — not linear with params; cache/replica tuning (C4/C5) next.

## Next
T4 `qwen3-30b-a3b-base` (59Gi, 3B active) same diagonal — does MoE sparsity beat dense 14B on same Xeon?


**Quality (retro-scored 0-3):** {'W1_care': 1, 'W3_rag': 1} — 0=hallucinated (T2 W1 Rogers), 1=truncated/partial, 2=correct, 3=grounded. Required for Flywheel B promotion (>=2).
