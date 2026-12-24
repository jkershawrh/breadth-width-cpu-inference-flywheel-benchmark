# One Managed Endpoint for Your Xeon Fleet — Early Sales Brief
**For: Doron | Customer: Philippines Telco (Amdocs on OpenShift) | Intel + Red Hat**

> **One-liner:** You already own the Xeons. OpenShift AI gives you one managed API for every model on them — no new hardware to start. Add accelerator later only where latency pays.

---

## Why this customer is a perfect CPU-first fit

- **Inventory they already have:** 1000s of Intel Xeon cores — same general-purpose OpenShift nodes that run BSS today. Typical fleets show real CPU use far below reserved — headroom is already paid for.
- **Problem to solve first:** Care, billing/BSS Q&A, NOC triage, RAG on runbooks — short prompts, short answers, high concurrency. These are *routing & platform* problems, not accelerator problems.
- **Amdocs reality:** They run Amdocs CES / aOS — **designed to run on Red Hat OpenShift**. Dell + Red Hat + Amdocs already sell Network AIOps as `Ingest → Decide (OpenShift AI) → Observe → Act`. We slot in, not rip out.
- **Sovereignty win for PH:** On-prem inference on RHEL/OpenShift keeps subscriber data in-country. No cloud data-plane needed to start. This is the Amdocs "sovereign telco" pattern (Mar 2026) — aOS on OpenShift AI, subscriber data never leaves perimeter.

---

## What Red Hat product does here (not a lab hack)

**Red Hat OpenShift AI 3.4+ officially supports CPU inference on Intel Xeon 6** (Sapphire Rapids / Granite Rapids, AMX).

- **Runtime:** `vLLM CPU ServingRuntime for KServe` — product image `registry.redhat.io/rhaii/vllm-cpu-rhel9:3.4.0` (UBI, AMX-enabled, 4th Gen Xeon+ minimum).
- **Same KServe path as accelerator:** `InferenceService` (round-robin) or `LLMInferenceService` (llm-d prefix-aware). This is product — not a custom build.
- **Managed endpoint:** Praxis (OpenShift) in front — `PRAXIS_BASE_URL + PRAXIS_MODEL`. Apps send a logical model name; platform holds the upstream key (Secret) and routes. No app rewrites when you change models or add accelerator. (Feb 2027 GA AI Gateway)
- **Live infra we can show:** Both internal demos — **Triforce** and **intel-rh-demo** — run on `Xeon. That's the live infra today — we open the console, no install to tell the story.

> **Source to quote:** Red Hat blog Feb 2 2026 *"Fast and simple AI deployment on Intel Xeon with Red Hat OpenShift"* + July 2026 Intel/Red Hat ref arch (3 control plane + 3 storage + 4 compute on Xeon 6).

---

## Live data Doron can pitch — all measured, not estimated

### Internal demos: Triforce + intel-rh-demo on `ocpv-infra01` 
### CPU pool on `ocpv-infra01` — what the Xeon actually does (`migration/cpu-pool-tuning.md`)

- vLLM CPU binds to **one NUMA node** (`core ids 144..166`, `MEMBIND nodes 0`). `limits.cpu` is a CFS ceiling, not thread count.
- Measured family: `granite-31-8b-cpu` and `qwen25-3b-maas` on CPU vs accelerator — see `demo/README.md` routing table and `migration/cpu-pool-tuning.md` for tok/s family.
- **Honest boundary:** CPU is cheap capacity for short answers; accelerator is 20-36× faster on decode where latency matters. We measured it.

### Intel + Red Hat on Xeon — relative gains you can quote

Same model (`Qwen3-0.6B`), same 4×40 GiB KV replicas on **Xeon 6980P**, OpenShift AI 3.4, only router changed:

- `InferenceService` (round-robin) → `LLMInferenceService` (llm-d prefix-aware): **2.46× mean TTFT, hit rate 61.8% → 90.2%**, cache-reuse 2.03× → 12.30×.
- This is a **ratio on the same hardware** — portable to their Xeon, not a promise about absolute latency.

### Platform realism (from `ocpv-infra01` / `intel-rh-demo` infra)

- Current live infra: `ocpv-infra01` (`intel-rh-demo`) hosts both Triforce and intel-rh-demo. All live numbers Doron shows come from there.

---

## Telco workload menu — what CPU does well (no numbers quoted)

| Telco job | CPU model class | Why Xean | Fits Amdocs where |
|---|---|---|---|
| **Care / BSS copilot** — billing explainer, plan change, Tagalog/EN extraction | 1.7–3B + embedder for RAG | Short turns, TTFT 3s OK | CES care, aOS Cognitive Core |
| **NOC triage** — alarm → root cause → MOP draft | 3–8B + classifier | Classify first, generate second | Network AIOps Decide layer |
| **Fraud/spam Scoring** | Embedder + 1–3B | Batch/streaming | Policy filter at gateway |
| **Runbook / ticket RAG** | 8B Granite CPU 8K | Long prompt, short answer — CPU RAM beats HBM | OSS/BSS knowledge base |

**Off CPU (future add-on):** long reasoning, 70B+ sovereign, sub-second SLO. That's the honest boundary — accelerator earns its way in for that 20%.

---

## Land → Expand (early play, not consultancy)

**Week 1 — Prove the managed endpoint (45 min, no accelerator):**
`oc new-project praxis-ai-gateway` → `./runtime-automation/track1/solve.sh` → `validate.py` green. Same flow we use on `ocpv-infra01` (`intel-rh-demo`) and `rhgaudi3s2`. Or open the **live demo console** (`demo/ui`) — browser-reachable, no install.

**Week 2-3 — One workload on their Xeon:**
Deploy `qwen3-1.7B-cpu` + `granite-8B-cpu` via OpenShift AI hardware profile → vLLM CPU ServingRuntime. 2-4 replicas, show RAG on runbooks / billing Q&A. Sovereign, on-prem.

**Add-on — one accelerator pool, same endpoint:**
Add accelerator hardware profile → vLLM accelerator runtime. Policy change only: `REASONING/long-gen → accelerator`. No client change. Flip to `LLMInferenceService` when multi-turn volume justifies llm-d routing.

> No fork of llm-d. Intel maintains CPU, Red Hat ships the image, Amdocs aOS consumes the endpoint.

---

--
 |
## Discovery to leave with

1. Which Xeon gen / cores / RAM per node do we have?
2. What's a typical care/NOC workload?
3. Which workload gets 2 Xeon nodes to prove it next sprint?



---

*All claims: `demo/README.md` + `demo/install/overlays/rhgaudi3s2/host-facts.md` + `migration/cpu-pool-tuning.md` + `evidence/*.md` on this commit; Red Hat blog 2026-02-02 + ref arch 2026-07-15; Intel 2026-09-08 Xeon 6980P llm-d result; Amdocs aOS Feb 3 2026 + Dell/Red Hat/Amdocs MWC 2025.*

*For Doron — early sales, not SOW. Ratios and live demo, not fleet quotes until measured.*
