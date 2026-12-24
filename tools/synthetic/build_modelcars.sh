#!/usr/bin/env bash
# Build + push modelcar OCI images for Oberon (fastest cluster access).
# Each ./models/<name> becomes oci://<registry>/<name>:<date>
#
# Usage:
#   ./tools/synthetic/build_modelcars.sh quay.io/jkershawrh
#   ./tools/synthetic/build_modelcars.sh quay.io/jkershawrh --push-only qwen3-30b-a3b
# Requires: podman or docker, access to target registry (podman login / docker login)

set -euo pipefail

REGISTRY="${1:-}"
if [[ -z "$REGISTRY" ]]; then
  echo "Usage: $0 <registry/org>  e.g. $0 quay.io/jkershawrh" >&2
  exit 2
fi
shift || true

DATE_TAG="$(date +%Y-%m-%d)"
ENGINE="podman"
if ! command -v podman >/dev/null 2>&1; then
  ENGINE="docker"
fi
if ! command -v "$ENGINE" >/dev/null 2>&1; then
  echo "Need podman or docker" >&2
  exit 3
fi

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MODELS_DIR="$ROOT/models"

if [[ ! -d "$MODELS_DIR" ]]; then
  echo "No $MODELS_DIR — run pull_models.py first" >&2
  exit 4
fi

# Filter: if extra args given, treat as model dir names to build
FILTER=("$@")
if [[ ${#FILTER[@]} -gt 0 ]]; then
  echo "Filter: ${FILTER[*]}"
fi

for dir in "$MODELS_DIR"/*; do
  [[ -d "$dir" ]] || continue
  name="$(basename "$dir")"
  # Apply filter if any
  if [[ ${#FILTER[@]} -gt 0 ]]; then
    skip=true
    for f in "${FILTER[@]}"; do
      if [[ "$name" == "$f" ]]; then skip=false; break; fi
    done
    if $skip; then continue; fi
  fi

  # Must have at least config.json or tokenizer
  if [[ ! -f "$dir/config.json" && ! -f "$dir/tokenizer.json" ]]; then
    echo "Skip $name — no config.json (incomplete download)" >&2
    continue
  fi

  IMAGE="$REGISTRY/$name:$DATE_TAG"
  echo ""
  echo "=== $name → $IMAGE ==="

  # Minimal modelcar Dockerfile: FROM scratch + COPY
  # Use UBI micro as base for OCI compat, or scratch if cluster supports it
  # We use scratch + explicit copy for smallest pull
  TMPDIR="$(mktemp -d)"
  cat > "$TMPDIR/Dockerfile" <<EOF
FROM scratch
COPY models/$name /models
EOF

  echo "Building $IMAGE with $ENGINE..."
  "$ENGINE" build -f "$TMPDIR/Dockerfile" -t "$IMAGE" "$ROOT"

  echo "Pushing $IMAGE..."
  "$ENGINE" push "$IMAGE"

  echo "Pushed: oci://$IMAGE"
  echo "Use in LLMInferenceService: modelUri: oci://$IMAGE"

  rm -rf "$TMPDIR"
done

echo ""
echo "All modelcars pushed. Example LLMInferenceService snippet:"
echo "  modelUri: oci://$REGISTRY/<name>:$DATE_TAG"
echo "  (replace <name> with e.g. qwen3-30b-a3b, qwen2.5-3b, granite-8b)"
