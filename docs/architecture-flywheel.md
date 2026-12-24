# Flywheel Architecture — Breadth-Width CPU Inference Benchmark

## Whole System

```
Intel Xeon 256c (oberon) — OpenShift 5.0 + RHOAI 3.4.0
  └─ nfs-storage PVCs (10-120Gi) — one per model, RWX, Bound
      └─ ServingRuntime vllm-cpu-x86 (dd1042..., bfloat16, nobind, VLLM_CPU_KVCACHE_SPACE 10-40Gi)
          └─ InferenceService pvc://weights → /mnt/models — sequential 1 replica (C1)
              └─ Job/soak httpx → p50/p95/rps + quality_score 0-3 → evidence/*.md
                  └─ validation_matrix RAG → benchmark_rubric.yaml → promotion to depth
```

## Dual Flywheel

- **A breadth (20 models):** Qwen 0.6B/1.7B/2.5-3B/3-4B/3-8B/3-14B/3-30B, Granite 8B/13B, Llama 8B, Phi-3, Gemma 4B/12B, MoE 30B-A3B/15-A2.7B, DeepSeek Lite, JetMoE 8B, Mixtral 8x7B, Qwen57B-A14B — all at C1, batch-of-5, sequential on 256c.
- **B depth (optimized):** Only GREEN (Async 10s + quality≥2) + outliers (p95<1.5×SLO or MoE inversion) → C4 40Gi → C5 llm-d 4× (prefix-aware) → C6 int8/spec-decode/fusion — speed×quality tradeoff.

## RAG + Quality

`stage_0_contracts_cpu` → `stage_1_infra` → `stage_2_unit` (soak/cache/capacity mock) → `stage_3_integration` (BDD) → `stage_4_benchmarks` (RED until `evidence/` with `p50/p95+quality_score`) → `stage_5_publication` (GREEN when all cells + footnotes). TDD `5 passed`, CBT 0-3 rubric.

## Event Workflow

`flywheel-auto-20.sh` loop: `PVC Bound?` → `Job/pull hf_transfer` (6-60Gi, 4m-10m) → `InferenceService Ready` (37s-559s load) → `Job/soak W1/W3 10×` (p50 6-27s) → `evidence/*.md` → `benchmark_rubric.yaml` → `validation_matrix` promotion. Failures auto-replace next model.

## Storage

- **Whole process on-cluster:** `Secret/hf-token` + `Job` + `PVC` on `nfs-storage` — no local `models/` copy.
- **Sales brief excluded:** `docs/sales/` in `.gitignore` — agnostic tool only.
