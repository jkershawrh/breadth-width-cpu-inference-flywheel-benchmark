"""Publish an already-reviewed candidate to pre-created private GitHub repos."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

from prepare_candidate import REVISION, bind_quickstarts, check_quickstart

GITHUB_REPO = re.compile(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?")


def release_ref(revision):
    return f"refs/heads/work-in-progress-{revision[:12]}"


def repository(url, owner):
    match = GITHUB_REPO.fullmatch(url)
    if not match or match[1].casefold() != owner.casefold() or match[2] in {".", ".."}:
        raise ValueError("Expected a credential-free GitHub URL under the approved repository owner.")
    return f"{match[1]}/{match[2]}".lower()


def private_repository(name):
    raw = subprocess.check_output(["gh", "api", "--hostname", "github.com", f"repos/{name}"], timeout=30)
    info = json.loads(raw)
    if (
        info["full_name"].casefold() != name or info.get("private") is not True or
        info.get("visibility") != "private" or info.get("archived") or info.get("disabled")
    ):
        raise ValueError(f"{name} must be an active, private GitHub repository.")
    return info["id"]


def git(*args):
    # Ignore ambient Git redirects, push hooks, and credential helpers. Only
    # the GitHub CLI identity configured for this release can authenticate.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    command = [
        "git", "-c", "credential.helper=!gh auth git-credential",
        "-c", "http.followRedirects=false", "-c", "core.hooksPath=" + os.devnull,
        *map(str, args),
    ]
    return subprocess.check_output(command, cwd="/", env=env, timeout=120).decode().strip()


def remote_revision(target):
    listing = git("ls-remote", "--refs", target["url"], target["ref"])
    if not listing:
        return None
    fields = listing.split()
    if len(fields) != 2 or not REVISION.fullmatch(fields[0]) or fields[1] != target["ref"]:
        raise ValueError(f"Unexpected branch result from {target['repository']}.")
    return fields[0]


def targets(bundle, owner, lab_checkout, quickstarts):
    evidence = json.loads((bundle / "evidence.json").read_text(encoding="utf-8"))
    validation = json.loads((bundle / "validation.json").read_text(encoding="utf-8"))
    intake = yaml.safe_load((bundle / "intake.yaml").read_text(encoding="utf-8"))
    revision = evidence["labRevision"]
    if (
        evidence.get("readyToOrder") is not False or evidence.get("status") != "draft" or
        intake["catalog"].get("status") != "draft" or intake["runtime"].get("allowed_exposure_policies") != ["internal"] or
        validation.get("validation_status") != "pass" or validation.get("activation_status") != "blocked" or
        validation.get("checks", {}).get("showroom_build") != "pass" or
        validation["catalog_item_id"] != intake["catalog"]["catalog_item_id"]
    ):
        raise ValueError("Publication requires a validated, internal-only draft candidate.")
    source = intake["sources"]
    lab_name = repository(source["showroom"]["repo_url"], owner)
    if (repository(source["workload"]["repo_url"], owner) != lab_name or any(
        source[role]["revision"] != revision or validation["source_revisions"][role] != revision
        for role in ("showroom", "workload")
    )):
        raise ValueError("The workload and Showroom must point to the same reviewed lab repository and commit.")
    gitops = source["workload"].get("gitops_repo_url")
    if gitops and gitops.casefold() not in {
        f"git@github.com:{lab_name}.git", f"ssh://git@github.com/{lab_name}.git", f"https://github.com/{lab_name}.git",
    }:
        raise ValueError("The GitOps source must point to the reviewed lab repository.")

    by_revision = {rev: checkout for rev, checkout in quickstarts}
    expected = evidence["quickstarts"]
    if not expected or len(quickstarts) != len(expected) or set(by_revision) != {item["revision"] for item in expected}:
        raise ValueError("Supply exactly one checkout for each reviewed quickstart commit.")
    proven = bind_quickstarts(lab_checkout, revision, [
        check_quickstart(by_revision[item["revision"]], item["revision"], item["module"], item["acceptance"])
        for item in expected
    ])
    if proven != expected:
        raise ValueError("The candidate evidence does not match the sources pinned in the lab commit.")
    sources = [(repository(item["repository"], owner), item["revision"], by_revision[item["revision"]]) for item in proven]
    sources.append((lab_name, revision, lab_checkout))
    if len({name for name, _, _ in sources}) != len(sources):
        raise ValueError("Each quickstart and the lab must have its own private repository.")
    result = []
    for name, commit, checkout in sources:
        if not REVISION.fullmatch(commit) or git("-C", Path(checkout).resolve(), "rev-parse", f"{commit}^{{commit}}") != commit:
            raise ValueError(f"Local checkout for {name} does not contain the exact reviewed commit.")
        result.append({
            "repository": name, "revision": commit, "checkout": Path(checkout).resolve(),
            "url": f"https://github.com/{name}.git", "ref": release_ref(commit),
        })
    return result


def publish(sources, apply):
    # Check all repositories before sending any source bytes. Later runs can
    # resume a partial publication without moving an existing branch.
    for target in sources:
        target["repositoryId"] = private_repository(target["repository"])
        current = remote_revision(target)
        if current not in (None, target["revision"]) or (target.get("reuseOnly") and current is None):
            raise ValueError(f"Publication ref is already occupied in {target['repository']}.")

    result = []
    for target in sources:
        name, ref, commit = (target[key] for key in ("repository", "ref", "revision"))
        if private_repository(name) != target["repositoryId"]:
            raise ValueError(f"Repository identity changed for {name}.")
        current = remote_revision(target)
        if current is None and target.get("reuseOnly"):
            raise ValueError(f"The reusable QuickStart ref disappeared in {name}.")
        if current is None and apply:
            with tempfile.TemporaryDirectory(prefix="praxis-publish-") as directory:
                git("-C", directory, "init", "--quiet")
                git("-C", directory, "fetch", "--no-tags", "--", target["checkout"], commit)
                # An empty lease requires a missing ref, even if a concurrent
                # writer could otherwise be fast-forwarded by this commit.
                try:
                    git("-C", directory, "push", f"--force-with-lease={ref}:", "--", target["url"], f"{commit}:{ref}")
                except subprocess.CalledProcessError:
                    if remote_revision(target) != commit:
                        raise
            current = remote_revision(target)
        if current not in (None, commit) or (apply and current != commit):
            raise ValueError(f"The remote ref for {name} is no longer in the expected state.")
        if private_repository(name) != target["repositoryId"]:
            raise ValueError(f"Repository identity changed for {name}.")
        result.append({"repository": name, "repositoryId": target["repositoryId"], "revision": commit,
                       "ref": ref, "verifiedPrivateRef": current == commit})
    return {"published": all(row["verifiedPrivateRef"] for row in result), "readyToOrder": False, "sources": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--owner", required=True, help="Approved GitHub repository owner")
    parser.add_argument("--lab", type=Path, required=True)
    parser.add_argument("--quickstart", nargs=2, action="append", required=True, metavar=("COMMIT", "CHECKOUT"))
    parser.add_argument("--publish", action="store_true", help="Create missing review refs; default is read-only")
    args = parser.parse_args()
    try:
        sources = targets(args.bundle, args.owner, args.lab, args.quickstart)
        print(json.dumps(publish(sources, args.publish), indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError, subprocess.SubprocessError) as error:
        print(f"Private publication could not complete: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
