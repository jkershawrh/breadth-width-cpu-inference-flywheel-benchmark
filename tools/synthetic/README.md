# Synthetic harness — local, no cluster required

Three tools for Doron's early play. All run on a laptop; none need OpenShift, GPU, or model weights.

| Tool | What it proves | How to run | Output for |
|---|---|---|---|
| `gateway_soak.py` | Gateway scales (p50/p95 vs concurrency, drift) | `python tools/synthetic/gateway_soak.py --mock --concurrency 2,8,16 --duration 10` | Platform team: "gateway holds p95" |
| `cache_routing_sim.py` | llm-d prefix-cache value on Xeon (61.8%→90.2% hit, 2.46× TTFT) | `python tools/synthetic/cache_routing_sim.py --replicas 4 --conversations 11 --turns 10 --runs 200` | Architect: "why 50 replicas need llm-d" |
| `capacity_model.py` | Telco fleet sizing (1000 Xeons → replicas/nodes/cost) | `python tools/synthetic/capacity_model.py --fleet-cores 20000 --concurrent-sessions 500` | CFO: "what 500 concurrent care sessions cost" |

All emit `--json` for `claim_registry.yaml` / evidence bundles. Absolute ms are synthetic — **ratios are the claim**. Re-ground with `--first-turn-ms/--hit-ms` or real tok/s after a lab run on `rhgaudi3s2` / customer Xeon.

## Quick demo

```bash
python tools/synthetic/cache_routing_sim.py --json > /tmp/cache.json
python tools/synthetic/capacity_model.py --concurrent-sessions 500 --avg-output-tokens 128 --target-p95-s 5 --json > /tmp/cap.json
python tools/synthetic/gateway_soak.py --mock --duration 5 --json > /tmp/soak.json
```

Live (needs port-forward):
```bash
PRAXIS_BASE_URL=http://127.0.0.1:8080 PRAXIS_MODEL=lab-model python tools/synthetic/gateway_soak.py --live --concurrency 8 --duration 15
```
