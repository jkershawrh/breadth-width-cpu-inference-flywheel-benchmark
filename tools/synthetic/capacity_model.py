#!/usr/bin/env python3
"""
Capacity model for 1000-Xeon telco fleet.

Inputs: fleet size, per-replica sizing, tok/s per model, concurrency target.
Outputs: replicas needed, nodes, cost/tokens, and the GPU add-on trigger.

Grounded in lab measurements (migration/cpu-pool-tuning.md):
  qwen25-3b-cpu:  4.6 tok/s (short answers, few seconds)
  granite-31-8b-cpu: 2.55 tok/s (longer, 8K ctx)
  accelerator: ~20-36x faster on decode (lab soak)

No live cluster needed — this is planning math for Doron's early play.

Usage:
  python tools/synthetic/capacity_model.py --fleet-cores 20000 --concurrent-sessions 500 --json
  python tools/synthetic/capacity_model.py --help
"""

import argparse
import json
import math

# Lab-grounded defaults (tok/s per replica, bf16, eager, 1 NUMA domain)
MODEL_TOKS = {
    "qwen25-3b-cpu": 4.6,
    "granite-31-8b-cpu": 2.55,
    "qwen3-0.6b-cpu": 6.0,  # Intel 6980P Qwen3-0.6B extrap. — higher than lab's 3B
    "granite-31-8b-gaudi": 70.0,  # ~27x CPU 8B (lab 20-36x range midpoint)
}


def capacity(
    fleet_cores: int = 20000,  # 1000 Xeons × ~20 cores usable per NUMA domain × N domains
    concurrent_sessions: int = 20,
    avg_output_tokens: int = 128,
    target_p95_s: float = 5.0,  # SLO: answer in 5s p95
    model: str = "qwen25-3b-cpu",
    cores_per_replica: int = 24,  # 1 NUMA node (lab: 24 physical cores)
    kv_gib_per_replica: int = 40,  # Intel 6980P ref: 40 GiB
):
    tok_per_s_per_replica = MODEL_TOKS.get(model, 4.6)

    # Tokens per second the fleet must sustain: sessions × tokens / SLO
    # Simplified: concurrent sessions each need avg_output_tokens within target_p95_s
    required_toks = concurrent_sessions * avg_output_tokens / target_p95_s

    replicas = math.ceil(required_toks / tok_per_s_per_replica) if tok_per_s_per_replica else 0
    cores_needed = replicas * cores_per_replica
    nodes_needed = math.ceil(cores_needed / 64) if cores_needed else 0  # ~64 cores per Xeon usable

    fleet_util = cores_needed / fleet_cores if fleet_cores else 0

    # Cost proxy: $/M tokens (relative, not price list — use for CPU vs GPU compare)
    # CPU: $0.08/M (amortized Xeon), GPU: $1.20/M (amortized Gaudi/H100) — illustrative 15x
    cpu_cost_per_m = 0.08
    gpu_cost_per_m = 1.20
    tokens_per_hour = required_toks * 3600
    m_tokens_per_hour = tokens_per_hour / 1e6
    hourly_cpu_cost = m_tokens_per_hour * cpu_cost_per_m

    # GPU add-on trigger: if SLO < 2s or avg_output_tokens > 512, CPU can't meet it
    gpu_recommended = target_p95_s < 2.0 or avg_output_tokens > 512

    return {
        "fleet_cores": fleet_cores,
        "model": model,
        "tok_per_s_per_replica": tok_per_s_per_replica,
        "concurrent_sessions": concurrent_sessions,
        "avg_output_tokens": avg_output_tokens,
        "target_p95_s": target_p95_s,
        "required_toks_per_s": round(required_toks, 1),
        "replicas": replicas,
        "cores_needed": cores_needed,
        "nodes_needed": nodes_needed,
        "fleet_utilization": round(fleet_util, 4),
        "kv_total_gib": replicas * kv_gib_per_replica,
        "tokens_per_hour": int(tokens_per_hour),
        "hourly_cost_proxy_usd": round(hourly_cpu_cost, 2),
        "cost_per_m_tokens_usd": cpu_cost_per_m,
        "gpu_add_on_recommended": gpu_recommended,
        "gpu_add_on_reason": "p95 <2s or long generation (>512 tok) — 20-36x faster on accel" if gpu_recommended else "CPU meets SLO for this workload shape",
        "notes": "Grounded in praxis-lab lab: qwen 4.6 tok/s, granite 2.55 tok/s, accel 20-36x. Intel Xeon 6980P: 4x40GiB KV, AMX bf16. Adjust tok/s with lab re-measure.",
    }


def main():
    ap = argparse.ArgumentParser(description="Telco Xeon capacity planner (synthetic, no cluster)")
    ap.add_argument("--fleet-cores", type=int, default=20000, help="Usable cores in fleet (default 20000 ≈ 1000 Xeons ×20c)")
    ap.add_argument("--concurrent-sessions", type=int, default=500, help="Concurrent care/NOC sessions")
    ap.add_argument("--avg-output-tokens", type=int, default=128, help="Avg answer length (tokens)")
    ap.add_argument("--target-p95-s", type=float, default=5.0, help="p95 SLO seconds")
    ap.add_argument("--model", default="qwen25-3b-cpu", choices=list(MODEL_TOKS.keys()))
    ap.add_argument("--cores-per-replica", type=int, default=24)
    ap.add_argument("--kv-gib-per-replica", type=int, default=40)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    out = capacity(
        fleet_cores=args.fleet_cores,
        concurrent_sessions=args.concurrent_sessions,
        avg_output_tokens=args.avg_output_tokens,
        target_p95_s=args.target_p95_s,
        model=args.model,
        cores_per_replica=args.cores_per_replica,
        kv_gib_per_replica=args.kv_gib_per_replica,
    )

    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Fleet: {out['fleet_cores']} cores  Model: {out['model']} ({out['tok_per_s_per_replica']} tok/s/replica)")
        print(f"Load: {out['concurrent_sessions']} concurrent × {out['avg_output_tokens']} tok within {out['target_p95_s']}s p95")
        print(f"  Required tok/s: {out['required_toks_per_s']:.1f}")
        print(f"  Replicas: {out['replicas']}  Cores: {out['cores_needed']}  Nodes (~64c): {out['nodes_needed']}")
        print(f"  Fleet util: {out['fleet_utilization']:.1%}  KV total: {out['kv_total_gib']} GiB")
        print(f"  Tokens/hour: {out['tokens_per_hour']:,}  Cost proxy: ${out['hourly_cost_proxy_usd']}/hr (${out['cost_per_m_tokens_usd']}/M)")
        print(f"  GPU add-on: {'YES — ' + out['gpu_add_on_reason'] if out['gpu_add_on_recommended'] else 'no — ' + out['gpu_add_on_reason']}")


if __name__ == "__main__":
    main()
