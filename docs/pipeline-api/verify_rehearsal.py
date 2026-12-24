"""Verify a private Showroom rehearsal without creating a seat or changing the cluster."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import yaml

from order_broker import Pending, Rejected, verify_showroom_surface

PURPOSE = "praxis.redhat.com/purpose"
REVISION = "praxis.redhat.com/lab-revision"
IMAGE = "praxis.redhat.com/showroom-image"
POD_UID = "praxis.redhat.com/showroom-pod-uid"
PINNED_IMAGE = re.compile(r"[^@\s]+@sha256:[a-f0-9]{64}")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?")


def run_oc(args, *command):
    return subprocess.check_output([
        "oc", "--kubeconfig", str(args.kubeconfig), "--namespace", args.namespace,
        "--request-timeout=15s", *command,
    ], timeout=22)


def get(args, *resources):
    return json.loads(run_oc(args, "get", *resources, "-o", "json"))


def timestamp(value):
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        raise Rejected("The rehearsal resource timestamp is missing its time zone.")
    return parsed


def require_private(args, pod):
    namespace = get(args, "namespace", args.namespace)
    if namespace["metadata"].get("labels", {}).get(PURPOSE) != "private-release-cold-check":
        raise Rejected("The namespace is not marked as a private cold rehearsal.")
    for resource in ("routes.route.openshift.io", "ingresses.networking.k8s.io"):
        if get(args, resource)["items"]:
            raise Rejected("A cold rehearsal must not expose a Route or Ingress.")
    service = get(args, "service", "showroom")["spec"]
    if service.get("type") != "ClusterIP" or service.get("externalIPs"):
        raise Rejected("The rehearsal Showroom must use a cluster-only service.")
    selector = service.get("selector", {})
    if not selector or not selector.items() <= pod["metadata"].get("labels", {}).items():
        raise Rejected("The cluster-only Showroom service does not select the candidate pod.")
    return namespace["metadata"]["uid"]


def verify_pod(args, pod):
    images = {container["name"]: container["image"] for container in pod["spec"]["initContainers"]}
    if images.get("git-cloner") != args.image:
        raise Rejected("The Showroom pod does not name the candidate content image digest.")
    containers = {container["name"]: container["image"] for container in pod["spec"]["containers"]}
    if containers.get("terminal") != args.terminal_image:
        raise Rejected("The Showroom terminal is not running the reviewed probe image.")
    successful = {
        container["name"] for container in pod["status"].get("initContainerStatuses", [])
        if container["state"].get("terminated", {}).get("exitCode") == 0
    }
    if not {"git-cloner", "antora-builder"} <= successful:
        raise Rejected("The source loader and Antora builder have not both completed.")
    for condition in pod["status"].get("conditions", []):
        if condition["type"] == "Ready" and condition["status"] == "True":
            return timestamp(condition["lastTransitionTime"])
    raise Rejected("The candidate Showroom pod is not ready.")


def verify_job(args, job, revision, pod_uid, ready_at):
    metadata = job["metadata"]
    annotations = metadata.get("annotations", {})
    if any(annotations.get(key) != value for key, value in (
        (REVISION, revision), (IMAGE, args.image), (POD_UID, pod_uid),
    )):
        raise Rejected("The learner Job is not bound to this revision, image, and Showroom pod.")
    status = job.get("status", {})
    conditions = {condition["type"] for condition in status.get("conditions", []) if condition["status"] == "True"}
    if "Complete" not in conditions or "Failed" in conditions or status.get("succeeded") != 1:
        raise Rejected("The synthetic learner Job has not completed successfully.")
    if timestamp(status["startTime"]) < ready_at:
        raise Rejected("The learner Job started before this Showroom pod was ready.")
    return metadata["uid"]


def verify(args):
    if not all(NAME.fullmatch(name) for name in (args.namespace, args.pod, args.job)):
        raise Rejected("Invalid namespace, pod, or Job name.")
    if not all(PINNED_IMAGE.fullmatch(image) for image in (args.image, args.terminal_image)):
        raise Rejected("Both Showroom images must be pinned by digest.")
    intake = yaml.safe_load((args.bundle / "intake.yaml").read_bytes())
    evidence = json.loads((args.bundle / "evidence.json").read_bytes())
    revision = evidence["labRevision"]
    if (
        not re.fullmatch(r"[0-9a-f]{40}", revision) or
        intake["runtime"].get("allowed_exposure_policies") != ["internal"] or
        any(intake["sources"][source]["revision"] != revision for source in ("workload", "showroom"))
    ):
        raise Rejected("The intake is not bound to the internal candidate revision.")
    if not any(
        all(gate.get(key) == value for key, value in (
            ("group", "batch"), ("version", "v1"), ("plural", "jobs"), ("name", args.job),
            ("condition_type", "Complete"), ("expected_status", "True"),
        ))
        for gate in intake["runtime"]["workload"]["readiness"]
    ):
        raise Rejected("The learner Job must match the candidate workload readiness gate.")
    content = args.bundle / "showroom-build" / "bundle" / "content" / "modules" / "ROOT"
    pages = sorted(path.stem for path in (content / "pages").glob("*.adoc"))
    if not pages:
        raise Rejected("The packaged candidate contains no ROOT guide pages.")
    pod = get(args, "pod", args.pod)
    namespace_uid = require_private(args, pod)
    ready_at = verify_pod(args, pod)
    pod_uid = pod["metadata"]["uid"]
    job_uid = verify_job(args, get(args, "job", args.job), revision, pod_uid, ready_at)
    if run_oc(args, "exec", args.pod, "-c", "content", "--", "cat", "/showroom/repo/.source-revision").decode().strip() != revision:
        raise Rejected("The running Showroom source marker does not match the candidate.")

    def fetch_bytes(path):
        response = run_oc(
            args, "exec", args.pod, "-c", "terminal", "--", "curl", "--silent", "--show-error",
            "--noproxy", "*", "--max-time", "5", "--max-filesize", "8388608", "--write-out", "\n%{http_code}",
            f"http://showroom:8080{path}",
        )
        body, code = response.rsplit(b"\n", 1)
        return body, int(code)

    def fetch(path):
        body, code = fetch_bytes(path)
        return SimpleNamespace(text=body.decode("utf-8", errors="replace"), status_code=code)

    catalog = intake["catalog"]["catalog_item_id"]
    # The ordered terminal image looks for a participant runtime Secret before
    # falling back to its cold-rehearsal identity. Each API attempt adds latency
    # to its startup wait, and a ready pod alone does not imply a ready ttyd.
    deadline = time.monotonic() + 90
    while True:
        try:
            guide, count = verify_showroom_surface(
                fetch, catalog, additional_pages=pages, expected_version=intake["runtime"].get("showroom_antora_version"),
            )
            break
        except Pending:
            if time.monotonic() >= deadline:
                raise
            time.sleep(2)
    console_verified = False
    if any(tab.get("source") == "cluster.console_url" for tab in intake["runtime"].get("tabs", [])):
        console_origin = urlsplit(args.console_origin or "")
        if (console_origin.scheme != "https" or not console_origin.hostname or console_origin.username or
                console_origin.query or console_origin.fragment or console_origin.path not in ("", "/")):
            raise Rejected("Provide the trusted OpenShift Console origin for this rehearsal.")
        expected_url = f"{args.console_origin.rstrip('/')}/k8s/ns/{args.namespace}/core~v1~Pod"
        config = fetch("/ui-config.yml")
        tabs = yaml.safe_load(config.text)["tabs"] if config.status_code == 200 else []
        if not any(tab.get("url") == expected_url and tab.get("external") is True for tab in tabs):
            raise Rejected("Showroom does not link to the assigned project's OpenShift Console.")
        console_verified = True
    attachments = sorted((content / "attachments").iterdir())
    if not attachments or any(not path.is_file() or path.is_symlink() for path in attachments):
        raise Rejected("The candidate must include regular, flat exercise attachments.")
    for path in attachments:
        data, code = fetch_bytes(f"{guide}/_attachments/{quote(path.name, safe='')}")
        if code != 200 or data != path.read_bytes():
            raise Rejected(f"The published exercise attachment {path.name} differs from the candidate.")
    screenshots = {}
    for path in sorted((content / "assets" / "images" / "console").glob("*.png")):
        data, code = fetch_bytes(f"{guide}/_images/console/{quote(path.name, safe='')}")
        if code != 200 or data != path.read_bytes():
            raise Rejected(f"The published Console screenshot {path.name} differs from the candidate.")
        screenshots[path.name] = hashlib.sha256(data).hexdigest()

    # Don't issue a receipt if the pod, Job, or namespace was replaced during probing.
    final_pod = get(args, "pod", args.pod)
    if (final_pod["metadata"]["uid"] != pod_uid or verify_pod(args, final_pod) != ready_at or
            verify_job(args, get(args, "job", args.job), revision, pod_uid, ready_at) != job_uid or
            require_private(args, final_pod) != namespace_uid):
        raise Rejected("A rehearsal resource changed during verification.")
    return {
        "coldRehearsalPassed": True, "readyToOrder": False, "catalogId": catalog,
        "labRevision": revision, "contentImage": args.image, "terminalImage": args.terminal_image,
        "verifiedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"), "namespaceUid": namespace_uid,
        "showroomPodUid": pod_uid, "learnerJob": args.job, "learnerJobUid": job_uid,
        "leftPaneLinkCount": count, "packagedGuidePageCount": len(pages),
        "attachments": {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in attachments},
        "consoleScreenshots": screenshots,
        "consoleTabVerified": console_verified,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("namespace", "pod", "job", "image", "terminal-image"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--console-origin", help="Trusted HTTPS Console origin for an operator catalog")
    args = parser.parse_args()
    try:
        print(json.dumps(verify(args), indent=2))
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError, subprocess.SubprocessError, Pending, Rejected) as error:
        print(f"Cold rehearsal verification blocked: {str(error) or 'Showroom is not ready.'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
