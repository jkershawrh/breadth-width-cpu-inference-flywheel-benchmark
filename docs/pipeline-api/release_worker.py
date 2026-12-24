"""Consume private draft requests through the no-order release gates."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from uuid import UUID

import requests
import yaml

from prepare_candidate import check_quickstart, git
from publish_candidate import git as private_git
from publish_candidate import private_repository, publish, release_ref, remote_revision, repository, targets
from quickstart_contracts import reusable_quickstarts
from release_handoff import check_result, draft_digest
from review_release import review
from submit_release_review import review_payload, worker_request
from validate_proposal import MAX_CASES_FILE, MAX_SOURCE, ValidationError, read_limited, validate
from verify_rehearsal import PINNED_IMAGE, Rejected

MODULE = re.compile(r"[a-z][a-z0-9_]{1,47}\.py")


def read_json(path):
    return json.loads(path.read_bytes())


def record(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        scratch = Path(temporary.name)
        try:
            temporary.write(json.dumps(value, indent=2).encode() + b"\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            scratch.replace(path)
        finally:
            scratch.unlink(missing_ok=True)


@contextmanager
def locked(directory):
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def inside(directory, name):
    path = (directory / name).resolve()
    if directory not in path.parents:
        raise ValueError("The release adapter returned a path outside the run directory.")
    return path


def cached(directory, name, action, check=None):
    path = directory / (name + ".json")
    retained = path.is_file()
    value = read_json(path) if retained else action()
    if check is not None:
        check(value)
    if not retained:
        record(path, value)
    return value


def run_adapter(args, stage, directory, *extra):
    output = subprocess.check_output(
        [str(args.adapter), stage, str(directory / "request.json"), str(directory), *extra],
        cwd=directory, timeout=900, stdin=subprocess.DEVNULL,
    )
    value = json.loads(output)
    if not isinstance(value, dict):
        raise ValueError(f"The {stage} adapter must return a JSON object.")
    return value


def reuse_sources(args, request, directory):
    plan = request.get("plan", {})
    selected = plan.get("reusedQuickStarts", {})
    if not selected:
        return {}
    if selected != reusable_quickstarts(plan["quickstarts"]):
        raise ValueError("The draft's reusable QuickStart pins are not approved by this release worker.")
    sources = {}
    for name, pin in selected.items():
        repo = repository(pin["repository"], args.owner)
        revision = pin["revision"]
        target = {"repository": repo, "url": f"https://github.com/{repo}.git", "ref": release_ref(revision)}
        if not MODULE.fullmatch(name) or not private_repository(repo) or remote_revision(target) != revision:
            raise ValueError(f"The reusable QuickStart {name} must already have its reviewed private ref.")
        checkout = directory / f"reused-{name}"
        if not checkout.exists():
            with tempfile.TemporaryDirectory(dir=directory) as scratch:
                private_git("-C", scratch, "init", "--quiet")
                private_git("-C", scratch, "fetch", "--depth=1", "--no-tags", "--", target["url"], target["ref"])
                if private_git("-C", scratch, "rev-parse", "FETCH_HEAD") != revision:
                    raise ValueError(f"The reusable QuickStart {name} changed during fetch.")
                private_git("-C", scratch, "checkout", "--quiet", "--detach", revision)
                Path(scratch).rename(checkout)
        if git(checkout, "rev-parse", "HEAD").decode().strip() != revision or git(
            checkout, "status", "--porcelain", "--untracked-files=all"
        ):
            raise ValueError(f"The reusable QuickStart {name} checkout differs from its approved commit.")
        receipt = json.loads(git(checkout, "show", f"{revision}:acceptance.json"))
        check_quickstart(checkout, revision, name, receipt)
        sources[name] = git(checkout, "show", f"{revision}:{name}")
    return sources


def verify_proposals(args, request, directory):
    accepted = directory / "accepted"
    accepted.mkdir(exist_ok=True, mode=0o700)
    reused = reuse_sources(args, request, directory)
    proposed = [(item["path"], item["content"].encode()) for item in request["code"]]
    if not 1 <= len(proposed) + len(reused) <= 3:
        raise ValueError("A release requires one to three selected modules.")
    result = {}
    for name, source in [*proposed, *reused.items()]:
        if not MODULE.fullmatch(name) or name in result or not 1 <= len(source) <= MAX_SOURCE:
            raise ValueError("The draft must contain distinct, bounded Python modules.")
        cases = read_limited(args.cases / (name + ".json"), MAX_CASES_FILE)
        cases_digest = hashlib.sha256(cases).hexdigest()
        original_digest = hashlib.sha256(source).hexdigest()
        filename = accepted / name
        receipt_file = accepted / (name + ".json")
        if receipt_file.is_file():
            receipt = read_json(receipt_file)
        else:
            receipt = cached(accepted, name + ".initial", lambda: validate(args.runner_image, source, cases))
            for attempt, suffix in enumerate(("", "-2"), 1):
                if receipt["passed"] or name in reused:
                    break
                # Cases and expected outputs stay with the verifier.
                repaired = cached(accepted, name + ".repair" + suffix,
                                  lambda: run_adapter(args, "repair", directory, name, str(attempt)))
                source = repaired["content"].encode()
                if not 1 <= len(source) <= MAX_SOURCE or not repaired.get("modelPrompts"):
                    raise ValueError("A repair must return bounded source and its actual model prompts.")
                receipt = cached(accepted, name + ".recheck" + suffix,
                                 lambda: validate(args.runner_image, source, cases))
            if not receipt["passed"]:
                raise ValueError(f"Independent acceptance failed for {name}.")
            filename.write_bytes(source)
            receipt = {**receipt, "originalSourceSha256": original_digest}
            record(receipt_file, receipt)
        if (
            receipt.get("passed") is not True or receipt.get("runnerImage") != args.runner_image
            or receipt.get("sourceSha256") != hashlib.sha256(filename.read_bytes()).hexdigest()
            or receipt.get("casesSha256") != cases_digest or receipt.get("originalSourceSha256") != original_digest
            or (name in reused and receipt.get("sourceSha256") != original_digest)
        ):
            raise ValueError(f"The retained acceptance evidence does not match {name}.")
        result[name] = receipt
    return result


def candidate_paths(args, request, directory, accepted):
    prepared = cached(directory, "candidate", lambda: run_adapter(args, "prepare", directory))
    bundle = inside(directory, prepared["bundle"])
    lab = inside(directory, prepared["lab"])
    refs = [(row["revision"], inside(directory, row["checkout"])) for row in prepared["quickstarts"]]
    sources = targets(bundle, args.owner, lab, refs)
    candidate = read_json(bundle / "evidence.json")
    modules = {row["module"]: row["acceptance"] for row in candidate["quickstarts"]}
    if modules != accepted or len(modules) != len(refs):
        raise ValueError("The candidate must contain exactly the independently tested modules.")
    reused = request.get("plan", {}).get("reusedQuickStarts", {})
    for row, target in zip(candidate["quickstarts"], sources):
        if row["module"] in reused:
            pin = reused[row["module"]]
            if (target["repository"], target["revision"]) != (repository(pin["repository"], args.owner), pin["revision"]):
                raise ValueError("The lab must pin the approved reusable QuickStart without rewriting it.")
            target["reuseOnly"] = True
    security = read_json(lab.parent / "source-security.json")
    expected_revisions = {candidate["labRevision"], *(revision for revision, _ in refs)}
    if (
        {report.get("revision") for report in security.values()} != expected_revisions
        or len(security) != len(refs) + 1
        or any(not report.get("gitleaksVersion") or report.get("highOrCriticalAdvisories") != []
               for report in security.values())
    ):
        raise ValueError("Private publication requires clean security receipts for every exact source revision.")
    capture = read_json(inside(directory, prepared["console"])) if request["plan"].get("operatorConsole") else None
    return bundle, sources, capture, candidate["labRevision"], security


def release(args, request, directory):
    accepted = verify_proposals(args, request, directory)
    bundle, sources, capture, revision, source_security = candidate_paths(args, request, directory, accepted)
    publication = cached(directory, "publication", lambda: publish(sources, apply=True))
    permission_profile = yaml.safe_load((bundle / "intake.yaml").read_bytes())["runtime"].get("learner_permission_profile")
    def built_candidate(built):
        if built["labRevision"] != revision or not PINNED_IMAGE.fullmatch(built["contentImage"]):
            raise ValueError("The build must identify a digest for the published revision.")

    def gitops_candidate(gitops):
        if gitops.get("revision") != revision or gitops.get("synced") is not False:
            raise ValueError("The private GitOps render did not verify the published revision without syncing.")
        if (permission_profile or request["plan"].get("operatorConsole")) and gitops.get("showroomRevision") != revision:
            raise ValueError("The private GitOps render did not verify the scoped Showroom revision.")

    def reviewed_rehearsal(rehearsal):
        if rehearsal.get("contentImage") != built["contentImage"]:
            raise ValueError("The private rehearsal did not use the built image.")
        security = rehearsal.get("runtimeSecurity", {})
        advisories = security.get("highOrCriticalAdvisories")
        if (
            security.get("labRevision") != revision or security.get("contentImage") != built["contentImage"]
            or security.get("renderedPermissions") != (permission_profile or "rollout")
            or security.get("scanFailures") != {}
            or not re.fullmatch(r"[a-f0-9]{64}", security.get("renderedSha256", ""))
            or not isinstance(advisories, dict) or built["contentImage"] not in advisories
            or any(findings != [] for findings in advisories.values())
        ):
            raise ValueError("The private rehearsal requires revision-bound runtime security evidence.")
        return {**review(bundle, args.owner, publication, rehearsal),
                "sourceSecurity": source_security, "runtimeSecurity": security}

    built = cached(directory, "build", lambda: run_adapter(args, "build", directory), built_candidate)
    cached(directory, "gitops", lambda: run_adapter(args, "gitops", directory), gitops_candidate)
    rehearsal = cached(directory, "rehearsal", lambda: run_adapter(args, "rehearse", directory), reviewed_rehearsal)
    reviewed = reviewed_rehearsal(rehearsal)
    payload = review_payload(request, reviewed, bundle, capture)
    record(directory / "review.json", reviewed)
    run_adapter(args, "activate", directory)
    return callback(request["runId"], payload)


def callback(run, payload):
    review = payload["review"]
    for attempt in range(3):
        response = worker_request("POST", run, json=payload)
        if response.status_code != 202:
            raise ValueError(f"Release callback returned HTTP {response.status_code}.")
        for _ in range(20):
            response = worker_request("GET", run)
            response.raise_for_status()
            state = response.json()
            if state["status"] == "verified":
                result = state["readyRelease"]
                check_result(result, review["labRevision"])
                if result.get("readyToOrder") is not True or result.get("catalogId") != review["catalogId"]:
                    raise ValueError("The verified run does not match the reviewed catalog item.")
                return result
            if state["status"] in {"blocked", "failed"}:
                if state["detail"] != "Launchpad capacity preview is unavailable." or attempt == 2:
                    raise ValueError(state["detail"])
                break
            time.sleep(2)
        else:
            raise ValueError("Waiting for Launchpad readiness timed out.")
        time.sleep(2)
    raise RuntimeError("Unreachable capacity retry state.")


def consume(args, path):
    request = read_json(path)
    run = UUID(request["runId"])
    if run.version != 4 or path.name != f"{run}.json" or request["draftSha256"] != draft_digest(request):
        raise ValueError("The release request must match its UUID and draft fingerprint.")
    directory = args.state / str(run)
    directory.mkdir(mode=0o700, exist_ok=True)
    with locked(directory):
        retained = cached(directory, "request", lambda: request)
        if retained != request:
            raise ValueError("The run is already bound to a different draft.")
        return cached(directory, "ready", lambda: release(args, request, directory))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True, help="Independent verifier fixtures, named MODULE.py.json")
    parser.add_argument("--adapter", type=Path, required=True, help="Trusted site-specific release adapter executable")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--runner-image", required=True)
    parser.add_argument("--run", type=UUID, help="Consume only this run ID")
    parser.add_argument("--wait-for-request", type=int, default=0, metavar="SECONDS",
                        help="Wait for the selected request to appear in the shared queue")
    args = parser.parse_args()
    if args.wait_for_request < 0 or (args.wait_for_request and not args.run):
        parser.error("--wait-for-request requires --run and a nonnegative timeout")
    args.state = args.state.resolve()
    args.adapter = args.adapter.resolve()
    args.state.mkdir(mode=0o700, parents=True, exist_ok=True)
    paths = [args.queue / f"{args.run}.json"] if args.run else sorted(args.queue.glob("*.json"))
    if args.wait_for_request:
        deadline = time.monotonic() + args.wait_for_request
        while not paths[0].is_file() and time.monotonic() < deadline:
            time.sleep(1)
    failed = False
    for path in paths:
        try:
            print(json.dumps({"runId": path.stem, "readyRelease": consume(args, path)}), flush=True)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError,
                requests.RequestException, yaml.YAMLError, Rejected, ValidationError) as error:
            print(f"Release {path.stem} stopped: {error}", file=sys.stderr, flush=True)
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
