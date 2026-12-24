"""Deliver a release review from the trusted worker and request the live capacity check."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
from uuid import UUID

import requests

from release_handoff import catalog_expectation


def console_attestation(bundle, capture, revision):
    if bundle is None or capture.get("learnerPermissions") is not True or capture.get("labRevision") != revision:
        raise ValueError("Provide a learner Console attestation and its matching candidate bundle.")
    source = bundle / "showroom-build" / "bundle"
    if (source / ".source-revision").read_text(encoding="utf-8").strip() != revision:
        raise ValueError("The Console screenshot bundle is from a different lab revision.")
    if capture.get("provisioning") == "private-console-rehearsal":
        workload = source / "content" / "modules" / "ROOT" / "attachments" / "rollout-demo.yaml"
        if capture.get("workloadSha256") != hashlib.sha256(workload.read_bytes()).hexdigest():
            raise ValueError("The Console capture did not use the published rollout manifest.")
    images = (source / "content" / "modules" / "ROOT" / "assets" / "images").resolve()
    proof = {"labRevision": revision, "learnerPermissions": True}
    for step in ("access", "topology", "diagnosis"):
        path = (images / capture[step]).resolve()
        if images not in path.parents or path.suffix.lower() != ".png" or not path.is_file():
            raise ValueError(f"Provide the published PNG for the {step} Console exercise.")
        data = path.read_bytes()
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError(f"The {step} screenshot is not a PNG.")
        proof[step] = hashlib.sha256(data).hexdigest()
    return proof


def review_endpoint(run):
    base = os.environ["PIPELINE_RELEASE_API"].rstrip("/")
    url = urlsplit(base)
    if url.scheme != "https" or not url.hostname or url.username or url.query or url.fragment or url.path:
        raise ValueError("PIPELINE_RELEASE_API must be a credential-free HTTPS origin.")
    return f"{base}/api/release/{run}/review"


def worker_request(method, run, **kwargs):
    return requests.request(
        method, review_endpoint(run),
        headers={"Authorization": f"Bearer {os.environ['PIPELINE_RELEASE_KEY']}"},
        verify=os.environ.get("PIPELINE_RELEASE_CA", True), allow_redirects=False, timeout=(5, 20),
        **kwargs,
    )


def review_payload(request, review, bundle=None, capture=None):
    catalog_expectation(review)
    evidence = {"draftSha256": request["draftSha256"], "review": review}
    if capture is not None:
        console = console_attestation(bundle, capture, review["labRevision"])
        if set(review.get("publishedConsoleScreenshots", {}).values()) != {
            console["access"], console["topology"], console["diagnosis"],
        }:
            raise ValueError("The release review did not verify the three captured Console screenshots in Showroom.")
        evidence["operatorConsole"] = console
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True, help="The durable draft request from the pipeline queue")
    parser.add_argument("--review", type=Path, required=True, help="Reviewed evidence from review_release.py")
    parser.add_argument("--console", type=Path, help="Learner Console screenshot evidence for operator labs")
    parser.add_argument("--bundle", type=Path, help="Candidate bundle containing the reviewed screenshots")
    args = parser.parse_args()
    try:
        request = json.loads(args.request.read_bytes())
        run = str(UUID(request["runId"]))
        review = json.loads(args.review.read_bytes())
        capture = json.loads(args.console.read_bytes()) if args.console else None
        evidence = review_payload(request, review, args.bundle, capture)
        response = worker_request("POST", run, json=evidence)
        result = response.json()
        if response.status_code != 202:
            raise ValueError(result.get("error", "The pipeline did not accept this release review."))
        print(json.dumps({"runId": run, "status": result["status"]}))
    except (OSError, KeyError, ValueError, TypeError, AttributeError, requests.RequestException) as error:
        print(f"Could not submit the release review: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
