# Breadth-Width CPU Inference Flywheel Benchmark

**Agnostic tool to find the realistic CPU boundary for LLM inference on Intel Xeon — dual flywheel, measured, not estimated.**

Runs entirely on-cluster (Oberon, RHOAI, `vllm-cpu`), sequentially on one node, with TDD/EDD/CBT and RAG (`stage_0`→`stage_5`).

---

## Architecture

```mermaid
flowchart TB
  subgraph HW[Oberon 256c single-node]
    PVC[(nfs-storage PVCs<br/>10-120Gi per model)]
    RT[ServingRuntime vllm-cpu-x86<br/>dd104214... bfloat16]
    IS[InferenceService / LLMInferenceService<br/>pvc://weights → /mnt/models]
  end
  subgraph CTRL[Control]
    FM[flywheel-matrix.yaml<br/>T1 3B → T4 MoE 30B-A3B × W1-W5]
    AUTO[flywheel-auto-20.sh<br/>PVC→Job/pull hf_transfer→IS→soak→evidence]
    VAL[validation_matrix_oberon_cpu.yaml<br/>RAG RED/AMBER/GREEN]
  end
  subgraph EVID[Evidence]
    BR[benchmark_rubric.yaml<br/>p50/p95/rps + quality_score 0-3]
    EV[docs/evidence/oberon-*.md<br/>T1 7.3s, T2 6.3s, T3 27s]
    SYN[tools/synthetic/*.py<br/>soak, cache_routing, capacity]
  end
  PVC --> RT --> IS --> SYN --> EVID
  FM --> AUTO --> IS
  AUTO --> VAL --> EVID
```

**Cluster:** `oberon` OpenShift 5.0, RHOAI 3.4.0, single node 256c/527Gi, `nfs-storage`, `data-science-gateway`. Whole process `pvc://`, no local copy.

---

## Dual Flywheel

```mermaid
flowchart LR
  subgraph A[Flywheel A — Breadth]
    A1[20 models<br/>Qwen 0.6B→57B, Granite, Llama, Gemma, MoE<br/>Qwen3-30B-A3B 3B-active, Phi, DeepSeek, JetMoE]
    A2[W1-W5 workloads<br/>care 64→64, RAG 2048→64, multiturn 10×]
    A3[C1 baseline<br/>1 replica, 8-32c/32-64Gi, KV 10-40Gi]
    A1 --> A2 --> A3
  end
  A -->|GREEN Async 10s + quality≥2<br/>+ outliers p95<1.5×SLO / MoE inversion| B
  subgraph B[Flywheel B — Depth]
    B1[C4 KV40]
    B2[C5 llm-d 4× prefix-aware]
    B3[C6 quant int8 / spec-decode / fusion]
    B1 --> B2 --> B3
  end
  B --> EVID
```

- **A breadth** finds candidates (many models × W1-W5 at C1, batch-of-5, `quality_score 0-3`).
- **B depth** optimizes winners (C4→C6 on `GREEN` + outliers when `breadth+depth` clear).
- **Failure:** A fails → pull next new model; B fails → add new one — wheel never stalls.

**Current:** T1 `qwen2.5-3b` 7.3s p50 ✅, T2 `granite-8b` 6.3s ✅, T3 `qwen14b` 27s RED, T4 MoE 59Gi loading (3B-active test: does sparsity beat dense 14B on Xeon?).

---

## Event Workflow (one cell)

```mermaid
sequenceDiagram
  participant AUTO as flywheel-auto-20.sh
  participant PVC as PVC nfs-storage
  participant JOB as Job/pull hf_transfer
  participant IS as InferenceService
  participant SOAK as Job/soak httpx
  participant EV as evidence/*.md
  AUTO->>PVC: create 10-120Gi RWX if not Bound
  AUTO->>JOB: snapshot_download(repo, /weights, HF_TOKEN)
  JOB-->>PVC: 6-60Gi, config.json
  AUTO->>IS: predictor vllm-cpu-x86 pvc://weights 32c/48Gi
  IS-->>PVC: mount /mnt/models, load 37s-559s (2-16 shards)
  IS-->>AUTO: Ready True (startup probe /health)
  AUTO->>SOAK: W1/W3 10 req, p50/p95/rps+quality via /v1/chat|/v1/completions
  SOAK-->>AUTO: 200, p50 7.3s/6.3s/27s
  AUTO->>EV: write docs/evidence/oberon-T*.md + benchmark_rubric.yaml
  EV-->>AUTO: RAG AMBER→GREEN when quality≥2
```

**Measured, not synthetic:** `gateway_soak.py --mock` for CI, `cache_routing_sim.py` for 61.8%→90.2% hit ratio, `capacity_model.py` for fleet math — but publish only `evidence/` from Oberon.

---

## Quick Start

```bash
# On Oberon (whole process on-cluster)
export KUBECONFIG=/tmp/oberon-kubeconfig
export HF_TOKEN=hf_...  # Secret/hf-token, not in repo
HF_TOKEN=$HF_TOKEN ./tools/synthetic/flywheel-auto-20.sh --from 2  # sequential, batch-of-5
# Or dry run
./tools/synthetic/flywheel-auto-20.sh --dry-run
# Synthetic checks
python3 -m pytest tests/unit/test_oberon_cpu_synthetic.py -q
```

**Docs:** `tools/synthetic/README.md`, `tests/validation_matrix_oberon_cpu.yaml` (RAG), `features/oberon_cpu_flywheel.feature` (BDD), `docs/decisions/`.

**License:** Apache 2.0
