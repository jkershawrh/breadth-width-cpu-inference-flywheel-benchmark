"""Rehearse and capture the rollout lab without an order or a human sign-in."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import urlopen

from rehearsal_console import NAME, resources

PURPOSE = "private-rollout-console-rehearsal"
EXPECTED_LOG = b"rollout-lab: missing required LAB_MESSAGE"


def command(args, **kwargs):
    return subprocess.run(args, check=True, timeout=120, **kwargs)


def verified_cluster(kubeconfig):
    source = json.loads(command(["oc", "--kubeconfig", str(kubeconfig), "config", "view",
                                 "--minify", "--flatten", "--raw", "-o", "json"],
                                capture_output=True).stdout)
    cluster = source["clusters"][0]
    if cluster["cluster"].get("insecure-skip-tls-verify") or not cluster["cluster"]["server"].startswith("https://"):
        raise ValueError("The staging kubeconfig must verify HTTPS certificates.")
    return cluster


def credential(provisioner, cluster, namespace, account, path):
    token = json.loads(command([*provisioner, "create", "token", account, "--duration=15m", "-o", "json"],
                               capture_output=True).stdout)["status"]["token"]
    ctx = {"name": "rehearsal", "context": {"cluster": cluster["name"], "user": account, "namespace": namespace}}
    data = {"apiVersion": "v1", "kind": "Config", "clusters": [cluster], "contexts": [ctx],
            "current-context": "rehearsal", "users": [{"name": account, "user": {"token": token}}]}
    with open(path, "x", encoding="utf-8", opener=private_file) as file:
        json.dump(data, file)
    return ["oc", "--kubeconfig", str(path), "-n", namespace]


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def wait_for_tunnel(process, origin):
    for _ in range(20):
        if process.poll() is not None:
            break
        try:
            with urlopen(origin + "/", timeout=2):
                return
        except URLError:
            time.sleep(0.5)
    raise RuntimeError("The authenticated Console tunnel did not become ready.")


def rehearse(learner, tunnel, namespace, port, workload, output):
    script = Path(__file__).with_name("capture_rollout_console.cjs")
    origin = f"http://127.0.0.1:{port}"
    capture = ["node", str(script), origin, namespace]
    with tempfile.TemporaryFile() as tunnel_log:
        with subprocess.Popen([*tunnel, "port-forward", "--address=127.0.0.1", f"pod/{NAME}", f"{port}:9000"],
                              stdout=tunnel_log, stderr=subprocess.STDOUT) as listener:
            try:
                wait_for_tunnel(listener, origin)
                command([*capture, "access", str(output)])
                command([*learner, "apply", "-f", str(workload)])
                rollout = [*learner, "rollout", "status", "deployment/rollout-demo"]
                command([*rollout, "--timeout=90s"])
                command([*capture, "topology", str(output)])
                command([*learner, "set", "env", "deployment/rollout-demo", "LAB_MESSAGE-"])
                failure = subprocess.run([*rollout, "--timeout=30s"], timeout=45)
                if failure.returncode == 0:
                    raise RuntimeError("The deliberately broken rollout unexpectedly succeeded.")
                pod = command([*learner, "get", "pods", "-l", "app=rollout-demo",
                               "--sort-by=.metadata.creationTimestamp", "-o", "jsonpath={.items[-1:].metadata.name}"],
                              capture_output=True).stdout.decode()
                logs = subprocess.run([*learner, "logs", pod], capture_output=True, timeout=12)
                if EXPECTED_LOG not in logs.stdout:
                    logs = command([*learner, "logs", pod, "--previous"], capture_output=True)
                if EXPECTED_LOG not in logs.stdout:
                    raise RuntimeError("The failing pod did not report the lab's expected diagnosis.")
                command([*capture, "diagnosis", str(output), pod])
                command([*learner, "apply", "-f", str(workload)])
                command([*rollout, "--timeout=90s"])
            finally:
                listener.terminate()


def run(args):
    cluster = verified_cluster(args.kubeconfig)
    source = args.bundle / "showroom-build" / "bundle"
    revision = (source / ".source-revision").read_text(encoding="utf-8").strip()
    workload = source / "content" / "modules" / "ROOT" / "attachments" / "rollout-demo.yaml"
    workload_hash = hashlib.sha256(workload.read_bytes()).hexdigest()
    if args.output.exists():
        raise ValueError("Use a new output directory for the capture.")
    namespace = "praxis-rollout-console-" + secrets.token_hex(4)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    provisioner = ["oc", "--kubeconfig", str(args.kubeconfig), "-n", namespace]
    target = json.loads(command([*provisioner, "get", "consoles.operator.openshift.io", "cluster", "-o", "json"],
                                capture_output=True).stdout)
    perspectives = target.get("spec", {}).get("customization", {}).get("perspectives", [])
    objects = resources(namespace, args.image, port, perspectives)
    name = "rehearsal-tunnel"
    account_meta = {"name": name, "namespace": namespace}
    rbac = {"apiVersion": "rbac.authorization.k8s.io/v1", "metadata": account_meta}
    objects.extend([
        {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": account_meta, "automountServiceAccountToken": False},
        {**rbac, "kind": "Role", "rules": [
            {"apiGroups": [""], "resources": ["pods"], "resourceNames": [NAME], "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["pods/portforward"], "resourceNames": [NAME], "verbs": ["get", "create"]},
        ]},
        {**rbac, "kind": "RoleBinding", "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": name},
         "subjects": [{"kind": "ServiceAccount", **account_meta}]},
    ])
    namespace_object = {"apiVersion": "v1", "kind": "Namespace",
                        "metadata": {"name": namespace, "labels": {"praxis.redhat.com/purpose": PURPOSE}}}
    with tempfile.TemporaryDirectory(prefix="praxis-console-") as directory:
        directory = Path(directory)
        rendered = json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}).encode()
        command([*provisioner, "create", "-f", "-"], input=json.dumps(namespace_object).encode())
        try:
            command([*provisioner, "create", "-f", "-"], input=rendered)
            command([*provisioner, "wait", "--for=condition=Ready", f"pod/{NAME}", "--timeout=75s"])
            learner = credential(provisioner, cluster, namespace, NAME, directory / "learner")
            tunnel = credential(provisioner, cluster, namespace, name, directory / "tunnel")
            captures = directory / "screenshots"
            captures.mkdir()
            rehearse(learner, tunnel, namespace, port, workload, captures)
            (captures / "capture.json").write_text(json.dumps({
                "sourceRevision": revision, "workloadSha256": workload_hash,
                "learnerPermissions": True, "provisioning": "private-console-rehearsal",
                "consolePerspectives": perspectives,
                "participantSignInVerified": False, "access": "access.png", "topology": "topology.png",
                "diagnosis": "diagnosis.png",
            }, indent=2) + "\n", encoding="utf-8")
            shutil.copytree(captures, args.output)
        finally:
            command([*provisioner, "delete", "namespace", namespace, "--wait=false"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kubeconfig", type=Path, required=True)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--image", required=True, help="Digest-pinned OpenShift Console image")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        run(args)
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Console capture stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
