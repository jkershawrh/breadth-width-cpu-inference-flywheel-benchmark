# Breadth-Width CPU Inference Flywheel Benchmark
**Dual flywheel on Intel Xeon (Oberon) — breadth × depth with RAG**

- **Flywheel A (breadth):** 20 models (Qwen 0.6B→57B, Granite, Llama, Gemma, MoE 30B-A3B) × W1-W5 at C1 baseline (1 replica, `vllm-cpu`, `pvc://`, whole process on-cluster)
- **Flywheel B (depth):** GREEN (Async 10s + quality≥2) + outliers → C4 KV40 → C5 llm-d 4× → C6 int8/spec-decode/fusion, `quality_score 0-3` gates promotion
- **Cluster:** `oberon` 256c, OpenShift 5.0, RHOAI 3.4, `nfs-storage`, OOM/KV fixes documented
- **Evidence:** `docs/evidence/oberon-*.md` (T1 7.3s, T2 6.3s, T3 27s p50), `tests/benchmark_rubric.yaml` 6 entries, `tests/validation_matrix_oberon_cpu.yaml` RAG AMBER→GREEN
- **Sales:** `docs/sales/enablement-telco-cpu-openshift-ai-DORON.md` — one managed endpoint on Xeon fleet for PH telco under Amdocs

Run: `HF_TOKEN=$HF_TOKEN ./tools/synthetic/flywheel-auto-20.sh --from 2` (sequential, batch-of-5, auto-replace on RED)
