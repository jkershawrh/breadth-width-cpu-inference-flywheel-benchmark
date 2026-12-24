"""Bind a durable release-worker request and its reviewed evidence to one draft."""

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

CATALOG_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
REVISION = re.compile(r"[a-f0-9]{40}")
SCREENSHOT_SHA256 = re.compile(r"[a-f0-9]{64}")
IMAGE = re.compile(r"[^@\s]+@sha256:[a-f0-9]{64}")
JOB = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
REPOSITORY = re.compile(r"https://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")


def assignment(job):
    result = {
        "runId": job["jobId"], "goal": job["prompt"], "plan": job["draftPlan"],
        "code": job["draftCode"], "workshop": job["draftWorkshop"],
        "modelPrompts": job["modelPrompts"],
    }
    return {**result, "draftSha256": draft_digest(result)}


def draft_digest(data):
    draft = {key: value for key, value in data.items() if key != "draftSha256"}
    raw = json.dumps(draft, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(raw).hexdigest()


def publish_request(queue, data):
    queue = Path(queue)
    queue.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = queue / f"{data['runId']}.json"
    with tempfile.NamedTemporaryFile(dir=queue, prefix=".request-", delete=False) as output:
        try:
            output.write(json.dumps(data, ensure_ascii=True).encode())
            output.flush()
            os.fsync(output.fileno())
            try:
                os.link(output.name, target)
            except FileExistsError:
                if json.loads(target.read_bytes()) != data:
                    raise ValueError("A different draft already exists for this run.")
        finally:
            Path(output.name).unlink(missing_ok=True)
    directory = os.open(queue, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def catalog_expectation(review):
    if not isinstance(review, dict):
        raise ValueError("Missing release review.")
    expected = {key: review.get(key) for key in ("catalogId", "labRevision", "contentImage", "learnerJob", "labRepository")}
    formats = (CATALOG_ID, REVISION, IMAGE, JOB, REPOSITORY)
    if not all(isinstance(value, str) and pattern.fullmatch(value) for value, pattern in zip(expected.values(), formats)):
        raise ValueError("The release must identify a catalog item, commit, image digest, learner Job, and private repository.")
    if "learnerPermissionProfile" in review:
        if review["learnerPermissionProfile"] not in {"rollout", "terminal-only"}:
            raise ValueError("Unrecognized learner permissions profile.")
        required_images = {"antora", "proxy", "content", "terminal"}
        pins = review.get("showroomRuntimeImages")
        if (
            not isinstance(pins, dict) or not required_images <= pins.keys() or not pins.keys() <= required_images | {"wetty"}
            or not all(isinstance(value, str) and IMAGE.fullmatch(value) for value in pins.values())
        ):
            raise ValueError("The scoped release requires digest pins for the Showroom runtime images.")
        runtime = review.get("runtimeSecurity")
        sources = review.get("sourceSecurity")
        quickstarts = review.get("quickstartEvidence", [])
        if (
            not isinstance(runtime, dict) or runtime.get("labRevision") != expected["labRevision"]
            or runtime.get("contentImage") != expected["contentImage"]
            or runtime.get("renderedPermissions") != review["learnerPermissionProfile"]
            or runtime.get("scanFailures") != {}
            or not SCREENSHOT_SHA256.fullmatch(str(runtime.get("renderedSha256", "")))
            or not isinstance(runtime.get("highOrCriticalAdvisories"), dict)
            or not {expected["contentImage"], *(pins[key] for key in required_images)}
                   <= runtime["highOrCriticalAdvisories"].keys()
            or any(value != [] for value in runtime["highOrCriticalAdvisories"].values())
            or not isinstance(sources, dict) or len(sources) != len(quickstarts) + 1 or not quickstarts
            or any(not isinstance(report, dict) or not report.get("gitleaksVersion")
                   or report.get("highOrCriticalAdvisories") != [] for report in sources.values())
            or {report.get("revision") for report in sources.values()} != {
                expected["labRevision"], *(entry.get("revision") for entry in quickstarts),
            }
        ):
            raise ValueError("The scoped release requires clean, revision-bound source and runtime security evidence.")
        expected["learnerPermissionProfile"] = review["learnerPermissionProfile"]
        expected["showroomRuntimeImages"] = pins
    return expected


def validate_receipt(job, receipt):
    if not isinstance(receipt, dict) or receipt.get("draftSha256") != assignment(job)["draftSha256"]:
        raise ValueError("The release evidence is not bound to this draft.")
    review = receipt.get("review")
    expected = catalog_expectation(review)
    if (
        review.get("privatePublicationVerified") is not True or review.get("coldRehearsalVerified") is not True or
        review.get("readyToOrder") is not False
    ):
        raise ValueError("Verified private publication and cold rehearsal are required before the live catalog check.")
    reused = job["draftPlan"].get("reusedQuickStarts", {})
    if reused:
        evidence = review.get("quickstartEvidence", [])
        actual = {(row.get("module"), row.get("repository"), row.get("revision")) for row in evidence}
        approved = {(module, pin["repository"], pin["revision"]) for module, pin in reused.items()}
        if not approved <= actual:
            raise ValueError("The release did not verify all approved reusable QuickStart pins.")
    if job["draftPlan"].get("operatorConsole"):
        console = receipt.get("operatorConsole")
        if (
            not isinstance(console, dict) or console.get("learnerPermissions") is not True or
            console.get("labRevision") != expected["labRevision"]
        ):
            raise ValueError("This operator lab needs learner-scoped Console evidence for access, Topology, and diagnosis.")
        shots = [console.get(step) for step in ("access", "topology", "diagnosis")]
        if not all(isinstance(value, str) and SCREENSHOT_SHA256.fullmatch(value) for value in shots) or len(set(shots)) != 3:
            raise ValueError("The three required Console steps must have distinct screenshot fingerprints.")
        published = review.get("publishedConsoleScreenshots")
        if not isinstance(published, dict) or list(sorted(published.values(), key=str)) != sorted(shots):
            raise ValueError("The cold Showroom review did not verify those three published screenshots.")
    return expected


def check_result(result, expected_revision):
    url = urlsplit(result.get("catalogUrl", ""))
    if (
        result.get("labRevision") != expected_revision or result.get("seatCount") != 1 or
        url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment
    ):
        raise ValueError("Launchpad readiness does not match the tested one-seat release.")
