#!/usr/bin/env python3
"""
Parallel HF pull with hf_transfer — fastest local download.

Reads tools/synthetic/models.yaml, pulls each repo into its local dir in parallel.
HF_TOKEN must be in env (not chat, not file). Uses HF_HUB_ENABLE_HF_TRANSFER=1
for Rust-accelerated transfer when available.

Usage:
  HF_TOKEN=$HF_TOKEN python tools/synthetic/pull_models.py
  HF_TOKEN=$HF_TOKEN python tools/synthetic/pull_models.py --parallel 4 --tiers T1_3B,T4_MoE
  HF_TOKEN=$HF_TOKEN python tools/synthetic/pull_models.py --dry-run

Requires: pip install huggingface_hub hf_transfer  (optional but recommended)
"""
import argparse
import concurrent.futures
import os
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    print("Need PyYAML: pip install PyYAML", file=sys.stderr)
    sys.exit(1)

ROOT = Path(__file__).resolve().parents[2]
MODELS_YAML = ROOT / "tools/synthetic/models.yaml"


def load_models(tiers_filter=None):
    data = yaml.safe_load(MODELS_YAML.read_text())
    tiers = data.get("tiers", {})
    if tiers_filter:
        wanted = {t.strip() for t in tiers_filter.split(",")}
        tiers = {k: v for k, v in tiers.items() if k in wanted}
    # flatten
    items = []
    for tier, repos in tiers.items():
        for r in repos:
            items.append((tier, r["repo"], r["local"]))
    return items


def pull_one(repo: str, local_dir: str):
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if not token:
        return repo, False, "HF_TOKEN not in env — export HF_TOKEN and re-run (don't paste token here)"
    try:
        from huggingface_hub import snapshot_download

        # Enable hf_transfer if installed (env var already set, but library auto-detects)
        local_path = ROOT / local_dir
        local_path.mkdir(parents=True, exist_ok=True)
        snapshot_download(
            repo_id=repo,
            local_dir=str(local_path),
            local_dir_use_symlinks=False,
            token=token,
            max_workers=8,
        )
        return repo, True, str(local_path)
    except Exception as e:
        return repo, False, str(e)


def main():
    ap = argparse.ArgumentParser(description="Parallel HF pull (hf_transfer)")
    ap.add_argument("--parallel", type=int, default=4, help="Concurrent repos (default 4)")
    ap.add_argument("--tiers", type=str, default=None, help="Comma list e.g. T1_3B,T4_MoE")
    ap.add_argument("--dry-run", action="store_true", help="List what would be pulled")
    args = ap.parse_args()

    items = load_models(args.tiers)
    if not items:
        print(f"No tiers matched in {MODELS_YAML}", file=sys.stderr)
        sys.exit(1)

    print(f"Models: {len(items)} across {MODELS_YAML}")
    for tier, repo, local in items:
        print(f"  {tier:8s}  {repo:40s}  → {local}")

    if args.dry_run:
        return

    # Check HF_TOKEN presence once upfront
    if not (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")):
        print("\nERROR: HF_TOKEN not in env. Export it: export HF_TOKEN=hf_... (don't paste in chat)", file=sys.stderr)
        sys.exit(2)

    print(f"\nPulling {len(items)} repos with {args.parallel} workers (HF_HUB_ENABLE_HF_TRANSFER=1 recommended)...")
    # Ensure hf_transfer env for subprocesses that might spawn
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"

    ok = 0
    fail = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        futs = {pool.submit(pull_one, repo, local): (tier, repo) for tier, repo, local in items}
        for fut in concurrent.futures.as_completed(futs):
            tier, repo = futs[fut]
            repo_id, success, msg = fut.result()
            status = "OK" if success else "FAIL"
            print(f"[{status}] {tier} {repo_id}: {msg}")
            if success:
                ok += 1
            else:
                fail += 1

    print(f"\nDone: {ok} ok, {fail} failed. Local dirs under ./models/")
    if fail:
        sys.exit(1)


if __name__ == "__main__":
    main()
