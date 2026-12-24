#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: bash prepare-build.sh BUILD_ROOT SYNTHETIC_FIXTURE_WAV" >&2
  exit 2
fi

api_dir="$(cd "$(dirname "$0")" && pwd)"
sibling_dir="$(cd "$api_dir/../../.." && pwd)"
context="$1/docs/pipeline-api"
fixture="$2"
mkdir -p "$context/factory" "$context/releases"
cp "$api_dir"/{Dockerfile,app.py,authoring_client.py,draft_author.py,order_client.py,quickstart_contracts.py,release_handoff.py,scaffold.py,verify_lab.py,verify_inventory.py} "$context/"
for profile in rollout-release stock-release; do
  mkdir -p "$context/$profile"
  cp "$api_dir/$profile"/contract.yaml "$api_dir/$profile"/companion*.yaml "$context/$profile/"
done
mkdir -p "$context/stock-audit-release"
cp "$api_dir/stock-audit-release/contract.yaml" "$context/stock-audit-release/"
git -C "$sibling_dir/quickstart-factory" archive 635e65282b214a02cd75d37fd0b4ab4d391e1e32 \
  scripts/init_repo.py templates/skeleton | tar -x -C "$context/factory"
cp -R "$api_dir"/profiles/. "$context/releases/"
cp "$fixture" "$context/releases/cpu-audio/fixture.wav"

python3 - "$sibling_dir" "$context/releases" <<'PY'
import json
import subprocess
import sys
from pathlib import Path

sibling_dir, output = map(Path, sys.argv[1:])
for manifest_path in output.glob("*/manifest.json"):
    manifest = json.loads(manifest_path.read_text())
    sources = {**manifest["quickstarts"], "lab": manifest["lab"]}
    for name, source in sources.items():
        checkout = sibling_dir / source["repository"].rsplit("/", 1)[-1]
        command = ["git", "-C", str(checkout), "archive", source["revision"]]
        if name == "lab":
            command.extend(source.get("buildPaths", ["pilot/chart"]))
        archive = subprocess.check_output(command)
        target = manifest_path.parent / name
        target.mkdir()
        subprocess.run(["tar", "-xf", "-", "-C", str(target)], input=archive, check=True)
        if name == "lab":
            (target / "pilot" / "chart").rename(target / "chart")
            (target / "pilot").rmdir()
PY
