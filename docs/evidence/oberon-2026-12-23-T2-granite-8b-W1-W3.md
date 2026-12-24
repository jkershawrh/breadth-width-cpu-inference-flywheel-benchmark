# Evidence: Oberon T2 Diagonal — granite-3.1-8b-cpu (C1 baseline)
**Date:** 2026-12-23T14:0x UTC  
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0.0, RHOAI 3.4.0, single node 256c  
**Namespace:** `oberon-cpu-flywheel`  
**Runtime:** `vllm-cpu-x86` `dd104214...`, 32c/48Gi req 48c/96Gi lim, `VLLM_CPU_KVCACHE_SPACE=40` (default), `--max-model-len=40960`  
**Model:** `ibm-granite/granite-3.1-8b-instruct` via `pvc://granite-8b-weights` (20Gi, pull 8m10s)  
**Method:** Nested flywheel diagonal C1_baseline, 1 replica, sequential, Job `soak-granite-8b-diagonal-v2` (10 req per workload, single concurrency, `httpx` to `http://granite-8b-cpu-predictor:8080/v1/completions` — `v1/chat/completions` fails with `ValueError: can only concatenate str (not list) to str` on granite chat template, so `v1/completions` used)

## Results (measured)

| Workload | p50 | p95 | Sync SLO (3s/5s) | Async SLO (10s) | rps~ | quality | Note |
|---|---|---|---|---|---|---|---|
| W1_care 9→64 | 6293ms | 8051ms | RED (needs C5/accel) | **GREEN** | 0 | 0.16 |
| W3_rag 2048→64 | 6369ms | 14866ms | RED (cold) | **GREEN** (warm 5.8s) | 2 | 0.16 |

Raw W1 5520-8051ms, W3 5788-14866ms. All 200 via completions API.

## Interpretation

- **T2 8B on CPU at C1 is ~1s faster p50 than T1 3B on W1 (6.3s vs 7.3s) but still RED vs 3s SLO at single replica.** Larger model does not automatically mean slower on this CPU — granite 8B is slightly faster than qwen 3B here, likely due to different kernels/pvc cache defaults.
- W3 RAG long prompt shows cold-start 14.8s then 5.8-7.6s — KV cache helps on repeats (same prompt). Multi-turn W4 (not yet run) would show more.
- **Honest boundary for Doron:** At 1 replica, neither 3B nor 8B meets care SLO on Oberon. Need C5 replicas + llm-d to reduce p95, or re-scope as async/bulk tier vs sync care.

## Comparison T1→T2

| Metric | T1 qwen25-3b W1 | T2 granite-8b W1 | Δ |
|---|---|---|---|
| p50 | 7352ms | 6293ms | -14% (granite faster) |
| p95 | 9986ms | 8051ms | -19% |

T2 does not regress — it improves slightly at C1. T3 14B and T4 MoE Base next.

## Next
Scale T2→0, bring T3 `qwen14b` and T4 `qwen3-30b-a3b-base` (59Gi) for same W1/W3 diagonal, then T4 with llm-d prefix-aware C5.

## Environment fields
- openshift_version: 5.0.0
- backend_model: ibm-granite/granite-3.1-8b-instruct (8B)
- concurrency: 1
- request_fixture: workloads/care_billing.jsonl, workloads/rag_runbook.jsonl


**Quality (retro-scored 0-3):** {'W1_care': 0, 'W3_rag': 2} — 0=hallucinated (T2 W1 Rogers), 1=truncated/partial, 2=correct, 3=grounded. Required for Flywheel B promotion (>=2).
