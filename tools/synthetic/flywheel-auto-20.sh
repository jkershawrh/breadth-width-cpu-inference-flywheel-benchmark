#!/usr/bin/env bash
# Flywheel A auto-discovery — 20 models, sequential on Oberon (256c, pvc://, vllm-cpu)
# Whole process on-cluster: PVC Bound → Job/pull (hf_transfer) → InferenceService → soak W1/W3 → evidence + quality → next
# Usage: HF_TOKEN=$HF_TOKEN ./tools/synthetic/flywheel-auto-20.sh [--from 2] [--dry-run]
# Requires: yq or python3 yaml, oc logged in to Oberon (KUBECONFIG=/tmp/oberon-kubeconfig)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
NS="oberon-cpu-flywheel"
MODELS_YAML="$ROOT/tools/synthetic/models-20.yaml"
DRY_RUN=false
FROM=1
for arg in "$@"; do case $arg in --dry-run) DRY_RUN=true;; --from) FROM=$2; shift;; --from=*) FROM=${arg#*=};; esac; shift || true; done
KUBECONFIG="${KUBECONFIG:-/private/var/folders/qh/kgyp2lln3nb8t1rt2yc1rr4w0000gn/T/oberon-kubeconfig}"
export KUBECONFIG

echo "=== Flywheel A: 20-model discovery, sequential, whole process on Oberon ==="
echo "NS=$NS, FROM=$FROM, DRY_RUN=$DRY_RUN"
echo "Evidence: docs/evidence/oberon-*.md, Benchmarks: tests/benchmark_rubric.yaml"
echo ""

# Parse models via python (no yq needed)
python3 <<PY
import yaml, pathlib
data=yaml.safe_load(pathlib.Path("$MODELS_YAML").read_text())
for i,m in enumerate(data["models"],1):
    print(f"{i:2d}. {m['repo']:45s} -> {m['pvc']:30s} {m['sizeGi']:3d}Gi {m['tier']}")
PY

if [ "$DRY_RUN" = true ]; then echo "dry-run: exiting"; exit 0; fi

# Loop sequentially from FROM
idx=0
python3 <<PY | while read repo pvc size tier; do
import yaml, pathlib
data=yaml.safe_load(pathlib.Path("$MODELS_YAML").read_text())
for m in data["models"]:
    print(f"{m['repo']} {m['pvc']} {m['sizeGi']} {m['tier']}")
PY
idx=$((idx+1))
if [ $idx -lt $FROM ]; then echo "[$idx] $repo — skip (before --from $FROM)"; continue; fi
echo ""
echo "=== [$idx] $repo -> pvc://$pvc ${size}Gi ($tier) ==="

# 1. PVC
if ! oc get pvc "$pvc" -n "$NS" >/dev/null 2>&1; then
  echo "Create PVC $pvc ${size}Gi"
  oc apply -f - <<YAML
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: $pvc, namespace: $NS }
spec: { accessModes: [ReadWriteMany], resources: { requests: { storage: ${size}Gi } }, storageClassName: nfs-storage }
YAML
else
  echo "PVC $pvc exists"
fi

# 2. Pull job if not Bound with model (check for config.json via job log)
job="pull-$(echo $pvc | tr '_' '-' | tr '.' '-' | cut -c1-40)"
# Sanitize job name
job=$(echo "pull-${pvc%-weights}" | tr '_' '-' | cut -c1-63 | sed 's/[^a-z0-9-]//g')
if ! oc get job "$job" -n "$NS" >/dev/null 2>&1; then
  echo "Create Job $job for $repo"
  oc apply -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata: { name: $job, namespace: $NS }
spec:
  backoffLimit: 2
  template:
    spec:
      restartPolicy: Never
      containers:
      - name: pull
        image: registry.access.redhat.com/ubi9/python-312:9.6
        command: ["/bin/bash","-c"]
        args:
        - |
          set -e
          pip install -q huggingface_hub hf_transfer
          export HF_HUB_ENABLE_HF_TRANSFER=1
          echo "Pulling $repo to /weights..."
          python -c "from huggingface_hub import snapshot_download; snapshot_download('$repo', local_dir='/weights', local_dir_use_symlinks=False, token=open('/secrets/HF_TOKEN').read().strip(), max_workers=8)"
          ls -lh /weights | head -10; du -sh /weights; test -f /weights/config.json && echo "config.json yes"
        env: [{name: HF_HUB_ENABLE_HF_TRANSFER, value: "1"}]
        resources: { requests: { cpu: "2", memory: "8Gi" }, limits: { cpu: "4", memory: "16Gi" } }
        volumeMounts: [{name: weights, mountPath: /weights}, {name: hf-token, mountPath: /secrets, readOnly: true}]
      volumes: [{name: weights, persistentVolumeClaim: {claimName: $pvc}}, {name: hf-token, secret: {secretName: hf-token}}]
YAML
else
  echo "Job $job exists — check status"
fi
echo "Wait for Job $job Complete (poll 30s)..."
for i in $(seq 1 60); do
  status=$(oc get job "$job" -n "$NS" -o jsonpath='{.status.conditions[0].type}' 2>&1 || echo "")
  if oc get job "$job" -n "$NS" -o jsonpath='{.status.succeeded}' 2>&1 | grep -q "1"; then echo "Job $job Complete"; break; fi
  if [ $((i % 6)) -eq 0 ]; then echo "  still Running $i*30s..."; oc get jobs -n "$NS" 2>&1 | grep "$job" | head -1; fi
  sleep 30
done

# 3. ServingRuntime per tier (reuse vllm-cpu-x86 or dedicated)
# Use vllm-cpu-x86 for now — will override max_len via dedicated runtime if needed (like qwen14b fix)
# Create InferenceService with 32c/48Gi (scale others to 0 first)
for other in $(oc get inferenceservice -n "$NS" -o name 2>&1 | cut -d/ -f2); do
  if [ "$other" != "$(echo $repo | tr '/' '-' | tr '.' '-' | cut -c1-30 | tr '[:upper:]' '[:lower:]')-cpu" ]; then
    # Scale others to 0 via delete to free node (sequential)
    echo "Scale down other: $other (keep sequential)"
    oc delete inferenceservice "$other" -n "$NS" 2>&1 | head -2 || true
  fi
done
# Create new InferenceService (name sanitize: repo last part + -cpu)
svc=$(echo $repo | awk -F/ '{print $2}' | tr '[:upper:]' '[:lower:]' | tr '.' '-' | cut -c1-40)-cpu
svc=$(echo "$svc" | sed 's/[^a-z0-9-]//g; s/--*/-/g; s/-$//')
echo "Create InferenceService $svc pvc://$pvc"
oc apply -f - <<YAML
apiVersion: serving.kserve.io/v1beta1
kind: InferenceService
metadata: { name: $svc, namespace: $NS }
spec:
  predictor:
    model: { modelFormat: { name: vLLM }, runtime: vllm-cpu-x86, storageUri: pvc://$pvc }
    resources: { requests: { cpu: "32", memory: "64Gi" }, limits: { cpu: "48", memory: "96Gi" } }
YAML
echo "Wait for InferenceService $svc Ready..."
for i in $(seq 1 40); do
  ready=$(oc get inferenceservice "$svc" -n "$NS" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>&1 || echo "")
  if [ "$ready" = "True" ]; then echo "Ready True"; break; fi
  if [ $((i % 4)) -eq 0 ]; then echo "  not Ready $i*30s..."; oc get inferenceservice "$svc" -n "$NS" 2>&1 | head -5; fi
  sleep 30
done

# 4. Soak W1/W3 (same as T1-T3)
echo "Run soak W1/W3 for $svc"
oc delete job "soak-$svc" -n "$NS" 2>&1 | head -2 || true
oc apply -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata: { name: soak-$svc, namespace: $NS }
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      containers:
      - name: soak
        image: registry.access.redhat.com/ubi9/python-312:9.6
        command: ["/bin/bash","-c"]
        args:
        - |
          pip install -q httpx
          python <<'PY'
          import httpx, time, statistics
          svc="$svc"
          url=f"http://{svc}-predictor.$NS.svc.cluster.local:8080/v1/chat/completions"
          # Fallback to completions if chat fails (granite bug)
          def try_chat(payload):
              try:
                  r=httpx.post(url, json=payload, timeout=60.0)
                  if r.status_code==200: return r
                  # fallback
                  url2=url.replace("/v1/chat/completions","/v1/completions")
                  p2={"model":payload["model"],"prompt":payload["messages"][0]["content"],"max_tokens":payload.get("max_tokens",64)}
                  return httpx.post(url2, json=p2, timeout=60.0)
              except Exception as e:
                  return e
          def run(name, content, n=10):
              lat=[]
              for i in range(n):
                  payload={"model":svc,"messages":[{"role":"user","content":content}],"max_tokens":64}
                  t0=time.time()
                  r=try_chat(payload)
                  e=(time.time()-t0)*1000
                  if hasattr(r,'status_code'):
                      lat.append(e)
                      txt=r.json().get("choices",[{}])[0].get("message",{}).get("content","")[:50].replace("\n"," ") if "message" in str(r.json()) else r.json().get("choices",[{}])[0].get("text","")[:50]
                      print(f"{name} {i}: {r.status_code} {e:.0f}ms {txt}")
                  else:
                      print(f"{name} {i} error: {r}")
                      lat.append(99999)
              p50=statistics.median(lat); p95=sorted(lat)[int(len(lat)*0.95)]
              print(f"RESULT {name}: p50={p50:.0f}ms p95={p95:.0f}ms")
              return p50,p95
          print(f"=== {svc} W1 care ===")
          run("W1_care", "Explain my bill: I was charged \$20 extra for data overage. Why?", n=10)
          print(f"=== {svc} W3 RAG ===")
          run("W3_rag", "Summarize this runbook: " + "Step 1: check logs. Step 2: restart pod. "*200, n=10)
          PY
YAML
echo "Wait soak..."
for i in $(seq 1 20); do
  if oc get job "soak-$svc" -n "$NS" -o jsonpath='{.status.succeeded}' 2>&1 | grep -q "1"; then echo "Soak Complete"; oc logs job/soak-$svc -n "$NS" 2>&1 | tail -20; break; fi
  sleep 30; echo "  soak running $i*30s..."
done
echo "[$idx] $repo done — next will need manual evidence scoring (quality 0-3) then continue"
done

echo "=== All 20 done — check evidence ==="
ls -1 docs/evidence/oberon* 2>&1 | wc -l
echo "Next: Flywheel B auto-promotes GREEN (Async 10s + quality>=2) + outliers"
