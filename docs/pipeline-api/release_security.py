"""Fail-closed checks for committed sources and the rendered learner runtime."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import subprocess
from verify_rehearsal import PINNED_IMAGE


def advisory_database():
    raw = subprocess.check_output(
        [os.environ.get("PRAXIS_TRIVY", "trivy"), "--version", "--format", "json"], timeout=30,
    )
    report = json.loads(raw)
    updated = report["VulnerabilityDB"]["UpdatedAt"]
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", updated):
        raise ValueError("The advisory scanner did not report a UTC database timestamp.")
    age = datetime.now(timezone.utc) - datetime.fromisoformat(updated[:19] + "+00:00")
    if not timedelta(0) <= age <= timedelta(days=2):
        raise ValueError("The advisory database must be updated within the past 48 hours.")
    return {"version": report["Version"], "databaseUpdatedAt": updated}


def advisory_scan(target_type, target):
    """Use Trivy's normal DB refresh and report only finding identifiers."""
    platform = ["--platform", "linux/amd64", "--image-src", "remote"] if target_type == "image" else []
    result = subprocess.run(
        [os.environ.get("PRAXIS_TRIVY", "trivy"), target_type, "--scanners", "vuln",
         "--cache-backend", "memory", "--ignorefile", "/dev/null", "--severity", "HIGH,CRITICAL", "--format", "json",
         "--quiet", *platform, str(target)],
        check=True, stdout=subprocess.PIPE, timeout=90,
    )
    report = json.loads(result.stdout)
    if report.get("SchemaVersion") != 2 or not report.get("ArtifactName"):
        raise ValueError("The advisory scanner did not return a complete report.")
    return sorted({item["VulnerabilityID"] for layer in report.get("Results") or []
                   for item in layer.get("Vulnerabilities") or []})


def source_checks(checkout, revision):
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=checkout, timeout=15).decode().strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"],
                                    cwd=checkout, timeout=15)
    if head != revision or dirty:
        raise ValueError("Source scanning requires the exact clean release revision.")
    version = subprocess.check_output(["gitleaks", "version"], timeout=15).decode().strip()
    subprocess.run(["gitleaks", "git", "--log-opts", revision, "--redact=100", "--no-banner",
                    "--log-level", "error", str(checkout)], check=True, timeout=60)
    findings = advisory_scan("fs", checkout)
    return {"revision": revision, "gitleaksVersion": version, "highOrCriticalAdvisories": findings,
            "trivy": advisory_database()}


def scoped_showroom(objects, profile):
    """The private scoped chart must leave RBAC to the normal seat provisioner."""
    if profile not in {"rollout", "terminal-only"}:
        raise ValueError("No approved rendered permissions profile for this release.")
    if any(item["kind"] == "RoleBinding" for item in objects):
        raise ValueError("Unexpected rendered Showroom role binding; review the chart before releasing.")
    if profile == "terminal-only":
        if any(item["kind"] not in {"ConfigMap", "Deployment", "Job", "Service", "ServiceAccount"}
               for item in objects):
            raise ValueError("Unexpected resource in the terminal-only runtime.")
        for item in objects:
            if item["kind"] not in {"Deployment", "Job"}:
                continue
            pod = item["spec"]["template"]["spec"]
            containers = [*pod.get("initContainers", []), *pod["containers"]]
            secret_environment = any(
                any("secretRef" in source for source in container.get("envFrom", []))
                or any("secretKeyRef" in variable.get("valueFrom", {}) for variable in container.get("env", []))
                for container in containers
            )
            if pod.get("automountServiceAccountToken") is not False or secret_environment or any(
                volume.get("secret") or any(source.get("serviceAccountToken") or source.get("secret")
                                            for source in volume.get("projected", {}).get("sources", []))
                for volume in pod.get("volumes", [])
            ):
                raise ValueError("Terminal-only workloads must not mount API credentials or Secrets.")


def runtime_inventory(objects):
    images = set()
    for item in objects:
        if item["kind"] not in ("Deployment", "Job"):
            continue
        pod = item["spec"]["template"]["spec"]
        for container in (*pod.get("initContainers", []), *pod["containers"]):
            image = container["image"]
            images.add(image)
            if container.get("securityContext", {}).get("privileged"):
                raise ValueError("The rendered learner runtime includes a privileged container.")
        if any(pod.get(field) for field in ("hostNetwork", "hostPID", "hostIPC")) or any(
            "hostPath" in volume for volume in pod.get("volumes", [])
        ):
            raise ValueError("The rendered learner runtime requests host access.")
    rendered = json.dumps(objects, sort_keys=True, separators=(",", ":")).encode()
    return sorted(images), hashlib.sha256(rendered).hexdigest()


def runtime_checks(objects, *, revision, content_image, registry_origin=None, profile="rollout"):
    images, digest = runtime_inventory(objects)
    if content_image not in images:
        raise ValueError("The rendered runtime did not use the release's built content image.")
    unpinned = [image for image in images if not PINNED_IMAGE.fullmatch(image)]
    if unpinned:
        raise ValueError("Rendered images require digest pins: " + ", ".join(unpinned))
    reports = {}
    failures = {}
    for image in images:
        reference = image
        if registry_origin and image.startswith("image-registry.openshift-image-registry.svc:5000/"):
            if not re.fullmatch(r"[a-zA-Z0-9.-]+(?::[0-9]+)?", registry_origin):
                raise ValueError("Configure the private scan registry as a hostname.")
            reference = registry_origin + "/" + image.split("/", 1)[1]
        try:
            reports[image] = advisory_scan("image", reference)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures[image] = type(error).__name__
    return {"labRevision": revision, "contentImage": content_image, "renderedSha256": digest,
            "highOrCriticalAdvisories": reports, "scanFailures": failures,
             "renderedPermissions": profile, "trivy": advisory_database()}
