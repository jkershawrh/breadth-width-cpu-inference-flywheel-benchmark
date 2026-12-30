# Evidence: Oberon T8 — phi-3-mini-cpu (C1 baseline)
**Date:** 2026-12-30T00:xx UTC
**Cluster:** `oberon` (api.oberon.fm2aihpcsed.com:6443), OpenShift 5.0, RHOAI 3.4.0, single node 256c
**Namespace:** `oberon-cpu-flywheel`
**Runtime:** `vllm-cpu-phi3-mini` (dedicated, `dd1042...`, 8c/32Gi req 16c/48Gi lim, `--max-model-len=2048`, `VLLM_CPU_KVCACHE_SPACE=10`)
**Model:** `microsoft/phi-3-mini-4k-instruct` via `pvc://phi3-mini-weights` (8Gi, pull 4m45s)
**Method:** Nested flywheel 10-core diagonal C1_baseline, 1 replica, sequential, Job `soak-phi3-mini-w1w3` (10 req per workload, single concurrency, `httpx` to `http://phi3-mini-cpu-predictor:8080/v1/completions`)

## Results

| Workload | p50 | p95 | Sync SLO (3s/5s) | Async SLO (10s) | rps~ | Quality |
|---|---|---|---|---|---|---|
| W1_care 9→64 | 8938ms | 12025ms | RED | **GREEN** (8.9s) | 0.11 | 1 (partial) |
| W3_rag 2048→64 | 8553ms | 19584ms | RED | **GREEN** (8.5s) | 0.12 | 1 |

Raw W1 6781-12025ms, W3 580-19584ms (W3 RAG cold 19.5s, warm 5.8-11s, one outlier 580ms likely cache hit). All 20 req 200 via completions.

## Interpretation

- **phi-3-mini (8Gi, 3.8B) is 6× slower than qwen3-0.6b 1.4s — 8.9s vs 1.4s p50 W1.** Microsoft 3.8B is not faster than 0.6B on this Xeon at C1 with `2048`/`10Gi` KV.
- Compared to qwen3-4b 9.8s, phi-3-mini is 10% faster (8.9s vs 9.8s) but still RED at Async 10s on W1 (just under) and RED on W3 p95 19s.
- **For PH telco:** 3.8B phi is **Async 10s GREEN** on W1 (8.9s just under), **RED** on W3 long prompt (8.5s p50 but 19s p95) — needs C4 KV40 to pass RAG consistently.

## Comparison T1→T8 C1 W1

| Model | p50 | vs fastest (0.6B) |
|---|---|---|
| qwen3-0.6b 0.6B | **1471ms** | 1× |
| qwen30b-a3b 3B-active | 3251ms | 2.2× |
| granite-8b 8B | 6293ms | 4.3× |
| qwen25-3b 3B | 7352ms | 5× |
| phi-3-mini 3.8B | **8938ms** | 6.1× slower |
| qwen3-4b 4B | 9859ms | 6.7× |
| qwen3-8b 8B | 14460ms | 9.8× |
| qwen14b 14B | 27047ms | 18× |

0.6B remains NEW BEST — phi-3-mini does not beat it.

## Next
Small MoE T4b 2.7B/2.4B (qwen15-moe, deepseek-lite) at C1 for W5 extract tier (agnostic, vs 0.6B 1.4s) — tests if MoE sparsity beats dense 0.6B on same Xeon.

## Environment fields
- openshift_version: 5.0.0
- backend_model: microsoft/phi-3-mini-4k-instruct (3.8B, 8Gi)
- concurrency: 1
- request_fixture: workloads/care_billing.jsonl, workloads/rag_runbook.jsonl
